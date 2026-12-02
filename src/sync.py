"""guide 级三方同步（base / local / remote）。

- base：上次成功同步时记录在 ``.whucs/manifest.json`` 的本地与远端哈希
- local：本地工作目录（``labs/<assign>/<guide>-<title>``）
- remote：Jupyter 容器里 notebook 所在目录

核心函数不直接联网，远端由 ``RemoteStore`` 抽象，便于单测。
"""

from __future__ import annotations

import json
import os
import posixpath
import shutil
import time
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Protocol

from .crypto import hash_notebook, sha256_bytes
from .errors import RemotePermissionError, SyncError
from .jupyter import JupyterClient, RemoteContent, RemoteFile, is_excluded
from .paths import backup_dir, manifest_path, safe_join

MANIFEST_VERSION = 1


# ---------------------------------------------------------------------------
# manifest
# ---------------------------------------------------------------------------
@dataclass
class FileEntry:
    local_hash: str | None
    remote_hash: str | None
    size: int = 0
    synced_at: str = ""

    def to_json(self) -> dict:
        data = {"local_hash": self.local_hash, "remote_hash": self.remote_hash}
        if self.size:
            data["size"] = self.size
        if self.synced_at:
            data["synced_at"] = self.synced_at
        return data

    @classmethod
    def from_json(cls, data: dict) -> FileEntry:
        return cls(
            local_hash=data.get("local_hash"),
            remote_hash=data.get("remote_hash"),
            size=int(data.get("size") or 0),
            synced_at=str(data.get("synced_at") or ""),
        )


@dataclass
class Manifest:
    assign_id: int | None = None
    guide_id: int | None = None
    title: str = ""
    remote_root: str = ""
    notebook: str | None = None
    files: dict[str, FileEntry] = field(default_factory=dict)

    @classmethod
    def load(cls, local_dir: Path) -> Manifest:
        path = manifest_path(local_dir)
        if not path.is_file():
            return cls()
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise SyncError(f"同步状态文件损坏：{path}（{exc}）") from exc
        raw_files = data.get("files") or {}
        if not isinstance(raw_files, dict):
            raise SyncError(f"同步状态文件格式错误：{path}")
        files = {}
        for rel, entry in raw_files.items():
            if isinstance(entry, dict):
                files[rel] = FileEntry.from_json(entry)
        return cls(
            assign_id=data.get("assign_id"),
            guide_id=data.get("guide_id"),
            title=str(data.get("title") or ""),
            remote_root=str(data.get("remote_root") or ""),
            notebook=data.get("notebook"),
            files=files,
        )

    def save(self, local_dir: Path) -> None:
        payload = {
            "version": MANIFEST_VERSION,
            "assign_id": self.assign_id,
            "guide_id": self.guide_id,
            "title": self.title,
            "remote_root": self.remote_root,
            "notebook": self.notebook,
            "files": {rel: entry.to_json() for rel, entry in sorted(self.files.items())},
        }
        path = manifest_path(local_dir)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, path)


# ---------------------------------------------------------------------------
# 本地扫描
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class LocalFile:
    path: str
    size: int
    content_hash: str
    kind: str


def _hash_local(path: Path, rel: str) -> str:
    data = path.read_bytes()
    if rel.endswith(".ipynb"):
        try:
            return hash_notebook(json.loads(data.decode("utf-8")))
        except (json.JSONDecodeError, UnicodeDecodeError):
            pass
    return sha256_bytes(data)


