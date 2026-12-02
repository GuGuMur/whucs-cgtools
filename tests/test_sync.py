from __future__ import annotations

import json
from pathlib import Path

import pytest

from src.crypto import hash_notebook, sha256_bytes
from src.errors import RemotePermissionError, SyncError
from src.jupyter import RemoteContent, RemoteFile, is_excluded
from src.sync import (
    BOTH_CHANGED,
    BOTH_DELETED,
    BOTH_SAME,
    LOCAL_CHANGED,
    LOCAL_DELETED,
    LOCAL_ONLY,
    REMOTE_CHANGED,
    REMOTE_DELETED,
    REMOTE_INACCESSIBLE,
    REMOTE_ONLY,
    UNCHANGED,
    FileEntry,
    LocalFile,
    Manifest,
    classify,
    plan,
    run_sync,
    scan_local,
)

NOTEBOOK = {
    "cells": [{"cell_type": "markdown", "metadata": {}, "source": ["# 实验"]}],
    "metadata": {},
    "nbformat": 4,
    "nbformat_minor": 4,
}


def text(payload: str) -> RemoteContent:
    return RemoteContent(path="", kind="file", fmt="text", payload=payload, size=len(payload))


def notebook(payload: dict | None = None) -> RemoteContent:
    return RemoteContent(path="", kind="notebook", fmt="json", payload=payload or NOTEBOOK, size=10)


class MemStore:
    def __init__(self, files: dict[str, RemoteContent] | None = None) -> None:
        self.files = dict(files or {})
        self.fail: set[str] = set()
        self.deleted: list[str] = []

    def list_tree(self, excludes=()):
        return {
            path: RemoteFile(path, content.kind, content.size, content.content_hash)
            for path, content in self.files.items()
            if not is_excluded(path, excludes)
        }

    def read(self, path: str) -> RemoteContent:
        if path in self.fail:
            raise RemotePermissionError(f"cannot read {path}")
        return self.files[path]

    def write(self, path: str, content: RemoteContent) -> None:
        self.files[path] = content

    def delete(self, path: str) -> None:
        self.files.pop(path, None)
        self.deleted.append(path)


def write_local(root: Path, rel: str, data: bytes | str) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(data, str):
        path.write_text(data, encoding="utf-8")
    else:
        path.write_bytes(data)
    return path


def read_local(root: Path, rel: str) -> bytes:
    return (root / rel).read_bytes()


@pytest.fixture()
def lab(tmp_path: Path) -> Path:
    root = tmp_path / "lab"
    root.mkdir()
    return root


def test_classify_matrix():
    base = FileEntry("l0", "r0")
    assert classify(None, LocalFile("a", 1, "h", "file"), None) == LOCAL_ONLY
    assert classify(None, None, RemoteFile("a", "file", 1, "h")) == REMOTE_ONLY
    assert (
        classify(None, LocalFile("a", 1, "h", "file"), RemoteFile("a", "file", 1, "h")) == BOTH_SAME
    )
    assert (
        classify(None, LocalFile("a", 1, "h1", "file"), RemoteFile("a", "file", 1, "h2"))
        == "new-conflict"
    )
    assert classify(base, None, None) == BOTH_DELETED
    assert (
        classify(base, LocalFile("a", 1, "l0", "file"), RemoteFile("a", "file", 1, "r0"))
        == UNCHANGED
    )
    assert (
        classify(base, LocalFile("a", 1, "l1", "file"), RemoteFile("a", "file", 1, "r0"))
        == LOCAL_CHANGED
    )
    assert (
        classify(base, LocalFile("a", 1, "l0", "file"), RemoteFile("a", "file", 1, "r1"))
        == REMOTE_CHANGED
    )
    assert (
        classify(base, LocalFile("a", 1, "l1", "file"), RemoteFile("a", "file", 1, "r1"))
        == BOTH_CHANGED
    )
    assert (
        classify(base, LocalFile("a", 1, "same", "file"), RemoteFile("a", "file", 1, "same"))
        == BOTH_SAME
    )
    assert classify(base, None, RemoteFile("a", "file", 1, "r1")) == BOTH_CHANGED
    assert classify(base, LocalFile("a", 1, "l1", "file"), None) == BOTH_CHANGED
    assert (
        classify(base, LocalFile("a", 1, "x", "file"), RemoteFile("a", "file", 1, None))
        == REMOTE_INACCESSIBLE
    )


def test_plan_directions():
    base = {"a": FileEntry("l0", "r0")}
    local = {"a": LocalFile("a", 1, "l1", "file")}
    remote = {"a": RemoteFile("a", "file", 1, "r0")}
    pull = plan("pull", base, local, remote)[0]
    push = plan("push", base, local, remote)[0]
    status = plan("status", base, local, remote)[0]
    assert pull.action == "none" and pull.category == LOCAL_CHANGED
    assert push.action == "push"
    assert status.category == LOCAL_CHANGED


