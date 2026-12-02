"""配置 + 会话 + 平台 + Jupyter 的服务层，供 CLI 调用。"""

from __future__ import annotations

import posixpath
import time
from dataclasses import dataclass
from pathlib import Path

from .auth import ensure_login, is_authenticated, login
from .captcha import CaptchaSolver, build_solver
from .config import Config, load_config
from .errors import AuthError, EnvError, PlatformError
from .http import HttpClient
from .jupyter import JupyterClient
from .paths import find_manifest_root, guide_dir
from .platform import Guide, GuidePage, PlatformClient
from .state import StateStore
from .sync import JupyterStore, Manifest, SyncReport, run_sync


@dataclass(frozen=True)
class EnvRecord:
    container: str
    notebook: str
    jupyter_url: str | None = None
    load_params: str | None = None
    ssh_params: str | None = None

    @classmethod
    def from_json(cls, data: dict) -> EnvRecord:
        return cls(
            container=str(data.get("container") or ""),
            notebook=str(data.get("notebook") or ""),
            jupyter_url=data.get("jupyter_url"),
            load_params=data.get("load_params"),
            ssh_params=data.get("ssh_params"),
        )

    def to_json(self) -> dict:
        return {
            "container": self.container,
            "notebook": self.notebook,
            "jupyter_url": self.jupyter_url,
            "load_params": self.load_params,
            "ssh_params": self.ssh_params,
        }


class Runtime:
    """一次 CLI 调用的运行时上下文。"""

    def __init__(self, config: Config, *, transport=None) -> None:
        self.config = config
        config.ensure_state_dir()
        self.http = HttpClient(config.base_url, config.cookie_path, transport=transport)
        self.state = StateStore(config.session_state_path)
        self.platform = PlatformClient(self.http)
        self._captcha_code: str | None = None
        self._ocr_kind = "auto"

    @classmethod
    def build(
        cls,
        config_path: str | Path | None = None,
        *,
        workspace: str | Path | None = None,
        transport=None,
    ) -> Runtime:
        return cls(load_config(config_path, workspace=workspace), transport=transport)

    def close(self) -> None:
        self.http.close()

    # -- 登录 ----------------------------------------------------
    def set_captcha(self, code: str | None, kind: str = "auto") -> None:
        self._captcha_code = code
        self._ocr_kind = kind

    def solver(self) -> CaptchaSolver:
        return build_solver(self._ocr_kind, self.config.state_dir, self._captcha_code)

    def login(self, *, force: bool = False) -> bool:
        if not force and self.http.has_cookies() and is_authenticated(self.http):
            return False
        login(self.http, self.config, self.solver())
        return True

    def ensure_login(self) -> None:
        ensure_login(self.http, self.config, self.solver)

    def ensure_session_probe(self) -> bool:
        """只检查会话，不触发登录。"""
        return is_authenticated(self.http)

    def logout(self) -> None:
        self.http.clear_cookies()
        self.state.data["envs"] = {}
        self.state.save()

    # -- 发现 ----------------------------------------------------
    def resolve_assign(self, assign_id: int | None, *, local_dir: Path | None = None) -> int:
        if assign_id is not None:
            return int(assign_id)
        if local_dir is not None:
            manifest = Manifest.load(local_dir)
            if manifest.assign_id is not None:
                return manifest.assign_id
        remembered = self.state.last_assign
        if remembered is not None:
            return remembered
        raise PlatformError(
            "不知道要操作哪个作业。请加 --assign <assignID>，"
            "或先运行 whucs guides --assign <assignID>"
        )

    def guides(self, assign_id: int, *, refresh: bool = False) -> list[Guide]:
        if not refresh:
            cached = self.state.cached_guides(assign_id)
            if cached:
                return [
                    Guide(
                        assign_id=assign_id,
                        guide_id=int(item["guide_id"]),
                        title=str(item.get("title") or item["guide_id"]),
                    )
                    for item in cached
                    if str(item.get("guide_id", "")).isdigit()
                ]
        assignments = self.platform.guides(assign_id)
        guides = assignments[0][1]
        self.state.remember_guides(
            assign_id,
            [{"guide_id": g.guide_id, "title": g.title} for g in guides],
        )
        return guides

    def find_guide(self, assign_id: int, guide_id: int, *, refresh: bool = False) -> Guide:
        for guide in self.guides(assign_id, refresh=refresh):
            if guide.guide_id == guide_id:
                return guide
        # 缓存里没有（例如新加的实验）
        page = self.platform.guide(assign_id, guide_id)
        return Guide(
            assign_id=assign_id, guide_id=guide_id, title=page.title or f"guide-{guide_id}"
        )

    def guide_page(self, assign_id: int, guide_id: int) -> GuidePage:
        return self.platform.guide(assign_id, guide_id)

    # -- 环境 ----------------------------------------------------
    def load_environment(
        self, assign_id: int, guide_id: int, *, refresh: bool = False
    ) -> EnvRecord:
        if not refresh:
            cached = self.state.get_env(assign_id, guide_id)
            if cached and cached.get("container") and cached.get("notebook"):
                return EnvRecord.from_json(cached)

        page = self.guide_page(assign_id, guide_id)
        if not page.env_param:
            raise PlatformError(
                f"实验 {guide_id} 的入口页没有 envParam，可能实验尚未开放或页面结构变化"
            )
        env = self.platform.load_environment(page.env_param, referer_guide=(assign_id, guide_id))
        if not env.ready:
            raise EnvError(f"实验 {guide_id} 的容器没有就绪：{env}")
        record = EnvRecord(
            container=env.container or "",
            notebook=env.notebook or "",
            jupyter_url=env.jupyter_url,
            load_params=env.load_params,
            ssh_params=env.ssh_params,
        )
        wait_ready(self.http, record.container, tries=15, interval=2.0)
        self.state.remember_env(assign_id, guide_id, record.to_json())
        return record

    # -- 工作区 --------------------------------------------------
    def workspace_for(
        self,
        guide: Guide,
        *,
        local_dir: Path | None = None,
        refresh_env: bool = False,
    ) -> GuideWorkspace:
        self.ensure_login()
        env = self.load_environment(guide.assign_id, guide.guide_id, refresh=refresh_env)
        if local_dir is None:
            local_dir = pick_local_dir(self.config.workspace, guide)
        local_dir.mkdir(parents=True, exist_ok=True)
        manifest = Manifest.load(local_dir)
        changed = False
        if manifest.guide_id is None:
            manifest.assign_id = guide.assign_id
            manifest.guide_id = guide.guide_id
            manifest.title = guide.title
            changed = True
        if manifest.title != guide.title:
            manifest.title = guide.title
            changed = True
        remote_root = posixpath.dirname(env.notebook)
        if manifest.remote_root != remote_root:
            manifest.remote_root = remote_root
            changed = True
        if manifest.notebook != env.notebook:
            manifest.notebook = env.notebook
            changed = True
        if changed:
            manifest.save(local_dir)
        client = JupyterClient(self.http, env.container, env.notebook)
        store = JupyterStore(client, remote_root)
        return GuideWorkspace(
            runtime=self,
            guide=guide,
            env=env,
            local_dir=local_dir,
            manifest=manifest,
            client=client,
            store=store,
        )


