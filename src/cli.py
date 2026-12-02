"""``whucs`` 命令行入口（Typer + Rich）。"""

from __future__ import annotations

import asyncio
import importlib.util
import json as jsonlib
import sys
import time
import webbrowser
from dataclasses import dataclass, field
from pathlib import Path

import httpx2
import typer
from rich.console import Console
from rich.markup import escape
from rich.table import Table

from . import __version__
from .config import Config, load_config
from .errors import ConfigError, WhucsError
from .kernel import ExecutionResult, KernelSession
from .labproxy import LabProxy
from .localnb import run_notebook
from .materials import extract_auto
from .platform import Guide
from .remotenb import run_remote_notebook
from .service import (
    GuideWorkspace,
    Runtime,
    locate_workspace_guide,
    pick_local_dir,
)
from .sync import Manifest, SyncReport, describe_category
from .terminal import TerminalSession, run_command, run_interactive

app = typer.Typer(
    name="whucs",
    help="武汉大学计算机学院希冀平台本地开发工具。",
    add_completion=False,
    pretty_exceptions_show_locals=False,
)
console = Console()
err_console = Console(stderr=True)

CONFLICT_CATEGORIES = {"both-changed", "new-conflict"}
_INCLUDE_OPTION = typer.Option(
    None, "--include", help="只处理匹配的文件（可多次指定，如 '*.ipynb'）"
)


@dataclass
class CliState:
    config_path: str | None = None
    workspace: str | None = None
    assign: int | None = None
    as_json: bool = False
    captcha: str | None = None
    ocr: str = "auto"
    _runtime: Runtime | None = field(default=None, repr=False)

    def runtime(self) -> Runtime:
        if self._runtime is None:
            config = load_config(self.config_path, workspace=self.workspace)
            warning = config.permission_warning()
            if warning:
                err_console.print(f"[yellow]{escape(warning)}[/yellow]")
            runtime = Runtime(config)
            runtime.set_captcha(self.captcha, self.ocr)
            self._runtime = runtime
        return self._runtime

    def close(self) -> None:
        if self._runtime is not None:
            self._runtime.close()


@app.callback(invoke_without_command=True)
def _root(
    ctx: typer.Context,
    config: str | None = typer.Option(None, "--config", "-c", help="配置文件路径"),
    workspace: str | None = typer.Option(None, "--workspace", "-w", help="本地工作区根目录"),
    assign: int | None = typer.Option(None, "--assign", "-a", help="作业 ID（默认用上次作业）"),
    json_output: bool = typer.Option(False, "--json", help="输出 JSON，便于脚本处理"),
    captcha: str | None = typer.Option(None, "--captcha", help="直接提供验证码，跳过 OCR"),
    ocr: str = typer.Option("auto", "--ocr", help="验证码方式：auto/ddddocr/manual"),
    version: bool = typer.Option(False, "--version", "-V", help="显示版本"),
) -> None:
    if version:
        console.print(f"whucs {__version__}")
        raise typer.Exit()
    if ctx.invoked_subcommand is None:
        console.print(ctx.get_help())
        raise typer.Exit()
    ctx.obj = CliState(
        config_path=config,
        workspace=workspace,
        assign=assign,
        as_json=json_output,
        captcha=captcha,
        ocr=ocr,
    )


# ---------------------------------------------------------------------------
# 帮助函数
# ---------------------------------------------------------------------------
def _state(ctx: typer.Context) -> CliState:
    state = ctx.obj
    if not isinstance(state, CliState):
        raise WhucsError("内部错误：CLI 上下文未初始化")
    return state


def _use_assign(state: CliState, value: int | None) -> None:
    """命令级 --assign 与全局 --assign 合并。"""
    if value is None:
        return
    if state.assign is not None and state.assign != value:
        raise WhucsError(f"--assign 冲突：全局 {state.assign}，命令 {value}")
    state.assign = value


def _parse_guide_id(value: str) -> int | None:
    value = value.strip()
    return int(value) if value.isdigit() else None


def _resolve_guide(rt: Runtime, state: CliState, value: str) -> Guide:
    assign_id = rt.resolve_assign(state.assign)
    guide_id = _parse_guide_id(value)
    guides = rt.guides(assign_id)
    if guide_id is not None:
        return rt.find_guide(assign_id, guide_id)
    matches = [g for g in guides if value.lower() in g.title.lower()]
    if len(matches) == 1:
        return matches[0]
    if not matches:
        raise WhucsError(f"作业 {assign_id} 中找不到标题包含 {value!r} 的实验")
    listing = "、".join(f"{g.guide_id} {g.title}" for g in matches)
    raise WhucsError(f"标题匹配到多个实验，请改用 guide ID：{listing}")


