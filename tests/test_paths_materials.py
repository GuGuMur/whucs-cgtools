from __future__ import annotations

import io
import tarfile
import zipfile
from pathlib import Path

import pytest

from src.errors import PlatformError, SyncError
from src.materials import extract_auto, safe_extract_tar, safe_extract_zip
from src.paths import find_manifest_root, guide_dir, safe_join


def build_tar(members: dict[str, bytes], *, symlink: str | None = None) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for name, data in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
        if symlink:
            info = tarfile.TarInfo(symlink)
            info.type = tarfile.SYMTYPE
            info.linkname = "/etc/passwd"
            archive.addfile(info)
    return buffer.getvalue()


def test_safe_extract_tar(tmp_path: Path):
    data = build_tar({"pkg/a.txt": b"hello", "pkg/sub/b.txt": b"world"})
    written = safe_extract_tar(data, tmp_path)
    assert sorted(p.name for p in written) == ["a.txt", "b.txt"]
    assert (tmp_path / "pkg" / "a.txt").read_bytes() == b"hello"


def test_tar_traversal_rejected(tmp_path: Path):
    data = build_tar({"../evil.txt": b"x"})
    with pytest.raises(PlatformError, match="不安全路径"):
        safe_extract_tar(data, tmp_path)
    assert not (tmp_path.parent / "evil.txt").exists()


def test_tar_symlink_skipped(tmp_path: Path):
    data = build_tar({"pkg/a.txt": b"hello"}, symlink="pkg/link")
    written = safe_extract_tar(data, tmp_path)
    assert [p.name for p in written] == ["a.txt"]
    assert not (tmp_path / "pkg" / "link").exists()


def test_zip_extract_and_traversal(tmp_path: Path):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("pkg/a.txt", "hello")
    written = safe_extract_zip(buffer.getvalue(), tmp_path / "out")
    assert written[0].read_text() == "hello"

    evil = io.BytesIO()
    with zipfile.ZipFile(evil, "w") as archive:
        archive.writestr("../evil.txt", "x")
    with pytest.raises(PlatformError, match="不安全路径"):
        safe_extract_zip(evil.getvalue(), tmp_path / "bad")


def test_extract_auto(tmp_path: Path):
    tar_bytes = build_tar({"a.txt": b"x"})
    extract_auto(tar_bytes, tmp_path / "tar")
    assert (tmp_path / "tar" / "a.txt").exists()

    zip_bytes = io.BytesIO()
    with zipfile.ZipFile(zip_bytes, "w") as archive:
        archive.writestr("b.txt", "y")
    extract_auto(zip_bytes.getvalue(), tmp_path / "zip")
    assert (tmp_path / "zip" / "b.txt").exists()

    with pytest.raises(PlatformError, match="无法识别"):
        extract_auto(b"plain text", tmp_path / "none")


def test_safe_join(tmp_path: Path):
    assert safe_join(tmp_path, "a/b.txt") == tmp_path / "a" / "b.txt"
    for bad in ["../x", "/etc/passwd", "a/../../b", "", "."]:
        with pytest.raises(SyncError):
            safe_join(tmp_path, bad)


def test_find_manifest_root(tmp_path: Path):
    nested = tmp_path / "lab" / ".whucs"
    nested.mkdir(parents=True)
    (nested / "manifest.json").write_text("{}", encoding="utf-8")
    deep = tmp_path / "lab" / "a" / "b"
    deep.mkdir(parents=True)
    assert find_manifest_root(deep) == tmp_path / "lab"
    assert find_manifest_root(tmp_path / "lab") == tmp_path / "lab"
    assert find_manifest_root(tmp_path) is None


def test_guide_dir_layout(tmp_path: Path):
    path = guide_dir(tmp_path, 902, 2211, "KNN-介绍")
    assert path == tmp_path / "labs" / "902" / "2211-KNN-介绍"
