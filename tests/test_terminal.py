from __future__ import annotations

import json
import re
from types import SimpleNamespace

import httpx2
import pytest
from httpx2.websockets import WebSocketUpgradeError

from src.errors import EnvError
from src.terminal import (
    TerminalError,
    TerminalSession,
    parse_terminal_message,
    run_command,
    terminal_message,
)


class FakeWS:
    def __init__(self) -> None:
        self.queued: list[str] = []
        self.sent: list[list] = []
        self.exited = False

    def send_text(self, text: str) -> None:
        payload = json.loads(text)
        self.sent.append(payload)
        if payload and payload[0] == "stdin":
            script = str(payload[1])
            begin = re.search(r"__WHUCS_BEGIN_([0-9a-f]+)__", script)
            end = re.search(r"__WHUCS_EXIT_([0-9a-f]+)__", script)
            assert begin and end
            self.queued.append(json.dumps(["stdout", "prompt$ "]))
            self.queued.append(
                json.dumps(
                    [
                        "stdout",
                        f"\n{begin.group(0)}\nhello world\n{end.group(0)}0\n",
                    ]
                )
            )

    def receive_text(self, timeout: float | None = None) -> str:
        if not self.queued:
            raise TimeoutError
        return self.queued.pop(0)


class _CM:
    def __init__(self, ws) -> None:
        self.ws = ws

    def __enter__(self):
        return self.ws

    def __exit__(self, *args):
        return False


class FakeClient:
    def __init__(self, ws=None, *, upgrade_status=None) -> None:
        self.ws = ws
        self.created = 0
        self.deleted: list[str] = []
        self.upgrade_status = upgrade_status
        self.http = SimpleNamespace(base_url="https://cg.test", websocket=self._websocket)

    def _websocket(self, url, **kwargs):
        if self.upgrade_status is not None:
            request = httpx2.Request("GET", url)
            raise WebSocketUpgradeError(httpx2.Response(self.upgrade_status, request=request))
        return _CM(self.ws)

    def create_terminal(self) -> dict:
        self.created += 1
        return {"name": "1"}

    def terminal_url(self, name: str) -> str:
        return f"wss://cg.test/cid/terminals/websocket/{name}"

    def delete_terminal(self, name: str) -> None:
        self.deleted.append(name)


def test_terminal_message_roundtrip():
    assert terminal_message("stdin", "ls\r") == '["stdin", "ls\\r"]'
    assert terminal_message("disconnect") == '["disconnect"]'
    assert parse_terminal_message('["stdout", "hi"]') == ("stdout", "hi")
    assert parse_terminal_message('["disconnect"]') == ("disconnect", None)
    with pytest.raises(TerminalError):
        parse_terminal_message("not json")


def test_run_command_extracts_output():
    client = FakeClient(FakeWS())
    with TerminalSession(client) as terminal:
        result = run_command(terminal, "echo hello world", timeout=2)
    assert result.exit_code == 0
    assert result.output == "hello world"
    assert client.created == 1
    assert client.deleted == ["1"]
    assert client.ws.sent[0] == ["set_size", 200, 50]
    assert client.ws.sent[1][0] == "stdin"


def test_run_command_nonzero_exit():
    ws = FakeWS()
    original = ws.send_text

    def send(text: str) -> None:
        payload = json.loads(text)
        if payload and payload[0] == "stdin":
            begin = re.search(r"__WHUCS_BEGIN_([0-9a-f]+)__", payload[1])
            end = re.search(r"__WHUCS_EXIT_([0-9a-f]+)__", payload[1])
            ws.queued.append(json.dumps(["stdout", f"\n{begin.group(0)}\nboom\n{end.group(0)}3\n"]))
        original(text)

    ws.send_text = send  # type: ignore[method-assign]
    with TerminalSession(FakeClient(ws)) as terminal:
        result = run_command(terminal, "false", timeout=2)
    assert result.exit_code == 3
    assert result.output == "boom"


def test_run_command_timeout():
    class SilentWS(FakeWS):
        def send_text(self, text: str) -> None:
            self.sent.append(json.loads(text))

    session = TerminalSession(FakeClient(SilentWS()))
    session.connect()
    try:
        with pytest.raises(TerminalError, match="超过"):
            run_command(session, "sleep 100", timeout=0.05)
    finally:
        session.close()


def test_upgrade_error_maps_to_env_error():
    client = FakeClient(FakeWS(), upgrade_status=503)
    with pytest.raises(EnvError):
        TerminalSession(client).connect()
