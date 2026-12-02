"""在实验容器里执行 notebook（服务器侧 nbconvert），不在本地运行。"""

from __future__ import annotations

import json
import posixpath
import shlex
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .crypto import hash_notebook
from .errors import WhucsError
from .sync import FileEntry
from .terminal import TerminalSession, run_command


@dataclass(frozen=True)
class RemoteNotebookResult:
    local_path: Path
    remote_path: str
    code_cells: int
    errors: int
    duration: float
    fetched: bool
    log: str

    @property
    def ok(self) -> bool:
        return self.errors == 0


def remote_command(remote_path: str, timeout: float) -> str:
    """在远端 notebook 所在目录执行 nbconvert，输出写回远端 .ipynb。"""
    directory = posixpath.dirname(remote_path)
    name = posixpath.basename(remote_path)
    command = (
        "jupyter nbconvert --to notebook --execute --inplace "
        f"--ExecutePreprocessor.timeout={int(timeout)} {shlex.quote(name)}"
    )
    if directory:
        return f"cd {shlex.quote(directory)} && {command}"
    return command


def summarize_notebook(notebook: dict[str, Any]) -> tuple[int, int]:
    code_cells = [cell for cell in notebook.get("cells", []) if cell.get("cell_type") == "code"]
    errors = sum(
        1
        for cell in code_cells
        for output in cell.get("outputs", [])
        if output.get("output_type") == "error"
    )
    return len(code_cells), errors


def write_notebook(path: Path, notebook: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(notebook, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")


def run_remote_notebook(
    workspace,
    local_path: str | Path,
    *,
    timeout: float = 600.0,
    push: bool = True,
    fetch: bool = True,
) -> RemoteNotebookResult:
    """把本地 notebook 推到容器，用远端 nbconvert 执行，再把结果取回。

    数据始终留在服务器；本地只上传代码与下载执行后的 notebook。
    """
    source = Path(local_path).expanduser().resolve()
    if not source.is_file():
        raise WhucsError(f"notebook 不存在：{source}")
    try:
        notebook = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise WhucsError(f"无法读取 notebook {source}：{exc}") from exc

    remote_path = workspace.manifest.notebook
    if not remote_path:
        raise WhucsError("当前实验没有远端 notebook 路径，无法执行")

    if push:
        parent = posixpath.dirname(remote_path)
        if parent:
            workspace.client.ensure_dir(parent)
        workspace.client.write(remote_path, "notebook", notebook)

    command = remote_command(remote_path, timeout)
    started = time.monotonic()
    with TerminalSession(workspace.client) as terminal:
        result = run_command(terminal, command, timeout=timeout + 120)
    duration = time.monotonic() - started
    if result.exit_code != 0:
        raise WhucsError(
            f"远端 notebook 执行失败（exit={result.exit_code}）：\n{result.output[-2000:]}"
        )

    content = workspace.client.read(remote_path)
    if content.kind != "notebook" or not isinstance(content.payload, dict):
        raise WhucsError(f"远端 notebook 内容异常：{remote_path}")
    executed = content.payload
    code_cells, errors = summarize_notebook(executed)
    if fetch:
        write_notebook(source, executed)
        # 让 manifest 记住“本地/远端已一致”，避免下次 status 误报
        manifest = getattr(workspace, "manifest", None)
        local_dir = getattr(workspace, "local_dir", None)
        if manifest is not None and local_dir is not None:
            key = posixpath.basename(remote_path)
            manifest.files[key] = FileEntry(
                local_hash=hash_notebook(executed),
                remote_hash=hash_notebook(executed),
                size=source.stat().st_size,
                synced_at=time.strftime("%Y%m%d-%H%M%S"),
            )
            manifest.save(local_dir)
    return RemoteNotebookResult(
        local_path=source,
        remote_path=remote_path,
        code_cells=code_cells,
        errors=errors,
        duration=duration,
        fetched=fetch,
        log=result.output[-2000:],
    )
