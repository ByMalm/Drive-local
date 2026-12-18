from pathlib import Path

from wallpapers_drive.state import StateStore


def test_missing_file_returns_none(tmp_path: Path):
    store = StateStore(tmp_path / "state.json")
    assert store.get_folder_id() is None


def test_round_trip_and_no_temp_file_left(tmp_path: Path):
    path = tmp_path / "nested" / "state.json"
    store = StateStore(path)

    store.set_folder_id("folder-123")

    assert store.get_folder_id() == "folder-123"
    assert not path.with_name(path.name + ".tmp").exists()


def test_corrupt_file_returns_none(tmp_path: Path):
    path = tmp_path / "state.json"
    path.write_text("{not valid json", encoding="utf-8")
    assert StateStore(path).get_folder_id() is None
