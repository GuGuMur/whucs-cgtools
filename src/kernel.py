"""远程 Jupyter kernel 执行（WebSocket + Jupyter 消息协议）。"""

from __future__ import annotations

import contextlib
import json
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Self

import httpx2
from httpx2.websockets import (
    WebSocketDisconnect,
    WebSocketNetworkError,
    WebSocketUpgradeError,
)

from .errors import AuthError, EnvError, WhucsError
from .jupyter import JupyterClient

PROTOCOL_VERSION = "5.3"


class KernelError(WhucsError):
    """kernel 不可用或协议错误。"""


class KernelTimeout(KernelError):
    """执行超时。"""


class KernelDied(KernelError):
    """执行过程中连接断开。"""


def _now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def new_message(
    msg_type: str, content: dict[str, Any], session_id: str, *, username: str = "whucs"
) -> dict[str, Any]:
    return {
        "header": {
            "msg_id": uuid.uuid4().hex,
            "username": username,
            "session": session_id,
            "date": _now(),
            "msg_type": msg_type,
            "version": PROTOCOL_VERSION,
        },
        "parent_header": {},
        "metadata": {},
        "content": content,
        "buffers": [],
        "channel": "shell",
    }


def execute_message(session_id: str, code: str, *, silent: bool = False) -> dict[str, Any]:
    return new_message(
        "execute_request",
        {
            "code": code,
            "silent": silent,
            "store_history": not silent,
            "user_expressions": {},
            "allow_stdin": False,
            "stop_on_error": True,
        },
        session_id,
    )


def parse_message(raw: str | bytes) -> dict[str, Any]:
    try:
        payload = json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise KernelError("kernel 返回了非 JSON 消息") from exc
    if not isinstance(payload, dict):
        raise KernelError("kernel 消息不是对象")
    return payload


def message_type(message: dict[str, Any]) -> str:
    return str((message.get("header") or {}).get("msg_type") or "")


def parent_id(message: dict[str, Any]) -> str:
    return str((message.get("parent_header") or {}).get("msg_id") or "")


def plain_text(data: dict[str, Any] | None) -> str | None:
    if not isinstance(data, dict):
        return None
    value = data.get("text/plain")
    if isinstance(value, list):
        return "".join(str(item) for item in value)
    return str(value) if value is not None else None


@dataclass
class ExecutionResult:
    status: str = "ok"
    stdout: str = ""
    stderr: str = ""
    results: list[str] = field(default_factory=list)
    errors: list[dict[str, Any]] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.status == "ok" and not self.errors

    def display_output(self) -> str:
        parts = [*self.results]
        if self.stdout and not self.stdout.endswith("\n"):
            self.stdout += "\n"
        parts.append(self.stdout)
        return "".join(parts)


class KernelSession:
    """一次 kernel 会话；``with`` 退出时关闭连接并清理自己创建的 kernel。"""

    def __init__(
        self,
        client: JupyterClient,
        *,
        kernel_id: str | None = None,
        name: str | None = None,
        reuse: bool = False,
        delete_on_exit: bool = True,
    ) -> None:
        self.client = client
        self.kernel_id = kernel_id
        self.name = name
        self.reuse = reuse
        self.delete_on_exit = delete_on_exit
        self.owned = False
        self.session_id = uuid.uuid4().hex
        self._ws_cm = None
        self._ws = None

    # -- 生命周期 ------------------------------------------------
    @property
    def ws(self):
        if self._ws is None:
            raise KernelError("kernel 尚未连接")
        return self._ws

    def _ensure_kernel(self) -> None:
        if self.kernel_id:
            return
        if self.reuse:
            kernels = self.client.list_kernels()
            if kernels:
                self.kernel_id = str(kernels[0]["id"])
                return
        name = self.name or self.client.kernel_name()
        payload = self.client.create_kernel(name)
        self.kernel_id = str(payload["id"])
        self.owned = True

    def connect(self, *, tries: int = 5, interval: float = 1.0) -> None:
        self._ensure_kernel()
        url = self.client.channels_url(self.kernel_id or "", self.session_id)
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
                        f"kernel WebSocket 网关返回 {status}，实验容器可能已过期"
                    ) from exc
                if status in (401, 403):
                    raise AuthError("kernel WebSocket 被拒绝，会话可能已失效") from exc
                last_error = exc
            except (WebSocketNetworkError, httpx2.HTTPError, OSError) as exc:
                last_error = exc
            if attempt < tries:
                time.sleep(interval)
        raise KernelError(f"无法连接 kernel WebSocket：{last_error}")

    def close(self) -> None:
        if self._ws_cm is not None:
            with contextlib.suppress(Exception):
                self._ws_cm.__exit__(None, None, None)
            self._ws_cm = None
            self._ws = None
        if self.owned and self.delete_on_exit and self.kernel_id:
            self.client.delete_kernel(self.kernel_id)
            self.owned = False

    def __enter__(self) -> Self:
        self.connect()
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # -- 执行 ----------------------------------------------------
    def execute(
        self,
        code: str,
        *,
        timeout: float = 120.0,
        silent: bool = False,
        on_stream: Callable[[str, str], None] | None = None,
        on_result: Callable[[str], None] | None = None,
    ) -> ExecutionResult:
        request = execute_message(self.session_id, code, silent=silent)
        msg_id = request["header"]["msg_id"]
        self.ws.send_text(json.dumps(request))

        result = ExecutionResult()
        reply: dict[str, Any] | None = None
        idle = False
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self.client.interrupt_kernel(self.kernel_id or "")
                raise KernelTimeout(f"代码执行超过 {timeout:g} 秒，已请求中断")
            try:
                raw = self.ws.receive_text(timeout=min(remaining, 1.0))
            except TimeoutError:
                continue
            except WebSocketDisconnect as exc:
                raise KernelDied(f"kernel 连接断开（code={exc.code}）") from exc
            except WebSocketNetworkError as exc:
                raise KernelDied(f"kernel 网络中断：{exc}") from exc

            message = parse_message(raw)
            if parent_id(message) != msg_id:
                continue
            kind = message_type(message)
            content = message.get("content") or {}

            if kind == "stream":
                text = str(content.get("text") or "")
                name = str(content.get("name") or "stdout")
                if name == "stderr":
                    result.stderr += text
                else:
                    result.stdout += text
                if on_stream is not None:
                    on_stream(name, text)
            elif kind in ("execute_result", "display_data"):
                text = plain_text(content.get("data"))
                if text is not None:
                    result.results.append(text)
                    if on_result is not None:
                        on_result(text)
            elif kind == "error":
                result.errors.append(content)
            elif kind == "execute_reply":
                reply = content
            elif kind == "status" and content.get("execution_state") == "idle":
                idle = True

            if reply is not None and idle:
                break

        if reply is None:
            raise KernelDied("kernel 没有返回 execute_reply")
        status = str(reply.get("status") or "")
        if status == "error":
            result.status = "error"
        elif status == "aborted":
            result.status = "aborted"
        return result