def scan_local(
    root: Path, excludes: Iterable[str] = (), include: Iterable[str] = ()
) -> dict[str, LocalFile]:
    root = Path(root)
    if not root.exists():
        return {}
    if not root.is_dir():
        raise SyncError(f"本地同步目录不是目录：{root}")
    patterns = tuple(excludes)
    includes = tuple(include)
    result: dict[str, LocalFile] = {}
    for current, dirnames, filenames in os.walk(root):
        current_path = Path(current)
        rel_dir = current_path.relative_to(root).as_posix()
        rel_dir = "" if rel_dir == "." else rel_dir
        kept = []
        for name in sorted(dirnames):
            rel = f"{rel_dir}/{name}" if rel_dir else name
            if name == ".whucs" or is_excluded(rel, patterns):
                continue
            kept.append(name)
        dirnames[:] = kept
        for name in sorted(filenames):
            rel = f"{rel_dir}/{name}" if rel_dir else name
            if is_excluded(rel, patterns):
                continue
            if includes and not is_excluded(rel, includes):
                continue
            path = current_path / name
            if path.is_symlink() or not path.is_file():
                continue
            stat = path.stat()
            kind = "notebook" if rel.endswith(".ipynb") else "file"
            result[rel] = LocalFile(
                path=rel, size=stat.st_size, content_hash=_hash_local(path, rel), kind=kind
            )
    return result


# ---------------------------------------------------------------------------
# 决策
# ---------------------------------------------------------------------------
UNCHANGED = "unchanged"
LOCAL_ONLY = "local-only"
REMOTE_ONLY = "remote-only"
LOCAL_CHANGED = "local-changed"
REMOTE_CHANGED = "remote-changed"
BOTH_CHANGED = "both-changed"
BOTH_SAME = "both-same"
LOCAL_DELETED = "local-deleted"
REMOTE_DELETED = "remote-deleted"
BOTH_DELETED = "both-deleted"
NEW_CONFLICT = "new-conflict"
REMOTE_INACCESSIBLE = "remote-inaccessible"

PULL = "pull"
PUSH = "push"
DELETE_LOCAL = "delete-local"
DELETE_REMOTE = "delete-remote"
CONFLICT = "conflict"
NOOP = "none"


def classify(
    base: FileEntry | None,
    local: LocalFile | None,
    remote: RemoteFile | None,
) -> str:
    if remote is not None and remote.content_hash is None:
        return REMOTE_INACCESSIBLE
    if base is None:
        if local and remote:
            return BOTH_SAME if local.content_hash == remote.content_hash else NEW_CONFLICT
        if local:
            return LOCAL_ONLY
        if remote:
            return REMOTE_ONLY
        return UNCHANGED

    if local is None and remote is None:
        return BOTH_DELETED
    if local is None:
        if remote and remote.content_hash != base.remote_hash:
            return BOTH_CHANGED
        return LOCAL_DELETED
    if remote is None:
        if local.content_hash != base.local_hash:
            return BOTH_CHANGED
        return REMOTE_DELETED

    local_changed = local.content_hash != base.local_hash
    remote_changed = remote.content_hash != base.remote_hash
    if not local_changed and not remote_changed:
        return UNCHANGED
    if local_changed and not remote_changed:
        return LOCAL_CHANGED
    if not local_changed and remote_changed:
        return REMOTE_CHANGED
    if local.content_hash == remote.content_hash:
        return BOTH_SAME
    return BOTH_CHANGED


@dataclass(frozen=True)
class Decision:
    path: str
    category: str
    action: str
    reason: str

    @property
    def is_conflict(self) -> bool:
        return self.action == CONFLICT


_PULL_ACTIONS = {
    UNCHANGED: (NOOP, "已同步"),
    LOCAL_ONLY: (NOOP, "仅本地存在；pull 不处理，push 才会上传"),
    REMOTE_ONLY: (PULL, "远端新增"),
    LOCAL_CHANGED: (NOOP, "本地有修改；先 push 或加 --force 用远端覆盖"),
    REMOTE_CHANGED: (PULL, "远端有修改"),
    BOTH_SAME: (NOOP, "本地与远端已一致，更新同步基准"),
    LOCAL_DELETED: (NOOP, "本地已删除；先 push 删除远端，或 --force 恢复"),
    REMOTE_DELETED: (DELETE_LOCAL, "远端已删除"),
    BOTH_DELETED: (NOOP, "两边都已删除"),
    REMOTE_INACCESSIBLE: (NOOP, "远端不可读（课程原始文件），已跳过"),
}

