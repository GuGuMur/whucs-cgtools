from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qs

import httpx2
import pytest

from src.auth import ensure_login, fetch_captcha, is_authenticated, login, looks_authenticated
from src.captcha import ManualSolver, StaticSolver
from src.config import Config
from src.errors import AuthError, CaptchaError

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32


@dataclass
class SequenceSolver:
    codes: list[str]
    name: str = "sequence"

    def solve(self, image: bytes) -> str:
        return self.codes.pop(0)


class FakePlatform:
    """按登录状态返回页面的最小假平台。"""

    def __init__(self) -> None:
        self.logged = False
        self.posts = 0
        self.fail_mode = None

    def handler(self, request: httpx2.Request) -> httpx2.Response:
        path = request.url.path
        if path == "/cgjiaoyan":
            return httpx2.Response(200, headers={"content-type": "image/png"}, content=PNG)
        if path == "/login.jsp":
            return httpx2.Response(200, text="<form>请输入学号 验证码</form>")
        if path == "/courselist.jsp":
            if self.logged:
                return httpx2.Response(
                    200, text='<a href="loginproc.jsp?logout=true">退出登录</a>选择课程'
                )
            return httpx2.Response(302, headers={"location": "/login.jsp"})
        if path == "/login/loginproc.jsp":
            self.posts += 1
            form = parse_qs(request.content.decode("utf-8"))
            code = form.get("captchaCode", [""])[0]
            assert form["stid"] == ["2025000001"]
            if self.fail_mode == "credential":
                return httpx2.Response(200, text="用户名或密码错误")
            if self.fail_mode == "captcha":
                return httpx2.Response(200, text="验证码错误")
            if code == "GOOD":
                self.logged = True
                return httpx2.Response(
                    302,
                    headers=[
                        ("location", "/courselist.jsp?urid=1"),
                        ("set-cookie", "educg_session=ok; Path=/"),
                    ],
                )
            return httpx2.Response(200, text="验证码错误")
        return httpx2.Response(404, text="not found")


@pytest.fixture()
def config(tmp_path: Path) -> Config:
    return Config(
        username="2025000001",
        password="secret",
        base_url="https://cg.test",
        workspace=tmp_path,
        state_dir=tmp_path / "state",
        captcha_retries=3,
    )


@pytest.fixture()
def platform(config: Config, make_http):
    fake = FakePlatform()
    http = make_http(fake.handler, base_url="https://cg.test")
    return fake, http


def test_fetch_captcha(platform):
    _fake, http = platform
    assert fetch_captcha(http) == PNG


def test_fetch_captcha_rejects_html(config: Config, make_http):
    http = make_http(lambda request: httpx2.Response(200, text="<html>"))
    with pytest.raises(CaptchaError, match="不是图片"):
        fetch_captcha(http)


def test_is_authenticated_false_before_login(platform):
    _fake, http = platform
    assert not is_authenticated(http)


def test_login_success(platform, config: Config):
    fake, http = platform
    login(http, config, StaticSolver("GOOD"))
    assert fake.posts == 1
    assert is_authenticated(http)


def test_login_retries_on_wrong_captcha(platform, config: Config):
    fake, http = platform
    login(http, config, SequenceSolver(["BAD", "ALSO_BAD", "GOOD"]))
    assert fake.posts == 3
    assert fake.logged


def test_login_exhausts_retries(platform, config: Config):
    fake, http = platform
    with pytest.raises(AuthError, match="3 次"):
        login(http, config, SequenceSolver(["BAD", "BAD", "BAD"]))
    assert fake.posts == 3


def test_login_static_solver_single_attempt(platform, config: Config):
    fake, http = platform
    with pytest.raises(AuthError, match="1 次"):
        login(http, config, StaticSolver("BAD"))
    assert fake.posts == 1


def test_login_credential_error_is_fatal(platform, config: Config):
    fake, http = platform
    fake.fail_mode = "credential"
    with pytest.raises(AuthError, match="密码错误"):
        login(http, config, StaticSolver("GOOD"))


def test_ensure_login_skips_when_session_valid(platform, config: Config):
    fake, http = platform
    assert ensure_login(http, config, lambda: StaticSolver("GOOD"))
    assert fake.posts == 1
    assert not ensure_login(http, config, lambda: StaticSolver("GOOD"))
    assert fake.posts == 1


def test_manual_solver_non_tty_raises(tmp_path: Path, monkeypatch):
    solver = ManualSolver(tmp_path)
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    with pytest.raises(CaptchaError, match="非交互"):
        solver.solve(PNG)


def test_looks_authenticated():
    assert looks_authenticated(httpx2.Response(200, text="loginproc.jsp?logout=true"))
    assert looks_authenticated(httpx2.Response(200, text="选择课程"))
    assert looks_authenticated(
        httpx2.Response(200, text='<a href="courselist.jsp?courseID=21">机器学习</a>')
    )
    assert not looks_authenticated(httpx2.Response(200, text="验证码错误"))
    # 未登录时平台会返回 200 + 空白页
    assert not looks_authenticated(httpx2.Response(200, text="   \n  "))