def test_pull_then_status_unchanged(lab: Path):
    store = MemStore({"a.txt": text("hello"), "nb.ipynb": notebook()})
    manifest = Manifest()
    report = run_sync("pull", lab, store, manifest)
    assert not report.conflicts and not report.errors
    assert read_local(lab, "a.txt") == b"hello"
    assert json.loads(read_local(lab, "nb.ipynb")) == NOTEBOOK
    assert manifest.files["a.txt"].local_hash == sha256_bytes(b"hello")
    assert manifest.files["nb.ipynb"].local_hash == hash_notebook(NOTEBOOK)

    status = run_sync("status", lab, store, manifest)
    assert {d.category for d in status.decisions} == {UNCHANGED}

    # 重启后 manifest 仍然有效
    reloaded = Manifest.load(lab)
    assert set(reloaded.files) == {"a.txt", "nb.ipynb"}


def test_local_change_pull_skips_push_sends(lab: Path):
    store = MemStore({"a.txt": text("v1")})
    manifest = Manifest()
    run_sync("pull", lab, store, manifest)
    write_local(lab, "a.txt", "v2")

    status = run_sync("status", lab, store, manifest)
    assert status.decisions[0].category == LOCAL_CHANGED

    pull = run_sync("pull", lab, store, manifest)
    assert pull.decisions[0].action == "none"
    assert read_local(lab, "a.txt") == b"v2"

    push = run_sync("push", lab, store, manifest)
    assert push.decisions[0].action == "push"
    assert store.files["a.txt"].payload == "v2"
    assert read_local(lab, "a.txt") == b"v2"


def test_remote_change_pull_backs_up(lab: Path):
    store = MemStore({"a.txt": text("v1")})
    manifest = Manifest()
    run_sync("pull", lab, store, manifest)
    store.files["a.txt"] = text("v2")

    status = run_sync("status", lab, store, manifest)
    assert status.decisions[0].category == REMOTE_CHANGED
    pull = run_sync("pull", lab, store, manifest)
    assert pull.decisions[0].action == "pull"
    assert read_local(lab, "a.txt") == b"v2"

    backups = list((lab / ".whucs" / "backup").rglob("a.txt"))
    assert backups and backups[-1].read_bytes() == b"v1"


def test_conflict_blocks_and_force_resolves(lab: Path):
    store = MemStore({"a.txt": text("v1")})
    manifest = Manifest()
    run_sync("pull", lab, store, manifest)
    write_local(lab, "a.txt", "local")
    store.files["a.txt"] = text("remote")

    status = run_sync("status", lab, store, manifest)
    assert status.decisions[0].category == BOTH_CHANGED

    report = run_sync("pull", lab, store, manifest)
    assert report.conflicts and report.conflicts[0].path == "a.txt"
    assert read_local(lab, "a.txt") == b"local"

    forced = run_sync("pull", lab, store, manifest, force=True)
    assert forced.conflicts == []
    assert read_local(lab, "a.txt") == b"remote"
    backups = list((lab / ".whucs" / "backup").rglob("a.txt"))
    assert backups[-1].read_bytes() == b"local"


def test_new_conflict_without_manifest(lab: Path):
    write_local(lab, "a.txt", "mine")
    store = MemStore({"a.txt": text("theirs")})
    report = run_sync("pull", lab, store, Manifest())
    assert report.conflicts[0].category == "new-conflict"
    assert read_local(lab, "a.txt") == b"mine"


def test_push_creates_and_updates(lab: Path):
    write_local(lab, "a.txt", "v1")
    write_local(lab, "nb.ipynb", json.dumps(NOTEBOOK, ensure_ascii=False))
    store = MemStore()
    manifest = Manifest()
    report = run_sync("push", lab, store, manifest)
    assert {d.action for d in report.decisions} == {"push"}
    assert store.files["a.txt"].payload == "v1"
    assert store.files["nb.ipynb"].kind == "notebook"
    assert store.files["nb.ipynb"].payload == NOTEBOOK
    assert manifest.files["nb.ipynb"].remote_hash == hash_notebook(NOTEBOOK)

    write_local(lab, "a.txt", "v2")
    run_sync("push", lab, store, manifest)
    assert store.files["a.txt"].payload == "v2"
    assert run_sync("status", lab, store, manifest).decisions[0].category == UNCHANGED


def test_push_binary_uses_base64(lab: Path):
    write_local(lab, "blob.bin", b"\x00\xff\xfe")
    store = MemStore()
    run_sync("push", lab, store, Manifest())
    assert store.files["blob.bin"].fmt == "base64"
    assert store.files["blob.bin"].payload == b"\x00\xff\xfe"


