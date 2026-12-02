"""Jupyter terminal（WebSocket）交互与一次性命令执行。"""

from __future__ import annotations

import contextlib
import json
import os
import queue
import re
import select
import shutil
import signal
import termios
import threading
import time
import tty
import uuid
from dataclasses import dataclass
from typing import Any, Self

import httpx2
from httpx2.websockets import (
    WebSocketDisconnect,
    WebSocketNetworkError,
    WebSocketUpgradeError,
)

from .errors import AuthError, EnvError, WhucsError
from .jupyter import JupyterClient


class TerminalError(WhucsError):
    """terminal 不可用或执行失败。"""


def terminal_message(kind: str, data: Any = None) -> str:
    return json.dumps([kind, data] if data is not None else [kind])


def parse_terminal_message(raw: str | bytes) -> tuple[str, Any]:
    try:
        payload = json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise TerminalError("terminal 返回了非 JSON 消息") from exc
    if not isinstance(payload, list) or not payload:
        raise TerminalError("terminal 消息格式错误")
    kind = str(payload[0])
    return kind, payload[1] if len(payload) > 1 else None


class TerminalSession:
    def __init__(
        self,
        client: JupyterClient,
        *,
        name: str | None = None,
        delete_on_exit: bool = True,
    ) -> None:
        self.client = client
        self.name = name
        self.delete_on_exit = delete_on_exit
        self.owned = False
        self._ws_cm = None
        self._ws = None

    @property
    def ws(self):
        if self._ws is None:
            raise TerminalError("terminal 尚未连接")
        return self._ws

    def connect(self, *, tries: int = 5, interval: float = 1.0) -> None:
        if not self.name:
            self.name = str(self.client.create_terminal()["name"])
            self.owned = True
        url = self.client.terminal_url(self.name)
        headers = {"Origin": self.client.http.base_url}
        last_error: Exception | None = None
        for attempt in range(1, tries + 1):
            try:
                self._ws_cm = self.client.http.websocket(
                    url, headers=headers, timeout=60, keepalive_ping_interval_seconds=30
                )
                self._ws = self._ws_cm.__enter__()
                return
            except WebSocketUpgradeError as exc:
                status = getattr(exc.response, "status_code", None)
                if status in (502, 503, 504):
                    raise EnvError(
                        f"terminal WebSocket 网关返回 {status}，实验容器可能已过期"
                    ) from exc
                if status in (401, 403):
                    raise AuthError("terminal WebSocket 被拒绝，会话可能已失效") from exc
                last_error = exc
            except (WebSocketNetworkError, httpx2.HTTPError, OSError) as exc:
                last_error = exc
            if attempt < tries:
                time.sleep(interval)
        raise TerminalError(f"无法连接 terminal WebSocket：{last_error}")

    def close(self) -> None:
        if self.owned and self.delete_on_exit and self._ws is not None:
            # 平台的 WAF 会拦截 DELETE /api/terminals/<n>（返回 403 HTML），
            # 让远端 shell 自己退出更可靠，服务端随后会移除 terminal。
            with contextlib.suppress(Exception):
                self._ws.send_text(terminal_message("stdin", "exit\r"))
            time.sleep(0.3)
        if self._ws_cm is not None:
            with contextlib.suppress(Exception):
                self._ws_cm.__exit__(None, None, None)
            self._ws_cm = None
            self._ws = None
        if self.owned and self.delete_on_exit and self.name:
            with contextlib.suppress(WhucsError):
                self.client.delete_terminal(self.name)
            self.owned = False

    def __enter__(self) -> Self:
        self.connect()
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def send(self, text: str) -> None:
        self.ws.send_text(terminal_message("stdin", text))

    def set_size(self, rows: int, cols: int) -> None:
        with contextlib.suppress(Exception):
            self.ws.send_text(json.dumps(["set_size", rows, cols]))

    def receive(self, timeout: float | None = None) -> tuple[str, Any]:
        raw = self.ws.receive_text(timeout=timeout)
        return parse_terminal_message(raw)