def _open_workspace(
    state: CliState,
    guide_arg: str | None,
    *,
    refresh_env: bool = False,
) -> GuideWorkspace:
    rt = state.runtime()
    local_dir: Path | None = None
    if guide_arg:
        guide = _resolve_guide(rt, state, guide_arg)
    else:
        root = locate_workspace_guide(rt)
        if root is None:
            raise WhucsError(
                "当前目录不在某个实验工作区内。请进入实验目录，"
                "或显式传入 guide ID（如 whucs status 2211）"
            )
        manifest = Manifest.load(root)
        guide = Guide(
            assign_id=int(manifest.assign_id or 0),
            guide_id=int(manifest.guide_id or 0),
            title=manifest.title or str(manifest.guide_id),
        )
        local_dir = root
    return rt.workspace_for(guide, local_dir=local_dir, refresh_env=refresh_env)


def _print_json(data: object) -> None:
    console.print_json(jsonlib.dumps(data, ensure_ascii=False))


def _table(*columns: str) -> Table:
    table = Table(show_header=True, header_style="bold")
    for column in columns:
        table.add_column(column)
    return table


def _print_workspace_header(ws: GuideWorkspace) -> None:
    console.print(
        f"[bold]实验[/bold] {ws.guide.guide_id} {escape(ws.guide.title)}  "
        f"[dim]container={ws.env.container} notebook={escape(ws.env.notebook)}[/dim]"
    )
    console.print(f"[dim]本地目录：{escape(str(ws.local_dir))}[/dim]")


# ---------------------------------------------------------------------------
# 登录 / 会话
# ---------------------------------------------------------------------------
@app.command()
def login(
    ctx: typer.Context,
    force: bool = typer.Option(False, "--force", "-f", help="忽略现有 Cookie，强制重新登录"),
) -> None:
    """登录希冀平台；验证码优先用 ddddocr，失败自动重取。"""
    state = _state(ctx)
    rt = state.runtime()
    performed = rt.login(force=force)
    if state.as_json:
        _print_json({"logged_in": True, "performed": performed})
    elif performed:
        console.print("[green]登录成功[/green]，Cookie 已保存。")
    else:
        console.print("当前会话仍然有效，无需登录。")


@app.command()
def logout(ctx: typer.Context) -> None:
    """清除本地 Cookie 与容器缓存。"""
    state = _state(ctx)
    state.runtime().logout()
    console.print("已退出登录并清除容器缓存。")


# ---------------------------------------------------------------------------
# 发现
# ---------------------------------------------------------------------------
@app.command()
def courses(ctx: typer.Context) -> None:
    """列出可选课程。"""
    state = _state(ctx)
    rt = state.runtime()
    rt.ensure_login()
    items = rt.platform.courses()
    if state.as_json:
        _print_json([{"course_id": c.course_id, "name": c.name} for c in items])
        return
    table = _table("课程 ID", "名称")
    for course in items:
        table.add_row(str(course.course_id), escape(course.name))
    console.print(table)


@app.command()
def assignments(
    ctx: typer.Context,
    course: int | None = typer.Option(None, "--course", help="课程 ID（见 whucs courses）"),
) -> None:
    """列出某门课程的实验作业。"""
    state = _state(ctx)
    if course is None:
        raise WhucsError("请用 --course 指定课程 ID（先运行 whucs courses 查看）")
    rt = state.runtime()
    rt.ensure_login()
    items = rt.platform.assignments(course)
    if state.as_json:
        _print_json([{"assign_id": a.assign_id, "title": a.title} for a in items])
        return
    if not items:
        console.print("[yellow]该课程下暂时没有进行中的实验作业。[/yellow]")
        return
    table = _table("作业 ID", "标题")
    for item in items:
        table.add_row(str(item.assign_id), escape(item.title))
    console.print(table)


@app.command()
def guides(
    ctx: typer.Context,
    refresh: bool = typer.Option(False, "--refresh", help="忽略缓存，重新抓取实验列表"),
    assign: int | None = typer.Option(None, "--assign", "-a", help="作业 ID"),
) -> None:
    """列出当前作业下的实验（guide），并记录为默认作业。"""
    state = _state(ctx)
    _use_assign(state, assign)
    rt = state.runtime()
    rt.ensure_login()
    assign_id = rt.resolve_assign(state.assign)
    items = rt.guides(assign_id, refresh=refresh)
    if state.as_json:
        _print_json(
            [
                {
                    "guide_id": g.guide_id,
                    "title": g.title,
                    "local_dir": str(pick_local_dir(rt.config.workspace, g)),
                }
                for g in items
            ]
        )
        return
    if not items:
        console.print("[yellow]该作业下暂时没有实验（guide）。[/yellow]")
        return
    table = _table("Guide ID", "实验", "本地目录")
    for guide in items:
        local = pick_local_dir(rt.config.workspace, guide)
        exists = "✓" if local.is_dir() else ""
        table.add_row(str(guide.guide_id), escape(guide.title), f"{escape(str(local))} {exists}")
    console.print(table)


