"""登录、会话检测与失效重登。"""

from __future__ import annotations

import sys

from .captcha import CaptchaSolver, StaticSolver
from .config import Config
from .crypto import encrypt_password
from .errors import AuthError, CaptchaError
from .http import HttpClient

CAPTCHA_PATH = "/cgjiaoyan"
LOGIN_PATH = "/login/loginproc.jsp"
HOME_PATH = "/courselist.jsp"

_CAPTCHA_ERRORS = ("验证码错误", "验证码不正确", "验证码已失效", "验证码过期")
_CREDENTIAL_ERRORS = ("用户名或密码错误", "密码错误", "用户名不存在", "账号不存在", "用户不存在")


def fetch_captcha(client: HttpClient) -> bytes:
    response = client.get(CAPTCHA_PATH, headers={"Referer": client.base_url + "/"}, timeout=30)
    if response.status_code != 200 or not response.content:
        raise CaptchaError(f"获取验证码失败：HTTP {response.status_code}")
    if not response.content.startswith(b"\x89PNG") and not response.content.startswith(b"\xff\xd8"):
        raise CaptchaError(
            f"验证码响应不是图片（Content-Type={response.headers.get('content-type')!r}），"
            "可能需要先访问登录页"
        )
    return response.content


def _matches(text: str, needles: tuple[str, ...]) -> str | None:
    for needle in needles:
        if needle in text:
            return needle
    return None


def looks_authenticated(response: object) -> bool:
    """根据响应内容判断是否处于已登录状态。"""
    text = getattr(response, "text", "") or ""
    try:
        final_url = str(response.url)
    except RuntimeError:
        final_url = ""
    if "loginproc.jsp?logout=true" in text:
        return True
    if "loginproc" in final_url or "login.jsp" in final_url:
        return False
    # 未登录时平台可能返回 200 + 空白页，必须看到课程列表/导航才算有效。
    return "选择课程" in text or "courselist.jsp?courseID=" in text


def is_authenticated(client: HttpClient) -> bool:
    response = client.get(HOME_PATH)
    if response.status_code != 200:
        return False
    final_url = str(response.url)
    if "loginproc" in final_url or "login.jsp" in final_url:
        return False
    return looks_authenticated(response)


def _login_once(client: HttpClient, config: Config, code: str) -> tuple[bool, str | None]:
    payload = {
        "IndexStyle": "1",
        "stid": config.username,
        "pwd": encrypt_password(config.password),
        "captchaCode": code,
    }
    response = client.post(
        LOGIN_PATH,
        data=payload,
        headers={"Referer": client.base_url + "/", "Origin": client.base_url},
        timeout=40,
    )
    if response.status_code != 200:
        raise AuthError(f"登录接口返回 HTTP {response.status_code}")
    if looks_authenticated(response):
        return True, None
    text = response.text or ""
    captcha_error = _matches(text, _CAPTCHA_ERRORS)
    if captcha_error:
        return False, f"验证码错误（{captcha_error}）"
    credential_error = _matches(text, _CREDENTIAL_ERRORS)
    if credential_error:
        raise AuthError(f"登录失败：{credential_error}，请检查 config.json 中的学号/密码")
    return False, "未知的登录失败响应（可能需要更新解析规则）"


def login(client: HttpClient, config: Config, solver: CaptchaSolver) -> None:
    """执行登录；验证码错误时自动重新获取并重试。"""
    attempts = 1 if isinstance(solver, StaticSolver) else config.captcha_retries
    last_reason: str | None = None
    for attempt in range(1, attempts + 1):
        image = fetch_captcha(client)
        try:
            code = solver.solve(image)
        except CaptchaError as exc:
            last_reason = str(exc)
            _log(f"第 {attempt}/{attempts} 次：{exc}")
            continue
        ok, reason = _login_once(client, config, code)
        if ok:
            client.save_cookies()
            return
        last_reason = reason
        _log(f"第 {attempt}/{attempts} 次登录失败：{reason}")
    raise AuthError(f"登录失败（{attempts} 次）：{last_reason or '验证码无法识别'}")


def ensure_login(
    client: HttpClient, config: Config, solver_factory, *, force: bool = False
) -> bool:
    """确认会话有效；必要时登录。返回是否执行了登录。"""
    if not force and client.has_cookies() and is_authenticated(client):
        return False
    login(client, config, solver_factory())
    if not is_authenticated(client):
        raise AuthError("登录流程结束但会话仍无效，请重试")
    return True


def _log(message: str) -> None:
    print(message, file=sys.stderr)
