"""Jupyter contents API 客户端。

平台把容器代理到 ``https://cslabcg.whu.edu.cn/<containerName>/``，认证复用平台
Cookie。写操作需要 XSRF token（先 GET 页面种下 ``_xsrf`` Cookie）。
"""

from __future__ import annotations

import base64
import binascii
import fnmatch
import json
import posixpath
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote, urlsplit

import httpx2

from .crypto import hash_notebook, sha256_bytes
from .errors import (
    AuthError,
    EnvError,
    RemotePermissionError,
    SyncError,
    WhucsError,
)
from .http import HttpClient


class JupyterError(WhucsError):
    """Jupyter API 返回了无法处理的响应。"""


class RemoteNotFound(JupyterError):
    """远端路径不存在。"""


@dataclass(frozen=True)
class RemoteFile:
    """远端文件快照（内容哈希来自实际下载的内容）。"""

    path: str
    kind: str  # file | notebook
    size: int
    content_hash: str | None = None

    @property
    def is_notebook(self) -> bool:
        return self.kind == "notebook"


@dataclass(frozen=True)
class RemoteContent:
    path: str
    kind: str
    fmt: str
    payload: Any  # str | dict | bytes
    size: int

    @property
    def content_hash(self) -> str:
        if self.kind == "notebook":
            return hash_notebook(self.payload)
        if isinstance(self.payload, bytes):
            return sha256_bytes(self.payload)
        return sha256_bytes(str(self.payload).encode("utf-8"))


def is_excluded(rel_path: str, patterns: Iterable[str]) -> bool:
    """按 fnmatch 规则判断相对路径是否忽略。

    规则会依次匹配完整路径的每个后缀，因此 ``.ipynb_checkpoints/**``、
    ``__pycache__/**``、``*.pyc`` 对任意深度的目录都生效。
    """
    rel_path = rel_path.strip("/")
    if not rel_path:
        return False
    parts = rel_path.split("/")
    candidates = ["/".join(parts[index:]) for index in range(len(parts))]
    for pattern in patterns:
        base = pattern.removesuffix("/**")
        for candidate in candidates:
            if fnmatch.fnmatch(candidate, base):
                return True
    return False


