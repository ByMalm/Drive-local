from pathlib import Path

from wallpapers_drive.drive import resolve_target_folder
from wallpapers_drive.state import StateStore


class FakeFolderClient:
    def __init__(self, metadata=None, existing=None):
        self.metadata = metadata
        self.existing = existing
        self.created: list[str] = []

    def get_folder_metadata(self, folder_id: str):
        return self.metadata

    def find_folder(self, name: str):
        return self.existing

    def create_folder(self, name: str):
        self.created.append(name)
        return "created-id"


def test_valid_cached_folder_is_reused(tmp_path: Path):
    state = StateStore(tmp_path / "state.json")
    state.set_folder_id("cached-id")
    client = FakeFolderClient(
        metadata={"id": "cached-id", "name": "Wallpapers", "trashed": False},
        existing="should-not-be-used",
    )

    assert resolve_target_folder(client, "wallpapers", state) == "cached-id"
    assert client.created == []


def test_stale_cached_folder_triggers_lookup(tmp_path: Path):
    state = StateStore(tmp_path / "state.json")
    state.set_folder_id("stale-id")
    client = FakeFolderClient(metadata=None, existing="found-id")

    assert resolve_target_folder(client, "wallpapers", state) == "found-id"
    assert state.get_folder_id() == "found-id"


def test_trashed_or_renamed_cached_folder_is_replaced(tmp_path: Path):
    state = StateStore(tmp_path / "state.json")
    state.set_folder_id("cached-id")
    client = FakeFolderClient(
        metadata={"id": "cached-id", "name": "Other", "trashed": False},
        existing=None,
    )

    assert resolve_target_folder(client, "wallpapers", state) == "created-id"
    assert client.created == ["wallpapers"]
    assert state.get_folder_id() == "created-id"


def test_creates_folder_when_not_found(tmp_path: Path):
    state = StateStore(tmp_path / "state.json")
    client = FakeFolderClient(metadata=None, existing=None)

    assert resolve_target_folder(client, "wallpapers", state) == "created-id"
    assert state.get_folder_id() == "created-id"
