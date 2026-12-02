from __future__ import annotations

import json
from pathlib import Path

import httpx2
import pytest

from src.http import HttpClient

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


@pytest.fixture()
def make_http(tmp_path: Path):
    def _make(handler, *, base_url: str = "https://cg.test") -> HttpClient:
        return HttpClient(
            base_url,
            tmp_path / "cookies.json",
            transport=httpx2.MockTransport(handler),
        )

    return _make


@pytest.fixture()
def sample_config(tmp_path: Path) -> Path:
    path = tmp_path / "config.json"
    path.write_text(
        json.dumps({"username": "2025000001", "password": "secret"}, ensure_ascii=False),
        encoding="utf-8",
    )
    path.chmod(0o600)
    return path