@app.command()
def env(
    ctx: typer.Context,
    guide: str = typer.Argument(..., help="Guide ID 或标题片段"),
    refresh: bool = typer.Option(False, "--refresh", help="重新启动/发现实验容器"),
    assign: int | None = typer.Option(None, "--assign", "-a", help="作业 ID"),
) -> None:
    """显示（或刷新）实验容器信息。"""
    state = _state(ctx)
    _use_assign(state, assign)
    rt = state.runtime()
    rt.ensure_login()
    item = _resolve_guide(rt, state, guide)
    if refresh:
        rt.state.forget_env(item.assign_id, item.guide_id)
    record = rt.load_environment(item.assign_id, item.guide_id, refresh=refresh)
    url = rt.platform.notebook_url(rt.config.base_url, record.container, record.notebook)
    data = {
        "assign_id": item.assign_id,
        "guide_id": item.guide_id,
        "title": item.title,
        "container": record.container,
        "notebook": record.notebook,
        "jupyter_url": url,
        "load_params": record.load_params,
        "ssh_params": record.ssh_params,
    }
    if state.as_json:
        _print_json(data)
        return
    table = _table("项目", "值")
    table.add_row("实验", f"{item.guide_id} {escape(item.title)}")
    table.add_row("container", escape(record.container))
    table.add_row("notebook", escape(record.notebook))
    table.add_row("Jupyter URL", escape(url))
    if record.load_params:
        table.add_row("loadparams", escape(record.load_params))
    console.print(table)


@app.command("open")
def open_cmd(
    ctx: typer.Context,
    guide: str = typer.Argument(..., help="Guide ID 或标题片段"),
    browser: bool = typer.Option(False, "--browser", help="同时用默认浏览器打开"),
    assign: int | None = typer.Option(None, "--assign", "-a", help="作业 ID"),
    refresh: bool = typer.Option(False, "--refresh", help="重新启动/发现实验容器"),
) -> None:
    """打印实验 notebook 的 Jupyter 地址。"""
    state = _state(ctx)
    _use_assign(state, assign)
    rt = state.runtime()
    rt.ensure_login()
    item = _resolve_guide(rt, state, guide)
    record = rt.load_environment(item.assign_id, item.guide_id, refresh=refresh)
    url = rt.platform.notebook_url(rt.config.base_url, record.container, record.notebook)
    console.print(url)
    if browser:
        webbrowser.open(url)


@app.command()
def lab(
    ctx: typer.Context,
    guide: str | None = typer.Argument(None, help="Guide ID 或标题片段；省略则用当前目录"),
    port: int = typer.Option(0, "--port", "-p", help="本地端口（0 表示随机）"),
    notebook: str | None = typer.Option(None, "--notebook", help="启动后打开的远端 notebook 路径"),
    browser: bool = typer.Option(False, "--browser", help="同时用默认浏览器打开"),
    assign: int | None = typer.Option(None, "--assign", "-a", help="作业 ID"),
) -> None:
    """启动本地反向代理，在浏览器里使用远端 Jupyter（含 WebSocket）。"""
    state = _state(ctx)
    _use_assign(state, assign)
    ws = _open_workspace(state, guide)
    proxy = LabProxy(ws.client.http, ws.env.container, port=port)
    target_path = f"notebooks/{notebook.lstrip('/')}" if notebook else "tree"

    async def serve() -> None:
        await proxy.start()
        target = proxy.url(target_path)
        console.print(f"本地 Jupyter：{target}")
        console.print("[dim]按 Ctrl-C 退出代理（远端容器不受影响）[/dim]")
        if browser:
            webbrowser.open(target)
        try:
            await asyncio.Event().wait()
        finally:
            await proxy.stop()

    try:
        asyncio.run(serve())
    except KeyboardInterrupt:
        console.print("\n已停止本地代理。")
    except OSError as exc:
        raise WhucsError(f"无法监听本地端口 {port}：{exc}") from exc


# ---------------------------------------------------------------------------
# 同步
# ---------------------------------------------------------------------------
@app.command()
def status(
    ctx: typer.Context,
    guide: str | None = typer.Argument(None, help="Guide ID 或标题片段；省略则用当前目录"),
    assign: int | None = typer.Option(None, "--assign", "-a", help="作业 ID"),
    refresh_env: bool = typer.Option(False, "--refresh-env", help="重新发现实验容器"),
    include: list[str] | None = _INCLUDE_OPTION,
) -> None:
    """对比本地 / 远端 / 上次同步基准。"""
    state = _state(ctx)
    _use_assign(state, assign)
    ws = _open_workspace(state, guide, refresh_env=refresh_env)
    report = ws.sync("status", include=tuple(include or ()))
    if state.as_json:
        _print_json(_report_json(ws, report))
        return
    _print_workspace_header(ws)
    _render_decisions(report)
    conflicts = [d for d in report.decisions if d.category in CONFLICT_CATEGORIES]
    if conflicts:
        raise typer.Exit(1)


