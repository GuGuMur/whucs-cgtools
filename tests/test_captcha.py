from __future__ import annotations

import sys
import types
from pathlib import Path

import pytest

from src.captcha import CaptchaError, DdddOcrSolver, build_solver


class _NewApi:
    def classification(self, image: bytes) -> str:
        return "Auhp2"


class _OldApi:
    def classify(self, image: bytes) -> str:
        return " jWAxN \n"


def _install_fake(monkeypatch, ocr_class):
    module = types.SimpleNamespace(DdddOcr=ocr_class)
    monkeypatch.setitem(sys.modules, "ddddocr", module)


def test_ddddocr_new_api(monkeypatch):
    _install_fake(monkeypatch, lambda **kwargs: _NewApi())
    assert DdddOcrSolver().solve(b"png") == "Auhp2"


def test_ddddocr_old_api_and_sanitize(monkeypatch):
    _install_fake(monkeypatch, lambda **kwargs: _OldApi())
    assert DdddOcrSolver().solve(b"png") == "jWAxN"


def test_ddddocr_empty_result(monkeypatch):
    class Empty:
        def classification(self, image: bytes) -> str:
            return "  "

    _install_fake(monkeypatch, lambda **kwargs: Empty())
    with pytest.raises(CaptchaError, match="未识别"):
        DdddOcrSolver().solve(b"png")


def test_ddddocr_exception_wrapped(monkeypatch):
    class Broken:
        def classification(self, image: bytes) -> str:
            raise RuntimeError("boom")

    _install_fake(monkeypatch, lambda **kwargs: Broken())
    with pytest.raises(CaptchaError, match="boom"):
        DdddOcrSolver().solve(b"png")


def test_build_solver_static_and_manual(tmp_path: Path):
    assert build_solver("auto", tmp_path, "ABCD").solve(b"x") == "ABCD"
    manual = build_solver("manual", tmp_path)
    assert manual.name == "manual"
    with pytest.raises(CaptchaError, match="未知"):
        build_solver("magic", tmp_path)
