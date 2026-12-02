"""本地执行 notebook（nbclient），不依赖平台容器。"""

from __future__ import annotations

import time
from dataclasses import dataclass
from pathlib import Path

from .errors import WhucsError


@dataclass(frozen=True)
class NotebookRunResult:
    notebook: Path
    target: Path
    cells: int
    code_cells: int
    errors: int
    duration: float


def run_notebook(
    path: str | Path,
    *,
    output: str | Path | None = None,
    inplace: bool = False,
    timeout: float = 600.0,
    kernel_name: str = "python3",
    allow_errors: bool = False,
    cwd: str | Path | None = None,
) -> NotebookRunResult:
    """用本地 Jupyter kernel 执行 notebook，并把输出写回文件。

    需要可选依赖 ``uv sync --extra labs``。
    """
    try:
        import nbformat
        from nbclient import NotebookClient
        from nbclient.exceptions import CellExecutionError
    except ImportError as exc:  # pragma: no cover - 取决于安装方式
        raise WhucsError("本地执行 notebook 需要 nbclient/nbformat：uv sync --extra labs") from exc

    source = Path(path).expanduser().resolve()
    if not source.is_file():
        raise WhucsError(f"notebook 不存在：{source}")
    try:
        notebook = nbformat.read(source, as_version=4)
    except Exception as exc:
        raise WhucsError(f"无法解析 notebook {source}：{exc}") from exc

    workdir = Path(cwd).expanduser().resolve() if cwd else source.parent
    if not workdir.is_dir():
        raise WhucsError(f"工作目录不存在：{workdir}")

    client = NotebookClient(
        notebook,
        timeout=timeout,
        kernel_name=kernel_name,
        allow_errors=allow_errors,
        resources={"metadata": {"path": str(workdir)}},
    )
    started = time.monotonic()
    try:
        client.execute()
    except CellExecutionError as exc:
        raise WhucsError(f"notebook 执行失败：{exc}") from exc
    duration = time.monotonic() - started

    if output is not None:
        target = Path(output).expanduser().resolve()
    elif inplace:
        target = source
    else:
        target = source.with_name(source.stem + ".executed.ipynb")
    target.parent.mkdir(parents=True, exist_ok=True)
    nbformat.write(notebook, target)

    code_cells = [cell for cell in notebook.cells if cell.get("cell_type") == "code"]
    errors = sum(
        1
        for cell in code_cells
        for output_item in cell.get("outputs", [])
        if output_item.get("output_type") == "error"
    )
    return NotebookRunResult(
        notebook=source,
        target=target,
        cells=len(notebook.cells),
        code_cells=len(code_cells),
        errors=errors,
        duration=duration,
    )