@app.command()
def pull(
    ctx: typer.Context,
    guide: str | None = typer.Argument(None, help="Guide ID 或标题片段；省略则用当前目录"),
    force: bool = typer.Option(False, "--force", "-f", help="冲突时用远端覆盖本地"),
    dry_run: bool = typer.Option(False, "--dry-run", help="只显示将要执行的操作"),
    refresh_env: bool = typer.Option(False, "--refresh-env", help="重新发现实验容器"),
    assign: int | None = typer.Option(None, "--assign", "-a", help="作业 ID"),
    include: list[str] | None = _INCLUDE_OPTION,
) -> None:
    """把远端新增/变更的文件拉到本地。"""
    state = _state(ctx)
    _use_assign(state, assign)
    ws = _open_workspace(state, guide, refresh_env=refresh_env)
    report = ws.sync("pull", force=force, dry_run=dry_run, include=tuple(include or ()))
    if state.as_json:
        _print_json(_report_json(ws, report))
    else:
        _print_workspace_header(ws)
        _render_decisions(report, only_actions=True, dry_run=dry_run)
    _finish_sync(report, dry_run)


@app.command()
def push(
    ctx: typer.Context,
    guide: str | None = typer.Argument(None, help="Guide ID 或标题片段；省略则用当前目录"),
    force: bool = typer.Option(False, "--force", "-f", help="冲突时用本地覆盖远端"),
    dry_run: bool = typer.Option(False, "--dry-run", help="只显示将要执行的操作"),
    refresh_env: bool = typer.Option(False, "--refresh-env", help="重新发现实验容器"),
    assign: int | None = typer.Option(None, "--assign", "-a", help="作业 ID"),
    include: list[str] | None = _INCLUDE_OPTION,
) -> None:
    """把本地新增/变更的文件推送到远端。"""
    state = _state(ctx)
    _use_assign(state, assign)
    ws = _open_workspace(state, guide, refresh_env=refresh_env)
    report = ws.sync("push", force=force, dry_run=dry_run, include=tuple(include or ()))
    if state.as_json:
        _print_json(_report_json(ws, report))
    else:
        _print_workspace_header(ws)
        _render_decisions(report, only_actions=True, dry_run=dry_run)
    _finish_sync(report, dry_run)


def _finish_sync(report: SyncReport, dry_run: bool) -> None:
    if report.conflicts:
        err_console.print(
            f"[red]{len(report.conflicts)} 个文件冲突[/red]：本地与远端都改过。"
            "请先合并，或加 --force 选择一侧覆盖。"
        )
        for decision in report.conflicts:
            err_console.print(f"  - {escape(decision.path)}")
    for path, message in report.errors:
        err_console.print(f"[red]失败[/red] {escape(path)}：{escape(message)}")
    if dry_run:
        console.print("[yellow]dry-run：未写入任何文件[/yellow]")
    if report.conflicts or report.errors:
        raise typer.Exit(1)


def _report_json(ws: GuideWorkspace, report: SyncReport) -> dict:
    return {
        "assign_id": ws.guide.assign_id,
        "guide_id": ws.guide.guide_id,
        "title": ws.guide.title,
        "local_dir": str(ws.local_dir),
        "remote_root": ws.manifest.remote_root,
        "direction": report.direction,
        "files": [
            {
                "path": d.path,
                "category": d.category,
                "action": d.action,
                "reason": d.reason,
            }
            for d in report.decisions
        ],
        "conflicts": [d.path for d in report.conflicts],
        "errors": [{"path": p, "message": m} for p, m in report.errors],
    }


def _render_decisions(
    report: SyncReport, *, only_actions: bool = False, dry_run: bool = False
) -> None:
    rows = report.decisions
    if only_actions:
        rows = [d for d in rows if d.action != "none" or d.category in CONFLICT_CATEGORIES]
    if not rows:
        console.print("[green]没有需要同步的变更。[/green]")
        return
    table = _table("路径", "状态", "操作", "说明")
    for decision in rows:
        style = "red" if decision.category in CONFLICT_CATEGORIES else ""
        action = {
            "pull": "↓ pull",
            "push": "↑ push",
            "delete-local": "删除本地",
            "delete-remote": "删除远端",
            "conflict": "冲突",
            "none": "-",
        }.get(decision.action, decision.action)
        table.add_row(
            escape(decision.path),
            f"[{style}]{describe_category(decision.category)}[/{style}]"
            if style
            else describe_category(decision.category),
            action,
            escape(decision.reason),
        )
    console.print(table)
    if report.inaccessible:
        console.print(f"[yellow]{len(report.inaccessible)} 个远端文件不可读，已跳过。[/yellow]")


# ---------------------------------------------------------------------------
# 本地 notebook
# ---------------------------------------------------------------------------
nb_app = typer.Typer(help="本地执行 notebook（不经过实验容器）。", no_args_is_help=True)
app.add_typer(nb_app, name="nb")


