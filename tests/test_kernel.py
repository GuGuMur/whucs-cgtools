from __future__ import annotations

import json
from types import SimpleNamespace

import httpx2
import pytest
from httpx2.websockets import WebSocketUpgradeError

from src.errors import EnvError
from src.kernel import (
    ExecutionResult,
    KernelError,
    KernelSession,
    KernelTimeout,
    execute_message,
    new_message,
    parse_message,
    plain_text,
)


class FakeWS:
    def __init__(self, script: list[dict | None]) -> None:
        self.script = list(script)
        self.sent: list[dict] = []
        self.current_id: str | None = None
        self.closed = False

    def send_text(self, text: str) -> None:
        payload = json.loads(text)
        self.sent.append(payload)
        self.current_id = payload["header"]["msg_id"]

    def receive_text(self, timeout: float | None = None) -> str:
        if not self.script:
            raise TimeoutError
        item = self.script.pop(0)
        if item is None:
            raise TimeoutError
        item.setdefault("parent_header", {})
        if self.current_id and "msg_id" not in item["parent_header"]:
            item["parent_header"]["msg_id"] = self.current_id
        return json.dumps(item)


def message(kind: str, content: dict) -> dict:
    return {"header": {"msg_type": kind}, "content": content}


def reply(status: str = "ok") -> dict:
    return message("execute_reply", {"status": status})


def idle() -> dict:
    return message("status", {"execution_state": "idle"})


class _CM:
    def __init__(self, ws) -> None:
        self.ws = ws

    def __enter__(self):
        return self.ws

    def __exit__(self, *args):
        return False


class FakeClient:
    def __init__(self, ws=None, *, kernels=None, upgrade_status=None) -> None:
        self.ws = ws
        self.kernels = kernels or []
        self.created: list[str] = []
        self.deleted: list[str] = []
        self.interrupted: list[str] = []
        self.upgrade_status = upgrade_status
        self.http = SimpleNamespace(base_url="https://cg.test", websocket=self._websocket)

    def _websocket(self, url, **kwargs):
        if self.upgrade_status is not None:
            request = httpx2.Request("GET", url)
            raise WebSocketUpgradeError(httpx2.Response(self.upgrade_status, request=request))
        return _CM(self.ws)

    def kernel_name(self) -> str:
        return "python3"

    def channels_url(self, kernel_id: str, session_id: str) -> str:
        return f"wss://cg.test/cid/api/kernels/{kernel_id}/channels?session_id={session_id}"

    def create_kernel(self, name: str) -> dict:
        self.created.append(name)
        return {"id": "new-kid", "name": name}

    def list_kernels(self) -> list[dict]:
        return self.kernels

    def delete_kernel(self, kernel_id: str) -> None:
        self.deleted.append(kernel_id)

    def interrupt_kernel(self, kernel_id: str) -> None:
        self.interrupted.append(kernel_id)


def test_message_protocol():
    msg = new_message("execute_request", {"code": "1+1"}, "sess")
    assert msg["header"]["msg_type"] == "execute_request"
    assert msg["header"]["session"] == "sess"
    assert msg["header"]["version"] == "5.3"
    assert msg["channel"] == "shell"

    request = execute_message("sess", "print(1)", silent=True)
    content = request["content"]
    assert content["code"] == "print(1)"
    assert content["silent"] is True
    assert content["store_history"] is False
    assert content["allow_stdin"] is False

    assert parse_message(json.dumps(msg))["header"]["msg_type"] == "execute_request"
    with pytest.raises(KernelError):
        parse_message("not json")


def test_plain_text():
    assert plain_text({"text/plain": "42"}) == "42"
    assert plain_text({"text/plain": ["a", "b"]}) == "ab"
    assert plain_text({"text/html": "<b>x</b>"}) is None
    assert plain_text(None) is None


def test_execute_collects_streams_and_results():
    ws = FakeWS(
        [
            message("status", {"execution_state": "busy"}),
            message("stream", {"name": "stdout", "text": "hello "}),
            message("execute_result", {"data": {"text/plain": "42"}}),
            message("stream", {"name": "stderr", "text": "warn"}),
            reply("ok"),
            idle(),
        ]
    )
    client = FakeClient(ws)
    streams: list[tuple[str, str]] = []
    results: list[str] = []
    with KernelSession(client) as session:
        outcome = session.execute(
            "print(42)", on_stream=lambda n, t: streams.append((n, t)), on_result=results.append
        )
    assert outcome.ok
    assert outcome.stdout == "hello "
    assert outcome.stderr == "warn"
    assert outcome.results == ["42"]
    assert streams == [("stdout", "hello "), ("stderr", "warn")]
    assert results == ["42"]
    assert client.created == ["python3"]
    assert client.deleted == ["new-kid"]


def test_execute_ignores_unrelated_parent():
    ws = FakeWS(
        [
            {"header": {"msg_type": "stream"}, "content": {"name": "stdout", "text": "x"}},
            message("stream", {"name": "stdout", "text": "mine"}),
            message("execute_result", {"data": {"text/plain": "1"}}),
            reply(),
            idle(),
        ]
    )
    # 手动把第一条的 parent 改成别的
    with KernelSession(FakeClient(ws)) as session:
        ws.script[0]["parent_header"] = {"msg_id": "other"}
        outcome = session.execute("1")
    assert outcome.stdout == "mine"


def test_execute_error_status():
    ws = FakeWS(
        [
            message("error", {"ename": "ValueError", "evalue": "bad", "traceback": ["tb"]}),
            reply("error"),
            idle(),
        ]
    )
    with KernelSession(FakeClient(ws)) as session:
        outcome = session.execute("raise ValueError")
    assert not outcome.ok
    assert outcome.status == "error"
    assert outcome.errors[0]["ename"] == "ValueError"


def test_execute_timeout_interrupts():
    ws = FakeWS([None, None, None])
    client = FakeClient(ws)
    with KernelSession(client) as session, pytest.raises(KernelTimeout):
        session.execute("while True: pass", timeout=0.05)
    assert client.interrupted == ["new-kid"]
    assert client.deleted == ["new-kid"]


def test_reuse_existing_kernel():
    ws = FakeWS([message("execute_reply", {"status": "ok"}), idle()])
    client = FakeClient(ws, kernels=[{"id": "existing"}])
    with KernelSession(client, reuse=True, delete_on_exit=True) as session:
        outcome = session.execute("1")
    assert outcome.ok
    assert client.created == []
    assert client.deleted == []  # 复用别人的 kernel 不删除


def test_keep_kernel():
    ws = FakeWS([reply(), idle()])
    client = FakeClient(ws)
    with KernelSession(client, delete_on_exit=False) as session:
        session.execute("1")
        kid = session.kernel_id
    assert kid == "new-kid"
    assert client.deleted == []


def test_upgrade_503_maps_to_env_error():
    client = FakeClient(FakeWS([]), upgrade_status=503)
    with pytest.raises(EnvError):
        KernelSession(client).connect()


def test_display_output():
    result = ExecutionResult(stdout="out", results=["res"])
    assert result.display_output() == "resout\n"
