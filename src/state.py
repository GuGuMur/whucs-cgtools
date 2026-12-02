"""会话级状态（上次作业、guide 缓存、容器缓存）的持久化。"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

from .errors import WhucsError

_DEFAULT: dict[str, Any] = {
    "version": 1,
    "last_assign": None,
    "guides": {},
    "envs": {},
}


def _atomic_write_json(path: Path, data: dict[str, Any], mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    try:
        tmp.chmod(mode)
    except OSError:
        pass
    os.replace(tmp, path)


class StateStore:
    """``~/.local/state/whucs-cgtools/state.json`` 的薄封装。

    这里只放"可以随时重建"的缓存，丢了最多多几次网络请求。
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        self.data: dict[str, Any] = {}
        self.load()

    def load(self) -> None:
        try:
            raw = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            self.data = json.loads(json.dumps(_DEFAULT))
            return
        except OSError as exc:
            raise WhucsError(f"无法读取状态文件 {self.path}：{exc}") from exc
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            # 状态文件损坏不应该阻塞使用，重新开始即可。
            self.data = json.loads(json.dumps(_DEFAULT))
            return
        if not isinstance(data, dict):
            self.data = json.loads(json.dumps(_DEFAULT))
            return
        for key, default in _DEFAULT.items():
            data.setdefault(key, default)
        self.data = data

    def save(self) -> None:
        _atomic_write_json(self.path, self.data)

    # -- 上次作业 -------------------------------------------------
    @property
    def last_assign(self) -> int | None:
        value = self.data.get("last_assign")
        return value if isinstance(value, int) else None

    def set_last_assign(self, assign_id: int) -> None:
        self.data["last_assign"] = int(assign_id)
        self.save()

    # -- guide 缓存 -----------------------------------------------
    def remember_guides(self, assign_id: int, guides: list[dict[str, Any]]) -> None:
        self.data.setdefault("guides", {})[str(assign_id)] = guides
        self.data["last_assign"] = int(assign_id)
        self.save()

    def cached_guides(self, assign_id: int) -> list[dict[str, Any]] | None:
        guides = self.data.get("guides", {}).get(str(assign_id))
        return guides if isinstance(guides, list) and guides else None

    # -- 容器缓存 -------------------------------------------------
    @staticmethod
    def _env_key(assign_id: int, guide_id: int) -> str:
        return f"{assign_id}:{guide_id}"

    def remember_env(self, assign_id: int, guide_id: int, env: dict[str, Any]) -> None:
        record = dict(env)
        record["fetched_at"] = time.time()
        self.data.setdefault("envs", {})[self._env_key(assign_id, guide_id)] = record
        self.save()

    def get_env(
        self, assign_id: int, guide_id: int, *, max_age: float | None = None
    ) -> dict[str, Any] | None:
        record = self.data.get("envs", {}).get(self._env_key(assign_id, guide_id))
        if not isinstance(record, dict):
            return None
        if max_age is not None:
            fetched = record.get("fetched_at")
            if not isinstance(fetched, (int, float)) or time.time() - fetched > max_age:
                return None
        return record

    def forget_env(self, assign_id: int, guide_id: int) -> None:
        envs = self.data.get("envs", {})
        if envs.pop(self._env_key(assign_id, guide_id), None) is not None:
            self.save()