@nb_app.command("run")
def nb_run(
    ctx: typer.Context,
    notebook: str = typer.Argument(..., help="本地 .ipynb 路径"),
    inplace: bool = typer.Option(False, "--inplace", help="把执行结果写回原文件"),
    output: str | None = typer.Option(None, "--output", "-o", help="输出到新文件"),
    timeout: float = typer.Option(600.0, "--timeout", help="单个 cell 超时秒数"),
    kernel: str = typer.Option("python3", "--kernel", help="本地 kernel 名"),
    cwd: str | None = typer.Option(None, "--cwd", help="执行目录（默认为 notebook 所在目录）"),
    allow_errors: bool = typer.Option(False, "--allow-errors", help="遇到错误继续执行"),
) -> None:
    """用本地 Python kernel 执行 notebook 并保存输出。"""
    state = _state(ctx)
    if not inplace and not output:
        raise WhucsError("请用 --inplace 或 --output 指定写回位置")
    result = run_notebook(
        notebook,
        output=output,
        inplace=inplace,
        timeout=timeout,
        kernel_name=kernel,
        allow_errors=allow_errors,
        cwd=cwd,
    )
    if state.as_json:
        _print_json(
            {
                "notebook": str(result.notebook),
                "target": str(result.target),
                "cells": result.cells,
                "code_cells": result.code_cells,
                "errors": result.errors,
                "duration": round(result.duration, 2),
            }
        )
    else:
        console.print(
            f"[green]执行完成[/green] {escape(str(result.target))} "
            f"（{result.code_cells} 个代码单元，{result.duration:.1f}s）"
        )
    if result.errors:
        raise typer.Exit(1)


@nb_app.command("remote")
def nb_remote(
    ctx: typer.Context,
    guide: str = typer.Argument(..., help="Guide ID 或标题片段"),
    notebook: str = typer.Argument(..., help="本地 .ipynb 路径（会先上传到容器）"),
    timeout: float = typer.Option(600.0, "--timeout", help="远端单个 cell 超时秒数"),
    no_push: bool = typer.Option(
        False, "--no-push", help="不覆盖远端 notebook，只执行远端现有版本"
    ),
    no_fetch: bool = typer.Option(False, "--no-fetch", help="不把执行后的 notebook 取回本地"),
    refresh_env: bool = typer.Option(False, "--refresh-env", help="重新发现实验容器"),
    assign: int | None = typer.Option(None, "--assign", "-a", help="作业 ID"),
) -> None:
    """把 notebook 上传到容器，在服务器执行并取回结果（不在本地跑代码）。"""
    state = _state(ctx)
    _use_assign(state, assign)
    ws = _open_workspace(state, guide, refresh_env=refresh_env)
    result = run_remote_notebook(
        ws,
        notebook,
        timeout=timeout,
        push=not no_push,
        fetch=not no_fetch,
    )
    if state.as_json:
        _print_json(
            {
                "guide_id": ws.guide.guide_id,
                "remote_path": result.remote_path,
                "local_path": str(result.local_path),
                "code_cells": result.code_cells,
                "errors": result.errors,
                "duration": round(result.duration, 2),
                "fetched": result.fetched,
            }
        )
    else:
        console.print(
            f"[green]服务器执行完成[/green] {escape(result.remote_path)} "
            f"（{result.code_cells} 个代码单元，{result.duration:.1f}s）"
        )
        if result.fetched:
            console.print(f"[dim]结果已取回：{escape(str(result.local_path))}[/dim]")
    if result.errors:
        raise typer.Exit(1)


# ---------------------------------------------------------------------------
# 远程执行
# ---------------------------------------------------------------------------
def _read_notebook_codes(path: Path) -> list[str]:
    try:
        notebook = jsonlib.loads(path.read_text(encoding="utf-8"))
    except (OSError, jsonlib.JSONDecodeError) as exc:
        raise WhucsError(f"无法读取 notebook {path}：{exc}") from exc
    cells = notebook.get("cells") if isinstance(notebook, dict) else None
    if not isinstance(cells, list):
        raise WhucsError(f"{path} 不是合法的 notebook")
    codes: list[str] = []
    for cell in cells:
        if not isinstance(cell, dict) or cell.get("cell_type") != "code":
            continue
        source = cell.get("source") or ""
        codes.append("".join(source) if isinstance(source, list) else str(source))
    return codes


