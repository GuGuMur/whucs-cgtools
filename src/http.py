"""带 Cookie 持久化的 HTTP 客户端（httpx2）。"""

from __future__ import annotations

import json
from pathlib import Path
from types import TracebackType
from typing import Any, Self

import httpx2

from .errors import WhucsError

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


class HttpClient:
    """一个平台会话。

    Cookie 保存在 ``state_dir/cookies.json``（0600），退出后仍然有效，直到平台
    侧会话过期。所有请求共享 User-Agent；默认跟随重定向。
    """

    def __init__(
        self,
        base_url: str,
        cookie_path: Path | None = None,
        *,
        timeout: float = 30.0,
        user_agent: str = USER_AGENT,
        transport: httpx2.BaseTransport | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.cookie_path = Path(cookie_path) if cookie_path else None
        self._client = httpx2.Client(
            base_url=self.base_url,
            headers={"User-Agent": user_agent, "Accept-Language": "zh-CN,zh;q=0.9"},
            timeout=timeout,
            follow_redirects=True,
            transport=transport,
        )
        self._load_cookies()

    # -- URL / Cookie --------------------------------------------
    def url(self, path: str) -> str:
        if path.startswith(("http://", "https://")):
            return path
        if not path.startswith("/"):
            path = "/" + path
        return self.base_url + path

    @property
    def cookies(self) -> httpx2.Cookies:
        return self._client.cookies

    def _load_cookies(self) -> None:
        if not self.cookie_path or not self.cookie_path.is_file():
            return
        try:
            items = json.loads(self.cookie_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        if not isinstance(items, list):
            return
        for item in items:
            if not isinstance(item, dict) or "name" not in item or "value" not in item:
                continue
            kwargs: dict[str, Any] = {"path": item.get("path") or "/"}
            if item.get("domain"):
                kwargs["domain"] = item["domain"]
            if item.get("secure"):
                kwargs["secure"] = True
            self._client.cookies.set(item["name"], item["value"], **kwargs)

    def save_cookies(self) -> None:
        if not self.cookie_path:
            return
        try:
            items = []
            for cookie in self._client.cookies.jar:
                item: dict[str, Any] = {
                    "name": cookie.name,
                    "value": cookie.value,
                    "domain": cookie.domain,
                    "path": cookie.path or "/",
                }
                if cookie.secure:
                    item["secure"] = True
                if cookie.expires:
                    item["expires"] = cookie.expires
                items.append(item)
            self.cookie_path.parent.mkdir(parents=True, exist_ok=True)
            self.cookie_path.write_text(
                json.dumps(items, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )
            self.cookie_path.chmod(0o600)
        except OSError:
            # Cookie 持久化失败不影响当前进程内的会话。
            pass

    def clear_cookies(self) -> None:
        self._client.cookies.clear()
        if self.cookie_path and self.cookie_path.exists():
            try:
                self.cookie_path.unlink()
            except OSError:
                pass

    def has_cookies(self) -> bool:
        return any(True for _ in self._client.cookies.jar)

    # -- 请求 ----------------------------------------------------
    def request(self, method: str, path: str, **kwargs: Any) -> httpx2.Response:
        try:
            response = self._client.request(method, path, **kwargs)
        except httpx2.HTTPError as exc:
            raise WhucsError(f"网络请求失败：{method} {path}：{exc}") from exc
        self.save_cookies()
        return response

    def get(self, path: str, **kwargs: Any) -> httpx2.Response:
        return self.request("GET", path, **kwargs)

    def post(self, path: str, **kwargs: Any) -> httpx2.Response:
        return self.request("POST", path, **kwargs)

    def put(self, path: str, **kwargs: Any) -> httpx2.Response:
        return self.request("PUT", path, **kwargs)

    def delete(self, path: str, **kwargs: Any) -> httpx2.Response:
        return self.request("DELETE", path, **kwargs)

    def websocket(self, url: str, **kwargs: Any):
        """打开 WebSocket（需要 ``httpx2[ws]``）。"""
        return self._client.websocket(url, **kwargs)

    def close(self) -> None:
        self.save_cookies()
        self._client.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()
