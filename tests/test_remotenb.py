from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from src import remotenb
from src.crypto import hash_notebook
from src.errors import WhucsError
from src.jupyter import RemoteContent
from src.sync import Manifest


class FakeClient:
    def __init__(self, executed: dict) -> None:
        self.executed = executed
        self.written: list[tuple[str, str, dict]] = []
        self.ensured: list[str] = []

    def ensure_dir(self, path: str) -> None:
        self.ensured.append(path)

    def write(self, path: str, kind: str, payload: dict) -> None:
        self.written.append((path, kind, payload))

    def read(self, path: str) -> RemoteContent:
        return RemoteContent(path=path, kind="notebook", fmt="json", payload=self.executed, size=1)


class DummyTerminal:
    def __init__(self, client) -> None:
        self.client = client

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def make_notebook(outputs=None) -> dict:
    return {
        "cells": [
            {"cell_type": "markdown", "metadata": {}, "source": ["# demo"]},
            {
                "cell_type": "code",
                "metadata": {},
                "source": ["print(1)"],
                "execution_count": None,
                "outputs": outputs or [],
            },
        ],
        "metadata": {},
        "nbformat": 4,
        "nbformat_minor": 4,
    }


def test_remote_command_quotes_path():
    command = remotenb.remote_command("work/kNN__.ipynb", 600)
    assert command.startswith("cd work && jupyter nbconvert")
    assert "--ExecutePreprocessor.timeout=600" in command
    command = remotenb.remote_command("my notebook.ipynb", 30)
    assert "my notebook.ipynb" in command


def test_summarize_counts_errors():
    notebook = make_notebook([{"output_type": "error", "ename": "ValueError", "traceback": []}])
    assert remotenb.summarize_notebook(notebook) == (1, 1)


def test_run_remote_notebook_flow(tmp_path: Path, monkeypatch):
    local = tmp_path / "nb.ipynb"
    local.write_text(json.dumps(make_notebook()), encoding="utf-8")
    executed = make_notebook([{"output_type": "stream", "name": "stdout", "text": "1\n"}])
    client = FakeClient(executed)
    manifest = Manifest()
    workspace = SimpleNamespace(
        client=client,
        manifest=SimpleNamespace(
            notebook="work/nb.ipynb", files=manifest.files, save=manifest.save
        ),
        local_dir=tmp_path,
    )
    monkeypatch.setattr(remotenb, "TerminalSession", DummyTerminal)
    monkeypatch.setattr(
        remotenb,
        "run_command",
        lambda terminal, command, timeout: SimpleNamespace(exit_code=0, output="ok"),
    )

    result = remotenb.run_remote_notebook(workspace, local, timeout=30)
    assert result.ok
    assert client.ensured == ["work"]
    assert client.written[0][0] == "work/nb.ipynb"
    assert client.written[0][1] == "notebook"
    saved = json.loads(local.read_text())
    assert saved["cells"][1]["outputs"][0]["text"] == "1\n"
    entry = workspace.manifest.files["nb.ipynb"]
    assert entry.local_hash == hash_notebook(executed)
    assert entry.remote_hash == hash_notebook(executed)


def test_run_remote_notebook_failure(tmp_path: Path, monkeypatch):
    local = tmp_path / "nb.ipynb"
    local.write_text(json.dumps(make_notebook()), encoding="utf-8")
    workspace = SimpleNamespace(
        client=FakeClient(make_notebook()),
        manifest=SimpleNamespace(notebook="nb.ipynb", files={}, save=lambda path: None),
        local_dir=tmp_path,
    )
    monkeypatch.setattr(remotenb, "TerminalSession", DummyTerminal)
    monkeypatch.setattr(
        remotenb,
        "run_command",
        lambda terminal, command, timeout: SimpleNamespace(exit_code=1, output="boom"),
    )
    with pytest.raises(WhucsError, match="执行失败"):
        remotenb.run_remote_notebook(workspace, local)


def test_run_remote_notebook_no_fetch(tmp_path: Path, monkeypatch):
    local = tmp_path / "nb.ipynb"
    original = json.dumps(make_notebook())
    local.write_text(original, encoding="utf-8")
    executed = make_notebook([{"output_type": "stream", "name": "stdout", "text": "x"}])
    workspace = SimpleNamespace(
        client=FakeClient(executed),
        manifest=SimpleNamespace(notebook="nb.ipynb", files={}, save=lambda path: None),
        local_dir=tmp_path,
    )
    monkeypatch.setattr(remotenb, "TerminalSession", DummyTerminal)
    monkeypatch.setattr(
        remotenb,
        "run_command",
        lambda terminal, command, timeout: SimpleNamespace(exit_code=0, output="ok"),
    )
    result = remotenb.run_remote_notebook(workspace, local, fetch=False)
    assert not result.fetched
    assert local.read_text() == original