def _resolve_code(
    code: str | None, file: str | None, notebook: str | None
) -> tuple[list[str], str]:
    """返回（代码片段列表，来源描述）。"""
    provided = [item for item in (code, file, notebook) if item]
    if len(provided) > 1:
        raise WhucsError("--code / --file / --notebook 只能提供一个")
    if code:
        return [code], "inline"
    if file:
        path = Path(file).expanduser()
        if path.suffix == ".ipynb":
            return _read_notebook_codes(path), str(path)
        try:
            return [path.read_text(encoding="utf-8")], str(path)
        except OSError as exc:
            raise WhucsError(f"无法读取 {path}：{exc}") from exc
    if notebook:
        path = Path(notebook).expanduser()
        return _read_notebook_codes(path), str(path)
    if not sys.stdin.isatty():
        text = sys.stdin.read()
        if text.strip():
            return [text], "stdin"
    raise WhucsError("请用 --code、--file、--notebook 提供代码，或从 stdin 管道输入")


def _chdir_code(remote_root: str) -> str:
    root = remote_root.strip("/")
    expression = (
        f"os.path.join(os.path.expanduser('~'), {jsonlib.dumps(root)})"
        if root
        else "os.path.expanduser('~')"
    )
    return f"import os\ntry:\n    os.chdir({expression})\nexcept OSError:\n    pass"


@app.command()
def run(
    ctx: typer.Context,
    guide: str | None = typer.Argument(None, help="Guide ID 或标题片段；省略则用当前目录"),
    code: str | None = typer.Option(None, "--code", "-c", help="要执行的 Python 代码"),
    file: str | None = typer.Option(None, "--file", "-f", help="本地 .py / .ipynb 文件"),
    notebook: str | None = typer.Option(
        None, "--notebook", "-n", help="本地 .ipynb（逐 code cell 执行）"
    ),
    timeout: float = typer.Option(120.0, "--timeout", help="单段代码超时秒数"),
    reuse: bool = typer.Option(False, "--reuse", help="复用容器里已有的 kernel"),
    kernel_name: str | None = typer.Option(
        None, "--kernel-name", help="内核名（默认读 notebook kernelspec）"
    ),
    keep: bool = typer.Option(False, "--keep", help="执行后保留 kernel"),
    no_chdir: bool = typer.Option(False, "--no-chdir", help="不切换到 notebook 所在目录"),
    assign: int | None = typer.Option(None, "--assign", "-a", help="作业 ID"),
) -> None:
    """在实验容器的远程 kernel 中执行代码。"""
    state = _state(ctx)
    _use_assign(state, assign)
    ws = _open_workspace(state, guide)
    snippets, source = _resolve_code(code, file, notebook)

    streamed: list[str] = []

    def on_stream(name: str, text: str) -> None:
        if state.as_json:
            return
        target = sys.stderr if name == "stderr" else sys.stdout
        target.write(text)
        target.flush()
        streamed.append(text)

    def on_result(text: str) -> None:
        if state.as_json:
            return
        sys.stdout.write(text if text.endswith("\n") else text + "\n")
        sys.stdout.flush()

    result: ExecutionResult | None = None
    with KernelSession(
        ws.client,
        name=kernel_name,
        reuse=reuse,
        delete_on_exit=not keep,
    ) as session:
        if not no_chdir:
            session.execute(_chdir_code(ws.manifest.remote_root), timeout=20, silent=True)
        for index, snippet in enumerate(snippets, start=1):
            try:
                result = session.execute(
                    snippet,
                    timeout=timeout,
                    on_stream=on_stream,
                    on_result=on_result,
                )
            except Exception:
                if keep:
                    console.print(f"[yellow]kernel 保留：{session.kernel_id}[/yellow]")
                raise
            if result.status != "ok":
                break

    assert result is not None
    for error in result.errors:
        traceback = error.get("traceback") or []
        for line in traceback:
            err_console.print(line, markup=False, highlight=False, soft_wrap=True)
        if not traceback:
            err_console.print(
                f"{error.get('ename', 'Error')}: {error.get('evalue', '')}",
                markup=False,
            )
    if keep:
        console.print(f"[dim]kernel 保留：{session.kernel_id}[/dim]")
    if state.as_json:
        _print_json(
            {
                "guide_id": ws.guide.guide_id,
                "source": source,
                "status": result.status,
                "stdout": result.stdout,
                "stderr": result.stderr,
                "results": result.results,
                "errors": result.errors,
                "ok": result.ok,
            }
        )
    if not result.ok:
        raise typer.Exit(1)


kernel_app = typer.Typer(help="管理实验容器里的 Jupyter kernel。", no_args_is_help=True)
app.add_typer(kernel_app, name="kernel")


@kernel_app.command("list")
def kernel_list(
    ctx: typer.Context,
    guide: str | None = typer.Argument(None, help="Guide ID 或标题片段；省略则用当前目录"),
    assign: int | None = typer.Option(None, "--assign", "-a", help="作业 ID"),
) -> None:
    """列出容器里的 kernel。"""
    state = _state(ctx)
    _use_assign(state, assign)
    ws = _open_workspace(state, guide)
    kernels = ws.client.list_kernels()
    if state.as_json:
        _print_json(kernels)
        return
    if not kernels:
        console.print("[yellow]容器里没有运行中的 kernel。[/yellow]")
        return
    table = _table("Kernel ID", "名称", "状态", "连接数")
    for item in kernels:
        table.add_row(
            escape(str(item.get("id"))),
            escape(str(item.get("name"))),
            escape(str(item.get("execution_state"))),
            str(item.get("connections", "")),
        )
    console.print(table)