_PUSH_ACTIONS = {
    UNCHANGED: (NOOP, "已同步"),
    LOCAL_ONLY: (PUSH, "本地新增"),
    REMOTE_ONLY: (NOOP, "远端新增；先 pull"),
    LOCAL_CHANGED: (PUSH, "本地有修改"),
    REMOTE_CHANGED: (NOOP, "远端有修改；先 pull 或加 --force 用本地覆盖"),
    BOTH_SAME: (NOOP, "本地与远端已一致，更新同步基准"),
    LOCAL_DELETED: (DELETE_REMOTE, "本地已删除"),
    REMOTE_DELETED: (NOOP, "远端已删除；先 pull 或 --force 重新上传"),
    BOTH_DELETED: (NOOP, "两边都已删除"),
    REMOTE_INACCESSIBLE: (NOOP, "远端不可读（课程原始文件），已跳过"),
}


def decide(direction: str, path: str, category: str, *, force: bool) -> Decision:
    if category == NEW_CONFLICT or category == BOTH_CHANGED:
        if force:
            action = PULL if direction == "pull" else PUSH
            return Decision(path, category, action, "冲突，按 --force 覆盖")
        return Decision(path, category, CONFLICT, "本地与远端都改过，且内容不同")

    table = _PULL_ACTIONS if direction == "pull" else _PUSH_ACTIONS
    action, reason = table.get(category, (NOOP, "无需处理"))
    if force:
        if direction == "pull" and category in (LOCAL_CHANGED, LOCAL_DELETED):
            action, reason = PULL, "按 --force 用远端覆盖本地"
        elif direction == "push" and category in (REMOTE_CHANGED, REMOTE_DELETED):
            action, reason = PUSH, "按 --force 用本地覆盖远端"
    return Decision(path, category, action, reason)


_STATUS_REASONS = {
    UNCHANGED: "本地与远端一致",
    LOCAL_ONLY: "仅本地存在，push 可上传",
    REMOTE_ONLY: "仅远端存在，pull 可拉取",
    LOCAL_CHANGED: "本地已修改，push 可上传",
    REMOTE_CHANGED: "远端已修改，pull 可拉取",
    BOTH_CHANGED: "双方都改过，需合并或 --force",
    BOTH_SAME: "内容一致，更新同步基准",
    LOCAL_DELETED: "本地已删除，push 会删除远端",
    REMOTE_DELETED: "远端已删除，pull 会删除本地",
    BOTH_DELETED: "双方都已删除",
    NEW_CONFLICT: "首次同步且内容不同，需选择一侧",
    REMOTE_INACCESSIBLE: "远端不可读（课程原始文件）",
}


def plan(
    direction: str,
    base_files: dict[str, FileEntry],
    local: dict[str, LocalFile],
    remote: dict[str, RemoteFile],
    *,
    force: bool = False,
) -> list[Decision]:
    if direction not in ("pull", "push", "status"):
        raise ValueError(f"未知方向：{direction}")
    paths = sorted(set(base_files) | set(local) | set(remote))
    decisions: list[Decision] = []
    for path in paths:
        category = classify(base_files.get(path), local.get(path), remote.get(path))
        if direction == "status":
            decision = Decision(path, category, NOOP, _STATUS_REASONS.get(category, ""))
        else:
            decision = decide(direction, path, category, force=force)
        decisions.append(decision)
    return decisions


# ---------------------------------------------------------------------------
# 远端抽象
# ---------------------------------------------------------------------------
class RemoteStore(Protocol):
    def list_tree(self, excludes: Iterable[str]) -> dict[str, RemoteFile]: ...

    def read(self, path: str) -> RemoteContent: ...

    def write(self, path: str, content: RemoteContent) -> None: ...

    def delete(self, path: str) -> None: ...