@dataclass
class GuideWorkspace:
    runtime: Runtime
    guide: Guide
    env: EnvRecord
    local_dir: Path
    manifest: Manifest
    client: JupyterClient
    store: JupyterStore

    def sync(
        self,
        direction: str,
        *,
        force: bool = False,
        dry_run: bool = False,
        include: tuple[str, ...] = (),
    ) -> SyncReport:
        return run_sync(
            direction,
            self.local_dir,
            self.store,
            self.manifest,
            excludes=self.runtime.config.sync_exclude,
            include=include,
            force=force,
            dry_run=dry_run,
        )


def wait_ready(http: HttpClient, container: str, *, tries: int = 15, interval: float = 2.0) -> None:
    """容器刚启动时 Jupyter 可能短暂返回 502/503/404，轮询到 /api/status 可用。"""
    last = None
    for attempt in range(1, tries + 1):
        response = http.get(f"/{container}/api/status", timeout=30)
        last = response.status_code
        if response.status_code == 200:
            return
        if response.status_code in (404, 502, 503, 504) and attempt < tries:
            time.sleep(interval)
            continue
        break
    raise EnvError(
        f"实验容器 {container} 尚未就绪（最近状态码 {last}）。"
        "请稍后重试，或运行 whucs env <guide> --refresh 重新启动"
    )


def pick_local_dir(workspace: Path, guide: Guide) -> Path:
    """优先复用已存在的 ``<guideID>-*`` 目录，避免标题变化导致目录漂移。"""
    base = Path(workspace) / "labs" / str(guide.assign_id)
    if base.is_dir():
        for candidate in sorted(base.glob(f"{guide.guide_id}-*")):
            if candidate.is_dir():
                return candidate
    return guide_dir(Path(workspace), guide.assign_id, guide.guide_id, guide.title)


def locate_workspace_guide(runtime: Runtime, start: Path | None = None) -> Path | None:
    root = find_manifest_root(start or Path.cwd())
    if root is None:
        return None
    manifest = Manifest.load(root)
    if manifest.guide_id is None:
        return None
    return root


def describe_login_state(runtime: Runtime) -> str:
    if not runtime.http.has_cookies():
        return "无 Cookie"
    try:
        return "会话有效" if is_authenticated(runtime.http) else "会话已失效"
    except AuthError:
        return "会话检查失败"