@kernel_app.command("stop")
def kernel_stop(
    ctx: typer.Context,
    guide: str | None = typer.Argument(None, help="Guide ID 或标题片段；省略则用当前目录"),
    kernel_id: str | None = typer.Option(None, "--id", help="只停止指定 kernel"),
    all_kernels: bool = typer.Option(False, "--all", help="停止全部 kernel"),
    assign: int | None = typer.Option(None, "--assign", "-a", help="作业 ID"),
) -> None:
    """停止 kernel。"""
    state = _state(ctx)
    _use_assign(state, assign)
    ws = _open_workspace(state, guide)
    kernels = ws.client.list_kernels()
    if kernel_id:
        targets = [item for item in kernels if str(item.get("id")) == kernel_id]
        if not targets:
            raise WhucsError(f"找不到 kernel {kernel_id}")
    elif all_kernels:
        targets = kernels
    else:
        raise WhucsError("请用 --id 指定 kernel，或 --all 停止全部")
    for item in targets:
        ws.client.delete_kernel(str(item["id"]))
    console.print(f"已停止 {len(targets)} 个 kernel。")


@app.command()
def shell(
    ctx: typer.Context,
    guide: str | None = typer.Argument(None, help="Guide ID 或标题片段；省略则用当前目录"),
    cmd: str | None = typer.Option(None, "--cmd", help="执行单条命令后退出（非交互）"),
    timeout: float = typer.Option(60.0, "--timeout", help="--cmd 的超时秒数"),
    assign: int | None = typer.Option(None, "--assign", "-a", help="作业 ID"),
) -> None:
    """打开实验容器的远程 shell（Jupyter terminal）。"""
    state = _state(ctx)
    _use_assign(state, assign)
    ws = _open_workspace(state, guide)
    with TerminalSession(ws.client) as terminal:
        if cmd:
            result = run_command(terminal, cmd, timeout=timeout)
            if state.as_json:
                _print_json({"exit_code": result.exit_code, "output": result.output})
            else:
                console.print(result.output, markup=False, highlight=False, soft_wrap=True)
            if result.exit_code != 0:
                raise typer.Exit(min(result.exit_code, 255))
        else:
            run_interactive(terminal)


# ---------------------------------------------------------------------------
# 课程数据
# ---------------------------------------------------------------------------
@app.command()
def materials(
    ctx: typer.Context,
    guide: str = typer.Argument(..., help="Guide ID 或标题片段"),
    extract: bool = typer.Option(False, "--extract", help="下载后自动解压"),
    force: bool = typer.Option(False, "--force", "-f", help="覆盖已存在的文件"),
    assign: int | None = typer.Option(None, "--assign", "-a", help="作业 ID"),
) -> None:
    """下载实验数据包到 <实验目录>/materials/。"""
    state = _state(ctx)
    _use_assign(state, assign)
    rt = state.runtime()
    rt.ensure_login()
    item = _resolve_guide(rt, state, guide)
    page = rt.guide_page(item.assign_id, item.guide_id)
    if not page.materials:
        raise WhucsError(f"实验 {item.guide_id} 没有可下载的数据包")
    local_dir = pick_local_dir(rt.config.workspace, item)
    local_dir.mkdir(parents=True, exist_ok=True)
    dest = local_dir / "materials"
    downloaded = []
    for material in page.materials:
        target = dest / material.name
        if target.exists() and not force:
            console.print(f"[dim]已存在，跳过：{escape(material.name)}[/dim]")
            downloaded.append(str(target))
            continue
        data = rt.platform.download_material(material)
        dest.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        downloaded.append(str(target))
        console.print(f"下载 {escape(material.name)}（{len(data)} 字节）")
        if extract:
            written = extract_auto(data, dest)
            console.print(f"  解压 {len(written)} 个文件到 {escape(str(dest))}")
    if state.as_json:
        _print_json({"local_dir": str(local_dir), "files": downloaded})