class JupyterClient:
    def __init__(
        self,
        http: HttpClient,
        container: str,
        notebook: str | None = None,
    ) -> None:
        if not container:
            raise EnvError("缺少 containerName，无法连接 Jupyter")
        self.http = http
        self.container = container
        self.notebook = notebook
        self._xsrf: str | None = None

    # -- 基础 ----------------------------------------------------
    @property
    def base_path(self) -> str:
        return f"/{self.container}"

    def notebook_url(self) -> str:
        if not self.notebook:
            raise EnvError("当前实验没有已知的 notebook 路径")
        return f"{self.http.base_url}{self.base_path}/notebooks/{quote(self.notebook, safe='/')}"

    def _url(self, path: str) -> str:
        return f"{self.base_path}/{path.lstrip('/')}"

    def ensure_xsrf(self) -> str | None:
        """访问一个 HTML 页面让服务端种下 ``_xsrf`` Cookie。"""
        if self._xsrf:
            return self._xsrf
        candidates = []
        if self.notebook:
            candidates.append(f"{self.base_path}/notebooks/{quote(self.notebook, safe='/')}")
        candidates.append(f"{self.base_path}/")
        for page in candidates:
            response = self.http.get(page, timeout=60)
            token = self.http.cookies.get("_xsrf")
            if token:
                self._xsrf = token
                return token
            if response.status_code < 400 and "_xsrf" in response.text:
                # 页面内嵌 token 时也能用
                self._xsrf = _extract_xsrf(response.text)
                if self._xsrf:
                    return self._xsrf
        # 有些 Jupyter 不校验 XSRF；让请求自己决定。
        return None

    def _headers(self, write: bool) -> dict[str, str]:
        headers: dict[str, str] = {"Accept": "application/json"}
        if write:
            token = self.ensure_xsrf()
            if token:
                headers["X-XSRFToken"] = token
        return headers

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: Any = None,
        write: bool = False,
        retry_xsrf: bool = True,
    ) -> httpx2.Response:
        response = self.http.request(
            method,
            self._url(path),
            params=params,
            json=json_body,
            headers=self._headers(write),
            timeout=60,
        )
        if write and response.status_code == 403 and retry_xsrf and "xsrf" in response.text.lower():
            self._xsrf = None
            response = self.http.request(
                method,
                self._url(path),
                params=params,
                json=json_body,
                headers=self._headers(True),
                timeout=60,
            )
        self._raise_for(response, path)
        return response

    @staticmethod
    def _raise_for(response: httpx2.Response, path: str) -> None:
        status = response.status_code
        if status < 400:
            return
        if status == 404:
            raise RemoteNotFound(f"远端路径不存在：{path}")
        if status == 403:
            if "permission" in response.text.lower() or "权限" in response.text:
                raise RemotePermissionError(
                    f"远端文件不可读/不可写：{path}（课程原始文件通常是 root:root 0640）"
                )
            raise RemotePermissionError(f"远端拒绝访问：{path}（HTTP 403）")
        if status == 401:
            raise AuthError("Jupyter 返回 401，平台会话可能已失效，请重新登录")
        if status in (502, 503, 504):
            raise EnvError(
                f"Jupyter 网关返回 {status}：实验容器可能已过期，"
                "请运行 whucs env <guide> --refresh 重新启动"
            )
        raise JupyterError(f"Jupyter API {path} 返回 HTTP {status}：{response.text[:200]}")

    # -- contents ------------------------------------------------
    def list_dir(self, path: str = "") -> list[dict[str, Any]]:
        response = self._request("GET", f"api/contents/{quote(path, safe='/')}")
        try:
            payload = response.json()
        except json.JSONDecodeError as exc:
            raise EnvError("Jupyter 返回的不是 JSON（可能是容器过期后的代理错误页）") from exc
        content = payload.get("content")
        if payload.get("type") != "directory" or not isinstance(content, list):
            raise JupyterError(f"{path or '/'} 不是目录")
        return content

    def read(self, path: str) -> RemoteContent:
        response = self._request(
            "GET", f"api/contents/{quote(path, safe='/')}", params={"content": "1"}
        )
        try:
            payload = response.json()
        except json.JSONDecodeError as exc:
            raise EnvError("Jupyter 返回的不是 JSON（可能是容器过期后的代理错误页）") from exc
        kind = payload.get("type")
        if kind not in ("file", "notebook"):
            raise JupyterError(f"{path} 不是文件（type={kind!r}）")
        raw = payload.get("content")
        size = payload.get("size") or 0
        if kind == "notebook":
            if not isinstance(raw, dict):
                raise JupyterError(f"{path} 的 notebook 内容不是对象")
            return RemoteContent(path=path, kind="notebook", fmt="json", payload=raw, size=size)
        fmt = payload.get("format") or "text"
        if fmt == "base64":
            try:
                data = base64.b64decode(raw or "")
            except (binascii.Error, ValueError) as exc:
                raise JupyterError(f"{path} 的 base64 内容无法解码") from exc
            return RemoteContent(path=path, kind="file", fmt="base64", payload=data, size=size)
        if not isinstance(raw, str):
            raw = "" if raw is None else str(raw)
        return RemoteContent(path=path, kind="file", fmt="text", payload=raw, size=size)

    def write(self, path: str, kind: str, payload: Any, fmt: str | None = None) -> None:
        if kind == "notebook":
            body = {"type": "notebook", "format": "json", "content": payload}
        else:
            if fmt is None:
                fmt = "base64" if isinstance(payload, bytes) else "text"
            if fmt == "base64":
                body = {
                    "type": "file",
                    "format": "base64",
                    "content": base64.b64encode(payload).decode("ascii"),
                }
            else:
                body = {"type": "file", "format": "text", "content": payload}
        self._request("PUT", f"api/contents/{quote(path, safe='/')}", json_body=body, write=True)

    def delete(self, path: str) -> None:
        try:
            self._request("DELETE", f"api/contents/{quote(path, safe='/')}", write=True)
        except RemoteNotFound:
            return

    def stat(self, path: str) -> dict[str, Any]:
        response = self._request(
            "GET", f"api/contents/{quote(path, safe='/')}", params={"content": "0"}
        )
        return response.json()

    def ensure_dir(self, path: str) -> None:
        if not path or path == ".":
            return
        parts = path.split("/")
        for index in range(1, len(parts) + 1):
            sub = "/".join(parts[:index])
            try:
                self._request(
                    "PUT",
                    f"api/contents/{quote(sub, safe='/')}",
                    json_body={"type": "directory"},
                    write=True,
                )
            except JupyterError as exc:
                # 目录已存在时不同 Jupyter 版本分别返回 400/409。
                text = str(exc)
                if "409" not in text and "400" not in text and "already exists" not in text:
                    raise

    # -- kernels / terminals ------------------------------------
    def create_kernel(self, name: str = "python3") -> dict[str, Any]:
        response = self._request("POST", "api/kernels", json_body={"name": name}, write=True)
        try:
            payload = response.json()
        except json.JSONDecodeError as exc:
            raise JupyterError("创建 kernel 的响应不是 JSON") from exc
        if not payload.get("id"):
            raise JupyterError(f"创建 kernel 失败：{payload}")
        return payload

    def list_kernels(self) -> list[dict[str, Any]]:
        response = self._request("GET", "api/kernels")
        try:
            payload = response.json()
        except json.JSONDecodeError as exc:
            raise JupyterError("kernel 列表不是 JSON") from exc
        return payload if isinstance(payload, list) else []

    def delete_kernel(self, kernel_id: str) -> None:
        try:
            self._request("DELETE", f"api/kernels/{quote(kernel_id, safe='')}", write=True)
        except RemoteNotFound:
            return

    def interrupt_kernel(self, kernel_id: str) -> None:
        try:
            self._request("POST", f"api/kernels/{quote(kernel_id, safe='')}/interrupt", write=True)
        except (RemoteNotFound, JupyterError):
            return

    def kernel_name(self) -> str:
        """从 notebook 的 kernelspec 取内核名，取不到就用 python3。"""
        if not self.notebook:
            return "python3"
        try:
            content = self.read(self.notebook)
        except (JupyterError, EnvError):
            return "python3"
        if content.kind != "notebook" or not isinstance(content.payload, dict):
            return "python3"
        spec = (content.payload.get("metadata") or {}).get("kernelspec") or {}
        name = spec.get("name")
        return str(name) if name else "python3"

    def channels_url(self, kernel_id: str, session_id: str) -> str:
        parsed = urlsplit(self.http.base_url)
        scheme = "wss" if parsed.scheme == "https" else "ws"
        return (
            f"{scheme}://{parsed.netloc}{self.base_path}/api/kernels/"
            f"{quote(kernel_id, safe='')}/channels?session_id={session_id}"
        )

    def create_terminal(self) -> dict[str, Any]:
        response = self._request("POST", "api/terminals", json_body={}, write=True)
        try:
            payload = response.json()
        except json.JSONDecodeError as exc:
            raise JupyterError("创建 terminal 的响应不是 JSON") from exc
        if not payload.get("name"):
            raise JupyterError(f"创建 terminal 失败：{payload}")
        return payload

    def list_terminals(self) -> list[dict[str, Any]]:
        response = self._request("GET", "api/terminals")
        try:
            payload = response.json()
        except json.JSONDecodeError as exc:
            raise JupyterError("terminal 列表不是 JSON") from exc
        return payload if isinstance(payload, list) else []

    def delete_terminal(self, name: str) -> None:
        # 平台的 WAF 会对 DELETE /api/terminals/<n> 返回 403 HTML（但请求通常已生效），
        # 带上空 body 能减少误拦；这里把 403/404 都视为“已清理”。
        path = f"api/terminals/{quote(name, safe='')}"
        response = self.http.request(
            "DELETE",
            self._url(path),
            headers=self._headers(True),
            content=b"",
            timeout=60,
        )
        if response.status_code in (204, 403, 404):
            return
        self._raise_for(response, path)

    def terminal_url(self, name: str) -> str:
        parsed = urlsplit(self.http.base_url)
        scheme = "wss" if parsed.scheme == "https" else "ws"
        return (
            f"{scheme}://{parsed.netloc}{self.base_path}/terminals/websocket/{quote(name, safe='')}"
        )

    # -- 树遍历 --------------------------------------------------
    def list_tree(
        self,
        root: str = "",
        *,
        excludes: Iterable[str] = (),
        max_files: int = 5000,
    ) -> dict[str, RemoteFile]:
        """递归列出 ``root`` 下的文件，键是相对 ``root`` 的 POSIX 路径。"""
        patterns = tuple(excludes)
        root = root.strip("/")
        result: dict[str, RemoteFile] = {}
        queue: list[str] = [root] if root else [""]
        seen_dirs: set[str] = set()
        while queue:
            directory = queue.pop(0)
            if directory in seen_dirs:
                continue
            seen_dirs.add(directory)
            try:
                entries = self.list_dir(directory)
            except RemoteNotFound:
                # 遍历期间目录被删除/重建，跳过即可。
                continue
            for entry in entries:
                name = entry.get("name")
                if not isinstance(name, str) or not name:
                    continue
                absolute = posixpath.join(directory, name) if directory else name
                rel = (
                    absolute[len(root) + 1 :]
                    if root and absolute.startswith(root + "/")
                    else absolute
                )
                kind = entry.get("type")
                if kind == "directory":
                    if is_excluded(rel, patterns):
                        continue
                    queue.append(absolute)
                    continue
                if kind not in ("file", "notebook"):
                    continue
                if is_excluded(rel, patterns):
                    continue
                result[rel] = RemoteFile(
                    path=rel,
                    kind=kind,
                    size=int(entry.get("size") or 0),
                )
                if len(result) > max_files:
                    raise SyncError(
                        f"远端文件超过 {max_files} 个，已停止遍历。"
                        "请在配置里用 sync_exclude 缩小同步范围"
                    )
        return result


def _extract_xsrf(page: str) -> str | None:
    import re

    match = re.search(r'"xsrf"\s*:\s*"([^"]+)"', page)
    if match:
        return match.group(1)
    match = re.search(r'name=["\']_xsrf["\'][^>]*value=["\']([^"\']+)', page)
    return match.group(1) if match else None
