"""本地目录布局与路径安全检查。"""

from __future__ import annotations

import posixpath
from pathlib import Path

from .crypto import slugify
from .errors import SyncError

MANIFEST_DIR = ".whucs"
MANIFEST_FILE = "manifest.json"
BACKUP_DIR = "backup"


def guide_dir(workspace: Path, assign_id: int, guide_id: int, title: str) -> Path:
    """``<workspace>/labs/<assign>/<guide>-<slug>``。"""
    return Path(workspace) / "labs" / str(assign_id) / f"{guide_id}-{slugify(title)}"


def manifest_path(local_dir: Path) -> Path:
    return Path(local_dir) / MANIFEST_DIR / MANIFEST_FILE


def backup_dir(local_dir: Path) -> Path:
    return Path(local_dir) / MANIFEST_DIR / BACKUP_DIR


def find_manifest_root(start: Path | None = None) -> Path | None:
    """从 ``start`` 向上查找含 ``.whucs/manifest.json`` 的目录。"""
    current = Path(start or Path.cwd()).resolve()
    for candidate in (current, *current.parents):
        if manifest_path(candidate).is_file():
            return candidate
    return None


def is_within(base: Path, target: Path) -> bool:
    try:
        Path(target).resolve().relative_to(Path(base).resolve())
    except ValueError:
        return False
    return True


def safe_join(base: Path, rel: str) -> Path:
    """把远端相对路径拼到本地根下，拒绝 ``..`` / 绝对路径 / 空段。"""
    if not rel or rel.startswith(("/", "\\")):
        raise SyncError(f"非法远端路径：{rel!r}")
    normalized = posixpath.normpath(rel)
    if normalized in ("", ".") or normalized.startswith(("..", "/")):
        raise SyncError(f"非法远端路径：{rel!r}")
    parts = normalized.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise SyncError(f"非法远端路径：{rel!r}")
    target = Path(base).joinpath(*parts)
    if not is_within(base, target):
        raise SyncError(f"远端路径越界：{rel!r}")
    return target
