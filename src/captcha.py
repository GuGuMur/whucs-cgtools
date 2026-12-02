"""验证码识别策略。

默认优先使用本地 OCR（``ddddocr``，需要安装可选依赖 ``whucs-cgtools[ocr]``），
没有安装且处于交互终端时退回人工识读，也可以用 ``--captcha`` 直接传入。
"""

from __future__ import annotations

import re
import sys
from pathlib import Path
from typing import Protocol

from .errors import CaptchaError

_ALLOWED = re.compile(r"[0-9A-Za-z]+")


class CaptchaSolver(Protocol):
    name: str

    def solve(self, image: bytes) -> str: ...


class StaticSolver:
    """直接使用用户提供的验证码（只尝试一次）。"""

    name = "static"
    single_shot = True

    def __init__(self, code: str) -> None:
        code = code.strip()
        if not code:
            raise CaptchaError("--captcha 不能为空")
        self.code = code

    def solve(self, image: bytes) -> str:
        return self.code


class DdddOcrSolver:
    name = "ddddocr"
    single_shot = False

    def __init__(self) -> None:
        try:
            import ddddocr  # type: ignore[import-not-found]
        except ImportError as exc:
            raise CaptchaError(
                "未安装 ddddocr。安装可选依赖：uv sync --extra ocr，或直接使用 --captcha 传入验证码"
            ) from exc
        self._ocr = ddddocr.DdddOcr(show_ad=False)

    def solve(self, image: bytes) -> str:
        # ddddocr 1.5 用 classify，1.6 改为 classification
        classify = getattr(self._ocr, "classification", None) or getattr(
            self._ocr, "classify", None
        )
        if classify is None:
            raise CaptchaError("ddddocr 版本不兼容：找不到 classify/classification 方法")
        try:
            raw = classify(image)
        except Exception as exc:  # ddddocr/onnxruntime 的异常类型不稳定
            raise CaptchaError(f"OCR 识别出错：{exc}") from exc
        code = "".join(_ALLOWED.findall(str(raw or "")))
        if not code:
            raise CaptchaError("OCR 未识别出验证码")
        return code


class ManualSolver:
    """把验证码保存到文件，由用户识读后输入。"""

    name = "manual"
    single_shot = False

    def __init__(self, save_dir: Path) -> None:
        self.save_path = Path(save_dir) / "captcha.png"

    def solve(self, image: bytes) -> str:
        self.save_path.parent.mkdir(parents=True, exist_ok=True)
        self.save_path.write_bytes(image)
        if not sys.stdin.isatty():
            raise CaptchaError(
                f"验证码已保存到 {self.save_path}；当前非交互环境，请识读后用 --captcha 传入"
            )
        print(f"验证码图片：{self.save_path}", file=sys.stderr)
        code = input("请输入验证码：").strip()
        if not code:
            raise CaptchaError("验证码为空")
        return code


def build_solver(kind: str, state_dir: Path, captcha_code: str | None = None) -> CaptchaSolver:
    """``kind`` 取 auto / ddddocr / manual。"""
    if captcha_code:
        return StaticSolver(captcha_code)
    if kind == "ddddocr":
        return DdddOcrSolver()
    if kind == "manual":
        return ManualSolver(state_dir)
    if kind != "auto":
        raise CaptchaError(f"未知的验证码方式：{kind}")
    try:
        return DdddOcrSolver()
    except CaptchaError:
        if sys.stdin.isatty():
            print("提示：未安装 ddddocr，改用人工识读验证码。", file=sys.stderr)
            return ManualSolver(state_dir)
        raise
