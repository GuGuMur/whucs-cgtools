from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from src import __version__
from src.cli import _chdir_code, _normalize_argv, _read_notebook_codes, _resolve_code, app, main

runner = CliRunner()


def test_version_flag():
    result = runner.invoke(app, ["--version"])
    assert result.exit_code == 0
    assert __version__ in result.output


def test_no_args_shows_help():
    result = runner.invoke(app, [])
    assert result.exit_code == 0
    assert "Commands" in result.output


def test_doctor_offline(tmp_path: Path, tmp_path_factory):
    config = tmp_path / "config.json"
    config.write_text(
        json.dumps({"username": "2025000001", "password": "secret"}), encoding="utf-8"
    )
    state = tmp_path / "state"
    result = runner.invoke(
        app,
        [
            "--json",
            "--config",
            str(config),
            "--workspace",
            str(tmp_path),
            "doctor",
            "--offline",
        ],
        env={"WHUCS_STATE_DIR": str(state)},
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert "httpx2" in payload
    assert payload["配置文件"].endswith("config.json")


def test_doctor_missing_config(tmp_path: Path):
    result = runner.invoke(
        app,
        ["--config", str(tmp_path / "nope.json"), "doctor", "--offline"],
        env={"WHUCS_STATE_DIR": str(tmp_path / "state")},
    )
    assert result.exit_code == 0
    assert "找不到配置文件" in result.output


def test_doctor_json(tmp_path: Path):
    config = tmp_path / "config.json"
    config.write_text(
        json.dumps({"username": "2025000001", "password": "secret"}), encoding="utf-8"
    )
    result = runner.invoke(
        app,
        ["--json", "--config", str(config), "doctor", "--offline"],
        env={"WHUCS_STATE_DIR": str(tmp_path / "state")},
    )
    assert result.exit_code == 0, result.output
    assert '"httpx2"' in result.output


def test_normalize_global_options_after_command():
    assert _normalize_argv(["env", "2211", "--json"]) == ["--json", "env", "2211"]
    assert _normalize_argv(["--captcha", "ABCD", "login"]) == ["--captcha", "ABCD", "login"]
    assert _normalize_argv(["pull", "2211", "-f", "--dry-run"]) == [
        "pull",
        "2211",
        "-f",
        "--dry-run",
    ]
    assert _normalize_argv(["guides", "--assign", "902", "--json"]) == [
        "--assign",
        "902",
        "--json",
        "guides",
    ]
    assert _normalize_argv(["--config=cfg.json", "doctor"]) == ["--config=cfg.json", "doctor"]
    # -c 是 run --code 的短选项，不能被当成全局 --config 挪走
    assert _normalize_argv(["run", "2211", "-c", "print(1)"]) == [
        "run",
        "2211",
        "-c",
        "print(1)",
    ]


def test_main_reports_error_without_traceback(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["whucs", "assignments"])
    with pytest.raises(SystemExit) as excinfo:
        main()
    assert excinfo.value.code == 2
    assert "请用 --course" in capsys.readouterr().err


def test_read_notebook_codes(tmp_path: Path):
    nb = {
        "cells": [
            {"cell_type": "markdown", "source": ["# title"]},
            {"cell_type": "code", "source": ["a = 1\n", "print(a)"]},
            {"cell_type": "code", "source": "print(2)"},
        ]
    }
    path = tmp_path / "x.ipynb"
    path.write_text(json.dumps(nb), encoding="utf-8")
    assert _read_notebook_codes(path) == ["a = 1\nprint(a)", "print(2)"]


def test_resolve_code_sources(tmp_path: Path):
    code, source = _resolve_code("1+1", None, None)
    assert code == ["1+1"] and source == "inline"

    script = tmp_path / "x.py"
    script.write_text("print(1)", encoding="utf-8")
    code, source = _resolve_code(None, str(script), None)
    assert code == ["print(1)"] and source == str(script)

    with pytest.raises(Exception, match="只能提供一个"):
        _resolve_code("1", "x.py", None)


def test_chdir_code():
    code = _chdir_code("work")
    assert "os.chdir" in code and '"work"' in code
    assert "os.path.expanduser('~')" in code
    assert _chdir_code("").count("os.chdir") == 1
