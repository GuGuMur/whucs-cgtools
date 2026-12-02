from __future__ import annotations

from urllib.parse import parse_qs

import httpx2

from src.platform import PlatformClient


def test_load_data_posts_confirmation_form(make_http):
    seen: dict[str, list[str]] = {}

    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.method == "POST" and request.url.path == "/exp/doexpLoadData.jsp":
            seen.update(parse_qs(request.content.decode("utf-8")))
            return httpx2.Response(200, text="实验数据已经成功载入实验环境")
        return httpx2.Response(404, text="not found")

    platform = PlatformClient(make_http(handler))
    text = platform.load_data("LP-123")
    assert "成功" in text
    assert seen["loadparams"] == ["LP-123"]
    assert seen["doLoadData"] == ["true"]
    assert seen["loadAnswer"] == ["false"]
