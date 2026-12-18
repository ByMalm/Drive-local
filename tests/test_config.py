from pathlib import Path

import pytest

from wallpapers_drive.config import Config, load_config
from wallpapers_drive.errors import ConfigError


def test_defaults_are_used_without_config_file(tmp_path: Path):
    config = load_config(env={}, overrides={})
    assert isinstance(config, Config)
    assert config.drive_folder_name == "wallpapers"
    assert config.filename_template == "{index:02d}-Wallpaper{suffix}"
    assert config.local_dir == Path.home() / "Pictures" / "Wallpapers"
    assert config.max_retries == 3


def test_precedence_file_then_env_then_overrides(tmp_path: Path):
    config_file = tmp_path / "config.toml"
    config_file.write_text(
        f'local_dir = "{tmp_path / "from_file"}"\n'
        'drive_folder_name = "file-folder"\n'
        "stable_checks = 4\n",
        encoding="utf-8",
    )
    override_dir = tmp_path / "from_override"

    config = load_config(
        config_file=config_file,
        env={
            "WALLPAPERS_DRIVE_DRIVE_FOLDER_NAME": "env-folder",
            "WALLPAPERS_DRIVE_IGNORED_SUFFIXES": ".part, .tmp",
        },
        overrides={"local_dir": override_dir, "drive_folder_name": None},
    )

    assert config.local_dir == override_dir
    assert config.drive_folder_name == "env-folder"
    assert config.stable_checks == 4
    assert config.ignored_suffixes == (".part", ".tmp")


def test_missing_explicit_config_file_raises(tmp_path: Path):
    with pytest.raises(ConfigError):
        load_config(config_file=tmp_path / "missing.toml", env={})


def test_unknown_option_raises(tmp_path: Path):
    config_file = tmp_path / "config.toml"
    config_file.write_text("unknown_option = 1\n", encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(config_file=config_file, env={})


def test_invalid_template_raises(tmp_path: Path):
    with pytest.raises(ConfigError):
        load_config(env={}, overrides={"filename_template": "Wallpaper{suffix}"})


def test_invalid_numeric_value_raises():
    with pytest.raises(ConfigError):
        load_config(env={"WALLPAPERS_DRIVE_MAX_RETRIES": "many"}, overrides={})


def test_invalid_limits_are_rejected():
    with pytest.raises(ConfigError):
        load_config(env={}, overrides={"stable_checks": 0})
    with pytest.raises(ConfigError):
        load_config(env={}, overrides={"max_retries": 0})


def test_xdg_directories_are_respected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    config_home = tmp_path / "config-home"
    state_home = tmp_path / "state-home"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config_home))
    monkeypatch.setenv("XDG_STATE_HOME", str(state_home))

    config = load_config(env={}, overrides={})

    assert config.credentials_file == config_home / "wallpapers-drive" / "credentials.json"
    assert config.token_file == config_home / "wallpapers-drive" / "token.json"
    assert config.state_file == state_home / "wallpapers-drive" / "state.json"