def test_local_deletion_pushes_remote_deletion(lab: Path):
    store = MemStore({"a.txt": text("v1")})
    manifest = Manifest()
    run_sync("pull", lab, store, manifest)
    (lab / "a.txt").unlink()

    status = run_sync("status", lab, store, manifest)
    assert status.decisions[0].category == LOCAL_DELETED
    pull = run_sync("pull", lab, store, manifest)
    assert pull.decisions[0].action == "none"
    assert not (lab / "a.txt").exists()

    push = run_sync("push", lab, store, manifest)
    assert push.decisions[0].action == "delete-remote"
    assert "a.txt" not in store.files
    assert "a.txt" not in manifest.files


def test_remote_deletion_pulls_deletion(lab: Path):
    store = MemStore({"a.txt": text("v1")})
    manifest = Manifest()
    run_sync("pull", lab, store, manifest)
    del store.files["a.txt"]

    status = run_sync("status", lab, store, manifest)
    assert status.decisions[0].category == REMOTE_DELETED
    pull = run_sync("pull", lab, store, manifest)
    assert pull.decisions[0].action == "delete-local"
    assert not (lab / "a.txt").exists()
    assert "a.txt" not in manifest.files


def test_dry_run_writes_nothing(lab: Path):
    store = MemStore({"a.txt": text("v1")})
    manifest = Manifest()
    report = run_sync("pull", lab, store, manifest, dry_run=True)
    assert [d.action for d in report.applied] == ["pull"]
    assert not (lab / "a.txt").exists()
    assert manifest.files == {}


def test_excludes_are_applied(lab: Path):
    write_local(lab, ".ipynb_checkpoints/x.ipynb", "{}")
    write_local(lab, "keep.txt", "k")
    store = MemStore({".cache/blob": text("x")})
    local = scan_local(lab, [".ipynb_checkpoints/**", ".cache/**", ".whucs/**"])
    assert set(local) == {"keep.txt"}
    manifest = Manifest()
    run_sync("push", lab, store, manifest, excludes=[".ipynb_checkpoints/**", ".cache/**"])
    assert "keep.txt" in store.files
    assert ".ipynb_checkpoints/x.ipynb" not in store.files


def test_inaccessible_remote_is_reported_not_crash(lab: Path):
    store = MemStore({"locked.txt": text("x")})
    store.fail.add("locked.txt")
    report = run_sync("status", lab, store, Manifest())
    assert report.decisions[0].category == REMOTE_INACCESSIBLE
    assert report.inaccessible
    pull = run_sync("pull", lab, store, Manifest())
    assert pull.decisions[0].action == "none"
    assert not (lab / "locked.txt").exists()


def test_manifest_roundtrip(lab: Path):
    manifest = Manifest(
        assign_id=902,
        guide_id=2211,
        title="KNN-介绍",
        remote_root="work",
        notebook="work/kNN__.ipynb",
        files={"a.txt": FileEntry("l", "r", 3, "2026-01-01")},
    )
    manifest.save(lab)
    loaded = Manifest.load(lab)
    assert (loaded.assign_id, loaded.guide_id, loaded.title) == (902, 2211, "KNN-介绍")
    assert loaded.remote_root == "work"
    assert loaded.files["a.txt"].local_hash == "l"
    assert loaded.files["a.txt"].size == 3


def test_manifest_corrupt(lab: Path):
    path = lab / ".whucs" / "manifest.json"
    path.parent.mkdir(parents=True)
    path.write_text("{broken", encoding="utf-8")
    with pytest.raises(SyncError, match="损坏"):
        Manifest.load(lab)


def test_scan_local_rejects_symlinks(lab: Path):
    write_local(lab, "real.txt", "x")
    (lab / "link.txt").symlink_to(lab / "real.txt")
    assert set(scan_local(lab)) == {"real.txt"}


def test_include_filter_limits_sync(lab: Path):
    write_local(lab, "a.txt", "x")
    write_local(lab, "nb.ipynb", json.dumps(NOTEBOOK))
    store = MemStore()
    manifest = Manifest()
    report = run_sync("push", lab, store, manifest, include=["*.ipynb"])
    assert [d.path for d in report.decisions] == ["nb.ipynb"]
    assert "nb.ipynb" in store.files
    assert "a.txt" not in store.files
    assert set(scan_local(lab, include=["*.ipynb"])) == {"nb.ipynb"}


def test_status_include_hides_other_manifest_entries(lab: Path):
    store = MemStore({"a.txt": text("x"), "nb.ipynb": notebook()})
    manifest = Manifest()
    run_sync("pull", lab, store, manifest)
    status = run_sync("status", lab, store, manifest, include=["*.ipynb"])
    assert [d.path for d in status.decisions] == ["nb.ipynb"]
    assert status.decisions[0].category == UNCHANGED


def test_include_filter_on_pull(lab: Path):
    store = MemStore({"a.txt": text("x"), "nb.ipynb": notebook()})
    manifest = Manifest()
    run_sync("pull", lab, store, manifest, include=["*.ipynb"])
    assert (lab / "nb.ipynb").is_file()
    assert not (lab / "a.txt").exists()
    assert set(manifest.files) == {"nb.ipynb"}
