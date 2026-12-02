from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from src.config import DEFAULT_SYNC_EXCLUDE, load_config
from src.errors import ConfigError


def test_load_config_basic(sample_config: Path, tmp_path: Path):
    config = load_config(sample_config, workspace=tmp_path)
    assert config.username == "2025000001"
    assert config.password == "secret"
    assert config.base_url == "https://cslabcg.whu.edu.cn"
    assert config.workspace == tmp_path.resolve()
    assert config.sync_exclude == DEFAULT_SYNC_EXCLUDE
    assert "materials/**" in config.sync_exclude


def test_config_optional_fields(tmp_path: Path):
    path = tmp_path / "config.json"
    path.write_text(
        json.dumps(
            {
                "username": "u",
                "password": "p",
                "base_url": "https://example.test/",
                "state_dir": str(tmp_path / "state"),
                "sync_exclude": ["foo/**"],
                "captcha_retries": 5,
            }
        ),
        encoding="utf-8",
    )
    config = load_config(path, workspace=tmp_path)
    assert config.base_url == "https://example.test"
    assert config.state_dir == tmp_path / "state"
    assert config.sync_exclude == ("foo/**",)
    assert config.captcha_retries == 5


def test_env_var_and_default_search(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    path = tmp_path / "custom.json"
    path.write_text(json.dumps({"username": "u", "password": "p"}), encoding="utf-8")
    monkeypatch.setenv("WHUCS_CONFIG", str(path))
    config = load_config(workspace=tmp_path)
    assert config.username == "u"

    monkeypatch.delenv("WHUCS_CONFIG")
    monkeypatch.chdir(tmp_path)
    (tmp_path / "config.json").write_text(
        json.dumps({"username": "cwd", "password": "p"}), encoding="utf-8"
    )
    assert load_config().username == "cwd"


def test_missing_config(tmp_path: Path):
    with pytest.raises(ConfigError, match="找不到配置文件"):
        load_config(tmp_path / "nope.json")


def test_bad_json(tmp_path: Path):
    path = tmp_path / "config.json"
    path.write_text("{not json", encoding="utf-8")
    with pytest.raises(ConfigError, match="不是合法 JSON"):
        load_config(path)


def test_missing_password(tmp_path: Path):
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"username": "u"}), encoding="utf-8")
    with pytest.raises(ConfigError, match="password"):
        load_config(path)


def test_sync_exclude_type_validation(tmp_path: Path):
    path = tmp_path / "config.json"
    path.write_text(
        json.dumps({"username": "u", "password": "p", "sync_exclude": "foo"}),
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="sync_exclude"):
        load_config(path)


def test_permission_warning(sample_config: Path, tmp_path: Path):
    config = load_config(sample_config, workspace=tmp_path)
    assert config.permission_warning() is None
    os.chmod(sample_config, 0o644)
    assert "chmod 600" in (config.permission_warning() or "")


def test_state_dir_env_override(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("WHUCS_STATE_DIR", str(tmp_path / "st"))
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"username": "u", "password": "p"}), encoding="utf-8")
    config = load_config(path, workspace=tmp_path)
    assert config.state_dir == tmp_path / "st"
    assert config.cookie_path == tmp_path / "st" / "cookies.json"