class JupyterStore:
    """把 ``JupyterClient`` 的容器绝对路径适配成相对 ``remote_root`` 的路径。"""

    def __init__(self, client: JupyterClient, remote_root: str) -> None:
        self.client = client
        self.remote_root = remote_root.strip("/")

    def _abs(self, rel: str) -> str:
        return posixpath.join(self.remote_root, rel) if self.remote_root else rel

    def list_tree(self, excludes: Iterable[str]) -> dict[str, RemoteFile]:
        tree = self.client.list_tree(self.remote_root, excludes=excludes)
        return {
            rel: RemoteFile(path=rel, kind=item.kind, size=item.size) for rel, item in tree.items()
        }

    def read(self, path: str) -> RemoteContent:
        content = self.client.read(self._abs(path))
        return RemoteContent(
            path=path,
            kind=content.kind,
            fmt=content.fmt,
            payload=content.payload,
            size=content.size,
        )

    def write(self, path: str, content: RemoteContent) -> None:
        parent = posixpath.dirname(self._abs(path))
        if parent:
            self.client.ensure_dir(parent)
        self.client.write(self._abs(path), content.kind, content.payload, content.fmt)

    def delete(self, path: str) -> None:
        self.client.delete(self._abs(path))


# ---------------------------------------------------------------------------
# 执行
# ---------------------------------------------------------------------------
@dataclass
class SyncReport:
    direction: str
    decisions: list[Decision] = field(default_factory=list)
    applied: list[Decision] = field(default_factory=list)
    conflicts: list[Decision] = field(default_factory=list)
    errors: list[tuple[str, str]] = field(default_factory=list)
    inaccessible: dict[str, str] = field(default_factory=dict)

    def category_counts(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for item in self.decisions:
            counts[item.category] = counts.get(item.category, 0) + 1
        return counts


def _local_blob(content: RemoteContent) -> bytes:
    if content.kind == "notebook":
        return (
            json.dumps(content.payload, ensure_ascii=False, indent=1, sort_keys=True) + "\n"
        ).encode("utf-8")
    if isinstance(content.payload, bytes):
        return content.payload
    return str(content.payload).encode("utf-8")


def _backup(local_dir: Path, rel: str, stamp: str) -> None:
    source = local_dir / rel
    if not source.exists():
        return
    target = backup_dir(local_dir) / stamp / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, target)


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".whucs-tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


def _hash_blob(rel: str, data: bytes) -> str:
    if rel.endswith(".ipynb"):
        try:
            return hash_notebook(json.loads(data.decode("utf-8")))
        except (json.JSONDecodeError, UnicodeDecodeError):
            pass
    return sha256_bytes(data)


