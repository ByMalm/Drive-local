from pathlib import Path

from wallpapers_drive.cli import build_parser, main


def test_parser_defaults():
    args = build_parser().parse_args([])
    assert args.once is False
    assert args.dry_run is False
    assert args.local_dir is None
    assert args.drive_folder_name is None


def test_main_returns_error_when_local_dir_is_missing(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    assert main(["--local-dir", str(tmp_path / "does-not-exist")]) == 1


def test_main_returns_config_error_for_missing_config_file(tmp_path: Path):
    assert main(["--config", str(tmp_path / "missing.toml")]) == 2