@dataclass
class CommandResult:
    exit_code: int
    output: str


def run_command(session: TerminalSession, command: str, *, timeout: float = 60.0) -> CommandResult:
    """在远端 PTY 里执行命令，用唯一标记截取输出与退出码。"""
    token = uuid.uuid4().hex[:12]
    begin = f"__WHUCS_BEGIN_{token}__"
    end = f"__WHUCS_EXIT_{token}__"
    script = (
        "export PS1='' PROMPT_COMMAND=''; stty -echo 2>/dev/null; "
        f"printf '\\n{begin}\\n'; "
        f"( {command}\n)\n"
        f"printf '\\n{end}%s\\n' \"$?\"\n"
    )
    session.set_size(200, 50)
    session.send(script)
    buffer = ""
    deadline = time.monotonic() + timeout
    pattern = re.compile(re.escape(end) + r"(\d+)")
    match = None
    while match is None:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TerminalError(f"命令执行超过 {timeout:g} 秒")
        try:
            kind, data = session.receive(timeout=min(remaining, 1.0))
        except TimeoutError:
            continue
        except WebSocketDisconnect as exc:
            raise TerminalError(f"terminal 连接断开（code={exc.code}）") from exc
        except WebSocketNetworkError as exc:
            raise TerminalError(f"terminal 网络中断：{exc}") from exc
        if kind == "stdout" and isinstance(data, str):
            buffer += data
            match = pattern.search(buffer)
        elif kind == "disconnect":
            raise TerminalError("terminal 已被远端关闭")
    # 终端会回显我们发送的脚本，脚本里同样含有 begin 标记；
    # 真正的输出标记在回显之后，取 end 之前最后一次出现。
    start = buffer.rfind(begin, 0, match.start())
    output = buffer[start + len(begin) : match.start()] if start >= 0 else buffer[: match.start()]
    output = output.strip("\r\n")
    return CommandResult(exit_code=int(match.group(1)), output=output)


def run_interactive(
    session: TerminalSession,
    *,
    input_fd: int = 0,
    output_fd: int = 1,
) -> int:
    """把本地终端接到远端 PTY；Ctrl-D 退出，Ctrl-C 发送给远端。"""
    if not os.isatty(input_fd):
        raise TerminalError("当前不是交互终端；请改用 --cmd 执行单条命令")
    channels: queue.Queue[tuple[str, Any]] = queue.Queue()
    stop = threading.Event()

    def reader() -> None:
        while not stop.is_set():
            try:
                channels.put(session.receive(timeout=1.0))
            except TimeoutError:
                continue
            except Exception as exc:  # noqa: BLE001 - 线程内退出
                channels.put(("__error__", exc))
                return

    thread = threading.Thread(target=reader, daemon=True)
    old_attrs = termios.tcgetattr(input_fd)
    old_winch = None

    def on_winch(signum, frame) -> None:
        size = shutil.get_terminal_size(fallback=(80, 24))
        session.set_size(size.lines, size.columns)

    try:
        tty.setraw(input_fd)
        if hasattr(signal, "SIGWINCH"):
            old_winch = signal.signal(signal.SIGWINCH, on_winch)
            on_winch(signal.SIGWINCH, None)
        thread.start()
        while True:
            readable, _, _ = select.select([input_fd], [], [], 0.05)
            if readable:
                data = os.read(input_fd, 4096)
                if not data:
                    break
                session.send(data.decode("utf-8", errors="replace"))
            while True:
                try:
                    kind, payload = channels.get_nowait()
                except queue.Empty:
                    break
                if kind == "stdout" and isinstance(payload, str):
                    os.write(output_fd, payload.encode("utf-8"))
                elif kind == "disconnect":
                    return 0
                elif kind == "__error__":
                    raise TerminalError(f"terminal 连接中断：{payload}")
    finally:
        stop.set()
        termios.tcsetattr(input_fd, termios.TCSADRAIN, old_attrs)
        if old_winch is not None:
            signal.signal(signal.SIGWINCH, old_winch)
        session.close()
    return 0
