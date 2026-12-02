"""本地反向代理：把浏览器发往 127.0.0.1 的 Jupyter 请求转发到实验容器。

平台用 Cookie 认证 Jupyter，且没有可用的 ``/proxy/localhost/<port>`` 路由。
这里在本地起一个 HTTP/WebSocket 代理：

- 保留 ``/<container>/`` 前缀，Jupyter 的相对路径与 base_url 不变；
- 每个上游请求注入平台 Cookie；
- 把上游 ``Set-Cookie`` 的 Domain/Secure 去掉，让浏览器能存在 127.0.0.1；
- WebSocket 握手把 Origin 改写成平台地址（Jupyter 默认拒绝跨域）。
"""

from __future__ import annotations

import asyncio
import re
from urllib.parse import quote, urlsplit

import aiohttp
from aiohttp import WSMsgType, web

from .http import HttpClient

_HOP_HEADERS = {
    "host",
    "content-length",
    "connection",
    "keep-alive",
    "transfer-encoding",
    "upgrade",
    "proxy-connection",
    "accept-encoding",
    "origin",
    "referer",
    "cookie",
    "sec-websocket-key",
    "sec-websocket-version",
    "sec-websocket-extensions",
    "sec-websocket-protocol",
}

_DROP_COOKIE_ATTRS = {"domain", "secure", "samesite", "partitioned", "priority"}


def platform_cookie_header(http: HttpClient) -> str:
    return "; ".join(f"{cookie.name}={cookie.value}" for cookie in http.cookies.jar)


def merge_cookies(browser: str | None, platform: str) -> str:
    """浏览器 Cookie 优先（尤其 ``_xsrf``），平台 Cookie 兜底。"""
    values: dict[str, str] = {}
    for source in (platform, browser or ""):
        for part in source.split(";"):
            part = part.strip()
            if "=" not in part:
                continue
            name, value = part.split("=", 1)
            values[name] = value
    return "; ".join(f"{name}={value}" for name, value in values.items())


def rewrite_set_cookie(value: str) -> str:
    parts = []
    for item in value.split(";"):
        item = item.strip()
        if not item:
            continue
        name = item.split("=", 1)[0].strip().lower()
        if name in _DROP_COOKIE_ATTRS:
            continue
        parts.append(item)
    return "; ".join(parts)


def rewrite_location(location: str, upstream_base: str, local_base: str) -> str:
    if location.startswith(upstream_base):
        return local_base + location[len(upstream_base) :]
    return location