def run_sync(
    direction: str,
    local_dir: Path,
    store: RemoteStore,
    manifest: Manifest,
    *,
    excludes: Iterable[str] = (),
    include: Iterable[str] = (),
    force: bool = False,
    dry_run: bool = False,
) -> SyncReport:
    includes = tuple(include)
    local = scan_local(local_dir, excludes, includes)
    remote_tree = {
        rel: item
        for rel, item in store.list_tree(excludes).items()
        if not includes or is_excluded(rel, includes)
    }
    remote: dict[str, RemoteFile] = {}
    contents: dict[str, RemoteContent] = {}
    inaccessible: dict[str, str] = {}
    for rel, item in remote_tree.items():
        try:
            content = store.read(rel)
        except RemotePermissionError as exc:
            inaccessible[rel] = str(exc)
            remote[rel] = RemoteFile(path=rel, kind=item.kind, size=item.size, content_hash=None)
            continue
        contents[rel] = content
        remote[rel] = RemoteFile(
            path=rel,
            kind=content.kind,
            size=item.size,
            content_hash=content.content_hash,
        )

    base_files = {
        path: entry
        for path, entry in manifest.files.items()
        if not includes or is_excluded(path, includes)
    }
    decisions = [
        replace(decision, reason=inaccessible[decision.path])
        if decision.path in inaccessible
        else decision
        for decision in plan(direction, base_files, local, remote, force=force)
    ]
    report = SyncReport(direction=direction, decisions=decisions, inaccessible=inaccessible)
    if direction == "status":
        return report

    stamp = time.strftime("%Y%m%d-%H%M%S")
    for decision in decisions:
        rel = decision.path
        if decision.action == CONFLICT:
            report.conflicts.append(decision)
            continue
        if decision.action == NOOP:
            # 两边一致但基准缺失/过期时，补齐基准。
            if decision.category == BOTH_SAME and rel in local and rel in remote:
                manifest.files[rel] = FileEntry(
                    local_hash=local[rel].content_hash,
                    remote_hash=remote[rel].content_hash,
                    size=local[rel].size,
                    synced_at=stamp,
                )
            elif decision.category == BOTH_DELETED:
                manifest.files.pop(rel, None)
            continue
        if dry_run:
            report.applied.append(decision)
            continue
        try:
            local_path = safe_join(local_dir, rel)
            if decision.action == PULL:
                content = contents[rel]
                _backup(local_dir, rel, stamp)
                data = _local_blob(content)
                _atomic_write(local_path, data)
                manifest.files[rel] = FileEntry(
                    local_hash=_hash_blob(rel, data),
                    remote_hash=content.content_hash,
                    size=len(data),
                    synced_at=stamp,
                )
            elif decision.action == PUSH:
                payload = _read_local_payload(local_path, rel)
                if rel.endswith(".ipynb"):
                    kind, fmt = "notebook", "json"
                elif isinstance(payload, bytes):
                    kind, fmt = "file", "base64"
                else:
                    kind, fmt = "file", "text"
                content = RemoteContent(
                    path=rel,
                    kind=kind,
                    fmt=fmt,
                    payload=payload,
                    size=local[rel].size,
                )
                store.write(rel, content)
                manifest.files[rel] = FileEntry(
                    local_hash=local[rel].content_hash,
                    remote_hash=_hash_blob(rel, _local_blob(content)),
                    size=local[rel].size,
                    synced_at=stamp,
                )
            elif decision.action == DELETE_LOCAL:
                _backup(local_dir, rel, stamp)
                local_path.unlink(missing_ok=True)
                manifest.files.pop(rel, None)
            elif decision.action == DELETE_REMOTE:
                store.delete(rel)
                manifest.files.pop(rel, None)
            report.applied.append(decision)
        except Exception as exc:  # noqa: BLE001 - 单文件失败不应中断整批
            report.errors.append((rel, str(exc)))
    if not dry_run:
        manifest.save(local_dir)
    return report


def _read_local_payload(path: Path, rel: str):
    data = path.read_bytes()
    if rel.endswith(".ipynb"):
        try:
            return json.loads(data.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise SyncError(f"本地 notebook 不是合法 JSON：{rel}（{exc}）") from exc
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data


def describe_category(category: str) -> str:
    return {
        UNCHANGED: "已同步",
        LOCAL_ONLY: "仅本地",
        REMOTE_ONLY: "仅远端",
        LOCAL_CHANGED: "本地已改",
        REMOTE_CHANGED: "远端已改",
        BOTH_CHANGED: "双方都改",
        BOTH_SAME: "内容一致",
        LOCAL_DELETED: "本地已删",
        REMOTE_DELETED: "远端已删",
        BOTH_DELETED: "双方已删",
        NEW_CONFLICT: "首次冲突",
        REMOTE_INACCESSIBLE: "远端不可读",
    }.get(category, category)


__all__ = [
    "Decision",
    "FileEntry",
    "JupyterStore",
    "Manifest",
    "SyncReport",
    "classify",
    "describe_category",
    "plan",
    "run_sync",
    "scan_local",
]