@app.command("load-data")
def load_data(
    ctx: typer.Context,
    guide: str = typer.Argument(..., help="Guide ID 或标题片段"),
    assign: int | None = typer.Option(None, "--assign", "-a", help="作业 ID"),
    refresh_env: bool = typer.Option(False, "--refresh-env", help="重新发现实验容器"),
    wait: float = typer.Option(30.0, "--wait", help="等待数据出现在容器的最长秒数"),
) -> None:
    """调用平台的“一键载入实验容器”。"""
    state = _state(ctx)
    _use_assign(state, assign)
    ws = _open_workspace(state, guide, refresh_env=refresh_env)
    if not ws.env.load_params:
        raise WhucsError("当前实验环境没有 loadparams，无法一键载入")
    page = ws.runtime.guide_page(ws.guide.assign_id, ws.guide.guide_id)
    text = ws.runtime.platform.load_data(ws.env.load_params)
    ready = False
    if wait > 0 and page.materials:
        expected = {material.name for material in page.materials}
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline:
            present = {entry.get("name") for entry in ws.client.list_dir("")}
            if expected & present:
                ready = True
                break
            time.sleep(2)
    if state.as_json:
        _print_json({"ok": True, "ready": ready, "length": len(text)})
        return
    console.print("[green]已请求平台把课程数据载入容器。[/green]")
    if page.materials:
        if ready:
            console.print("[green]数据文件已出现在容器根目录。[/green]")
        else:
            console.print(
                f"[yellow]等待 {wait:g}s 后仍未看到数据文件，可能仍在后台复制；"
                "稍后可用 whucs shell <guide> --cmd 'ls' 检查。[/yellow]"
            )


# ---------------------------------------------------------------------------
# 诊断
# ---------------------------------------------------------------------------
@app.command()
def doctor(
    ctx: typer.Context,
    offline: bool = typer.Option(False, "--offline", help="不联网检查会话"),
) -> None:
    """检查配置、依赖与会话状态。"""
    state = _state(ctx)
    rows: list[tuple[str, str]] = []
    config: Config | None = None
    try:
        config = load_config(
            state.config_path, workspace=state.workspace, require_credentials=False
        )
        rows.append(("配置文件", str(config.config_path)))
        rows.append(("base_url", config.base_url))
        rows.append(("工作区", str(config.workspace)))
        rows.append(("状态目录", str(config.state_dir)))
        rows.append(("凭据", "已配置" if config.username and config.password else "缺失"))
        warning = config.permission_warning()
        if warning:
            rows.append(("权限", warning))
    except ConfigError as exc:
        rows.append(("配置文件", f"错误：{exc}"))

    rows.append(("whucs", __version__))
    rows.append(("httpx2", getattr(httpx2, "__version__", "?")))
    rows.append(
        (
            "websocket",
            "可用" if importlib.util.find_spec("wsproto") else "缺少 wsproto（uv sync 会安装）",
        )
    )
    rows.append(
        (
            "lab 代理",
            "可用" if importlib.util.find_spec("aiohttp") else "缺少 aiohttp（uv sync 会安装）",
        )
    )
    rows.append(
        (
            "本地 notebook",
            "可用" if importlib.util.find_spec("nbclient") else "未安装（uv sync --extra labs）",
        )
    )
    rows.append(
        (
            "ddddocr",
            "可用"
            if importlib.util.find_spec("ddddocr")
            else "未安装（可用 --captcha 或 --ocr manual）",
        )
    )
    if config is not None and not offline and config.username and config.password:
        try:
            runtime = Runtime(config)
            rows.append(("会话", "有效" if runtime.ensure_session_probe() else "未登录"))
            runtime.close()
        except WhucsError as exc:
            rows.append(("会话", f"检查失败：{exc}"))

    if state.as_json:
        _print_json(dict(rows))
        return
    table = _table("项目", "值")
    for key, value in rows:
        table.add_row(key, escape(value))
    console.print(table)


_GLOBAL_VALUE_OPTIONS = {
    "--config",
    "--workspace",
    "-w",
    "--assign",
    "-a",
    "--captcha",
    "--ocr",
}
_GLOBAL_FLAGS = {"--json", "--version", "-V"}


def _normalize_argv(argv: list[str]) -> list[str]:
    """允许全局选项出现在子命令之后（Click 默认只认子命令之前）。

    ``whucs env 2211 --json`` 会被重排成 ``whucs --json env 2211``。
    """
    global_options: list[str] = []
    rest: list[str] = []
    index = 0
    while index < len(argv):
        token = argv[index]
        if token in _GLOBAL_VALUE_OPTIONS:
            global_options.append(token)
            if index + 1 < len(argv):
                global_options.append(argv[index + 1])
                index += 2
                continue
            index += 1
            continue
        if token in _GLOBAL_FLAGS:
            global_options.append(token)
            index += 1
            continue
        if any(
            token.startswith(option + "=")
            for option in _GLOBAL_VALUE_OPTIONS
            if option.startswith("--")
        ):
            global_options.append(token)
            index += 1
            continue
        rest.append(token)
        index += 1
    return global_options + rest


def main() -> None:
    try:
        sys.argv = [sys.argv[0]] + _normalize_argv(sys.argv[1:])
        app()
    except WhucsError as exc:
        err_console.print(f"[bold red]错误[/bold red] {escape(str(exc))}")
        sys.exit(2)
    except KeyboardInterrupt:
        err_console.print("\n[yellow]已取消[/yellow]")
        sys.exit(130)


if __name__ == "__main__":
    main()
