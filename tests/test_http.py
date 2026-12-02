from __future__ import annotations

from pathlib import Path

import httpx2

from src.http import HttpClient


def test_cookie_persistence_roundtrip(tmp_path: Path):
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        if request.url.path == "/login":
            return httpx2.Response(
                200,
                headers=[("set-cookie", "session=abc; Path=/")],
                text="ok",
            )
        return httpx2.Response(200, text=request.headers.get("cookie", ""))

    cookie_path = tmp_path / "cookies.json"
    first = HttpClient("https://cg.test", cookie_path, transport=httpx2.MockTransport(handler))
    assert first.get("/login").status_code == 200
    assert first.has_cookies()
    assert first.get("/next").text == "session=abc"
    assert cookie_path.is_file()
    assert (cookie_path.stat().st_mode & 0o777) == 0o600
    first.close()

    second = HttpClient("https://cg.test", cookie_path, transport=httpx2.MockTransport(handler))
    assert second.has_cookies()
    assert second.get("/next").text == "session=abc"
    second.clear_cookies()
    assert not second.has_cookies()
    assert not cookie_path.exists()


def test_url_joining():
    client = HttpClient(
        "https://cg.test/", None, transport=httpx2.MockTransport(lambda r: httpx2.Response(200))
    )
    assert client.url("a") == "https://cg.test/a"
    assert client.url("/a") == "https://cg.test/a"
    assert client.url("http://x/y") == "http://x/y"


def test_network_error_is_wrapped(make_http):
    def handler(request):
        raise httpx2.ConnectError("boom", request=request)

    client = make_http(handler)
    try:
        client.get("/x")
    except Exception as exc:  # noqa: BLE001
        assert "网络请求失败" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("应当抛出异常")


def test_corrupt_cookie_file_is_ignored(tmp_path: Path):
    cookie_path = tmp_path / "cookies.json"
    cookie_path.write_text("not json", encoding="utf-8")
    client = HttpClient(
        "https://cg.test",
        cookie_path,
        transport=httpx2.MockTransport(lambda r: httpx2.Response(200)),
    )
    assert not client.has_cookies()