class LabProxy:
    def __init__(
        self,
        http: HttpClient,
        container: str,
        *,
        host: str = "127.0.0.1",
        port: int = 0,
    ) -> None:
        self.http = http
        self.container = container
        self.host = host
        self.port = port
        self.prefix = f"/{container}"
        self._runner: web.AppRunner | None = None
        self._session: aiohttp.ClientSession | None = None

    @property
    def local_base(self) -> str:
        return f"http://{self.host}:{self.port}"

    def url(self, path: str = "tree") -> str:
        return f"{self.local_base}{self.prefix}/{quote(path.lstrip('/'), safe='/')}"

    @property
    def session(self) -> aiohttp.ClientSession:
        if self._session is None:
            raise RuntimeError("proxy 尚未启动")
        return self._session

    # -- 生命周期 ------------------------------------------------
    async def start(self) -> str:
        self._session = aiohttp.ClientSession(
            cookie_jar=aiohttp.DummyCookieJar(),
            timeout=aiohttp.ClientTimeout(total=None, connect=30, sock_read=600),
        )
        try:
            app = web.Application(client_max_size=1024**3)
            app.router.add_route("*", "/", self._root)
            app.router.add_route("*", "/{tail:.*}", self._handle)
            self._runner = web.AppRunner(app, access_log=None)
            await self._runner.setup()
            site = web.TCPSite(self._runner, self.host, self.port)
            await site.start()
        except Exception:
            await self.stop()
            raise
        server = site._server
        if server is not None and server.sockets:
            self.port = server.sockets[0].getsockname()[1]
        return self.url()

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None
        if self._session is not None:
            await self._session.close()
            self._session = None

    async def serve_forever(self) -> None:
        await self.start()
        try:
            await asyncio.Event().wait()
        finally:
            await self.stop()

    # -- 路由 ----------------------------------------------------
    async def _root(self, request: web.Request) -> web.StreamResponse:
        raise web.HTTPFound(self.url("tree"))

    async def _handle(self, request: web.Request) -> web.StreamResponse:
        if not (request.path == self.prefix or request.path.startswith(self.prefix + "/")):
            raise web.HTTPNotFound(text="whucs lab proxy: path outside container prefix")
        if request.headers.get("Upgrade", "").lower() == "websocket":
            return await self._websocket(request)
        return await self._http(request)

    def _upstream_url(self, request: web.Request) -> str:
        return f"{self.http.base_url}{request.raw_path}"

    def _merged_cookie(self, request: web.Request) -> str:
        return merge_cookies(request.headers.get("Cookie"), platform_cookie_header(self.http))

    async def _http(self, request: web.Request) -> web.StreamResponse:
        headers = {
            name: value
            for name, value in request.headers.items()
            if name.lower() not in _HOP_HEADERS
        }
        headers["Cookie"] = self._merged_cookie(request)
        headers["Accept-Encoding"] = "identity"
        body = await request.read()
        async with self.session.request(
            request.method,
            self._upstream_url(request),
            headers=headers,
            data=body or None,
            allow_redirects=False,
            ssl=True,
        ) as upstream:
            data = await upstream.read()
            out = {
                name: value
                for name, value in upstream.headers.items()
                if name.lower()
                not in {
                    "content-length",
                    "content-encoding",
                    "transfer-encoding",
                    "connection",
                    "set-cookie",
                }
            }
            response = web.Response(status=upstream.status, body=data, headers=out)
            cookies = upstream.headers.getall("Set-Cookie", [])
            for cookie in cookies:
                response.headers.add("Set-Cookie", rewrite_set_cookie(cookie))
            # 浏览器没有平台 Cookie，但 Jupyter 的前端需要读取 _xsrf。
            if not any(cookie.split("=", 1)[0].strip().lower() == "_xsrf" for cookie in cookies):
                xsrf = self.http.cookies.get("_xsrf")
                if xsrf:
                    response.headers.add("Set-Cookie", f"_xsrf={xsrf}; Path=/")
            location = upstream.headers.get("Location")
            if location:
                response.headers["Location"] = rewrite_location(
                    location, self.http.base_url, self.local_base
                )
            return response

    async def _websocket(self, request: web.Request) -> web.StreamResponse:
        ws = web.WebSocketResponse(heartbeat=30, autoping=True, max_msg_size=0)
        await ws.prepare(request)
        upstream_url = re.sub(r"^https://", "wss://", self._upstream_url(request))
        upstream_url = re.sub(r"^http://", "ws://", upstream_url)
        headers = {
            "Cookie": self._merged_cookie(request),
            "User-Agent": request.headers.get("User-Agent", "whucs-lab-proxy"),
        }
        try:
            async with self.session.ws_connect(
                upstream_url,
                headers=headers,
                origin=self.http.base_url,
                heartbeat=30,
                autoping=True,
                max_msg_size=0,
            ) as upstream:
                await asyncio.gather(
                    self._pump(ws, upstream),
                    self._pump(upstream, ws),
                )
        except aiohttp.WSServerHandshakeError as exc:
            await ws.close(code=1011, message=f"upstream handshake {exc.status}".encode())
        return ws

    @staticmethod
    async def _pump(source, target) -> None:
        try:
            async for message in source:
                if message.type == WSMsgType.TEXT:
                    await target.send_str(message.data)
                elif message.type == WSMsgType.BINARY:
                    await target.send_bytes(message.data)
                elif message.type in (WSMsgType.CLOSE, WSMsgType.ERROR):
                    break
        except (ConnectionError, aiohttp.ClientError):
            pass
        finally:
            await target.close()


def upstream_host(url: str) -> str:
    return urlsplit(url).netloc
