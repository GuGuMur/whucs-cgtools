from __future__ import annotations

from pathlib import Path

import httpx2
import pytest

from src.errors import EnvError
from src.platform import Guide
from src.service import pick_local_dir, wait_ready


def test_wait_ready_polls_until_200(make_http):
    codes = [503, 502, 404, 200]
    seen = []

    def handler(request):
        seen.append(request.url.path)
        return httpx2.Response(codes.pop(0))

    http = make_http(lambda request: handler(request))
    wait_ready(http, "cid", tries=5, interval=0)
    assert seen[0] == "/cid/api/status"
    assert len(seen) == 4


def test_wait_ready_gives_up(make_http):
    http = make_http(lambda request: httpx2.Response(503))
    with pytest.raises(EnvError, match="尚未就绪"):
        wait_ready(http, "cid", tries=3, interval=0)


def test_wait_ready_generic_error(make_http):
    http = make_http(lambda request: httpx2.Response(500))
    with pytest.raises(EnvError):
        wait_ready(http, "cid", tries=3, interval=0)


def test_pick_local_dir_reuses_existing(tmp_path: Path):
    guide = Guide(assign_id=902, guide_id=2211, title="KNN-介绍")
    created = tmp_path / "labs" / "902" / "2211-旧标题"
    created.mkdir(parents=True)
    assert pick_local_dir(tmp_path, guide) == created

    other = Guide(assign_id=902, guide_id=313, title="验证01")
    assert pick_local_dir(tmp_path, other) == tmp_path / "labs" / "902" / "313-验证01"
