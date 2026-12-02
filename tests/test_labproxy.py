from __future__ import annotations

import httpx2

from src.http import HttpClient
from src.labproxy import (
    merge_cookies,
    platform_cookie_header,
    rewrite_location,
    rewrite_set_cookie,
)


def test_merge_cookies_browser_wins():
    platform = "educg_session=abc; _xsrf=old; lang=zh-CN"
    browser = "_xsrf=new; username-jovyan=1"
    merged = merge_cookies(browser, platform)
    assert "educg_session=abc" in merged
    assert "_xsrf=new" in merged
    assert "lang=zh-CN" in merged
    assert "username-jovyan=1" in merged
    assert merged.count("_xsrf=") == 1


def test_rewrite_set_cookie_strips_domain_and_secure():
    value = "username-x=abc; Domain=cslabcg.whu.edu.cn; Path=/; Secure; HttpOnly; SameSite=Lax"
    rewritten = rewrite_set_cookie(value)
    assert "Domain=" not in rewritten
    assert "Secure" not in rewritten
    assert "SameSite" not in rewritten
    assert "Path=/" in rewritten
    assert "HttpOnly" in rewritten


def test_rewrite_location():
    assert (
        rewrite_location(
            "https://cslabcg.whu.edu.cn/cid/tree",
            "https://cslabcg.whu.edu.cn",
            "http://127.0.0.1:9",
        )
        == "http://127.0.0.1:9/cid/tree"
    )
    assert rewrite_location("/relative", "https://h", "http://l") == "/relative"


def test_platform_cookie_header():
    http = HttpClient(
        "https://cg.test",
        None,
        transport=httpx2.MockTransport(lambda request: httpx2.Response(200)),
    )
    http.cookies.set("a", "1", domain="cg.test", path="/")
    http.cookies.set("b", "2", domain="cg.test", path="/")
    header = platform_cookie_header(http)
    assert "a=1" in header and "b=2" in header
    http.close()
