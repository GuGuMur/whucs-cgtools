"""配置与凭据加载。

凭据格式（config.json）::

    {"username": "2025...", "password": "明文密码"}

可选字段：``base_url``、``workspace``、``state_dir``、``sync_exclude``、
``captcha_retries``。日志与异常信息中绝不输出密码。
"""

from __future__ import annotations

import json
import os
import stat
from dataclasses import dataclass, field
from pathlib import Path

from platformdirs import user_config_dir, user_state_dir

from .errors import ConfigError

DEFAULT_BASE_URL = "https://cslabcg.whu.edu.cn"

#: 同步时默认忽略的目录/文件（fnmatch 语法，匹配相对路径）
DEFAULT_SYNC_EXCLUDE = (
    ".whucs/**",
    ".git/**",
    ".ipynb_checkpoints/**",
    "__pycache__/**",
    "*.pyc",
    ".cache/**",
    ".cache",
    ".local/**",
    ".config/**",
    ".conda/**",
    ".ipython/**",
    ".jupyter/**",
    ".npm/**",
    ".java/**",
    ".mozilla/**",
    ".ssh/**",
    "node_modules/**",
    "materials/**",
)


def _search_paths() -> tuple[Path, ...]:
    return (
        Path("config.json"),
        Path(user_config_dir("whucs-cgtools")) / "config.json",
    )


def _default_state_dir() -> Path:
    explicit = os.environ.get("WHUCS_STATE_DIR")
    if explicit:
        return Path(explicit).expanduser()
    return Path(user_state_dir("whucs-cgtools"))


@dataclass(frozen=True)
class Config:
    username: str
    password: str
    base_url: str = DEFAULT_BASE_URL
    workspace: Path = field(default_factory=Path.cwd)
    state_dir: Path = field(default_factory=_default_state_dir)
    sync_exclude: tuple[str, ...] = DEFAULT_SYNC_EXCLUDE
    captcha_retries: int = 3
    config_path: Path | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "base_url", self.base_url.rstrip("/"))
        object.__setattr__(self, "workspace", Path(self.workspace).expanduser().resolve())
        object.__setattr__(self, "state_dir", Path(self.state_dir).expanduser())

    @property
    def cookie_path(self) -> Path:
        return self.state_dir / "cookies.json"

    @property
    def session_state_path(self) -> Path:
        return self.state_dir / "state.json"

    def ensure_state_dir(self) -> Path:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        try:
            self.state_dir.chmod(0o700)
        except OSError:
            pass
        return self.state_dir

    def permission_warning(self) -> str | None:
        """配置文件对同组/其他人可读时返回警告文本。"""
        if not self.config_path:
            return None
        try:
            mode = stat.S_IMODE(self.config_path.stat().st_mode)
        except OSError:
            return None
        if mode & 0o077:
            return (
                f"警告：{self.config_path} 权限为 {mode:o}，同组/其他人可读。"
                f"建议执行 chmod 600 {self.config_path}"
            )
        return None


def _read_json(path: Path) -> dict:
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise ConfigError(f"配置文件不存在：{path}") from exc
    except OSError as exc:
        raise ConfigError(f"无法读取配置文件 {path}：{exc}") from exc
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ConfigError(f"配置文件不是合法 JSON：{path}（{exc}）") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"配置文件顶层必须是对象：{path}")
    return data


def _find_config(explicit: Path | None) -> Path | None:
    if explicit is not None:
        return explicit.expanduser()
    env_path = os.environ.get("WHUCS_CONFIG")
    if env_path:
        return Path(env_path).expanduser()
    for candidate in _search_paths():
        path = candidate.expanduser()
        if path.is_file():
            return path
    return None


def load_config(
    path: str | Path | None = None,
    *,
    workspace: str | Path | None = None,
    require_credentials: bool = True,
) -> Config:
    """按 ``--config`` → ``$WHUCS_CONFIG`` → 默认路径 的顺序加载配置。

    ``require_credentials=False`` 用于 ``whucs doctor`` 之类的只读检查。
    """
    explicit = Path(path) if path is not None else None
    found = _find_config(explicit)
    if found is None or not found.is_file():
        searched = "、".join(str(p) for p in ([explicit] if explicit else _search_paths()))
        raise ConfigError(
            "找不到配置文件。请创建 config.json（参考 README），"
            f"或用 --config 指定。已查找：{searched}"
        )

    data = _read_json(found)
    username = data.get("username")
    password = data.get("password")
    if require_credentials and (not isinstance(username, str) or not username.strip()):
        raise ConfigError(f"配置文件缺少 username：{found}")
    if require_credentials and (not isinstance(password, str) or not password):
        raise ConfigError(f"配置文件缺少 password：{found}")

    base_url = data.get("base_url") or DEFAULT_BASE_URL
    if not isinstance(base_url, str) or not base_url.startswith(("http://", "https://")):
        raise ConfigError(f"base_url 必须是 http(s) URL：{found}")

    raw_workspace = workspace or data.get("workspace") or os.environ.get("WHUCS_WORKSPACE")
    workspace_path = Path(raw_workspace).expanduser() if raw_workspace else Path.cwd()

    raw_state = data.get("state_dir")
    state_dir = Path(raw_state).expanduser() if raw_state else _default_state_dir()

    raw_exclude = data.get("sync_exclude")
    if raw_exclude is None:
        exclude = DEFAULT_SYNC_EXCLUDE
    elif isinstance(raw_exclude, list) and all(isinstance(x, str) for x in raw_exclude):
        exclude = tuple(raw_exclude)
    else:
        raise ConfigError(f"sync_exclude 必须是字符串数组：{found}")

    retries = data.get("captcha_retries", 3)
    if not isinstance(retries, int) or not 1 <= retries <= 10:
        raise ConfigError(f"captcha_retries 必须是 1..10 的整数：{found}")

    return Config(
        username=str(username or ""),
        password=str(password or ""),
        base_url=base_url,
        workspace=workspace_path,
        state_dir=state_dir,
        sync_exclude=exclude,
        captcha_retries=retries,
        config_path=found,
    )
