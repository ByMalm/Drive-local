import time
from pathlib import Path

from wallpapers_drive.config import load_config
from wallpapers_drive.database import DriveItemRecord, SyncDatabase
from wallpapers_drive.drive import FOLDER_MIME_TYPE
from wallpapers_drive.drive_monitor import DriveMonitor

ROOT_ID = "root-real"


def _metadata(
    file_id: str,
    name: str,
    mime_type: str,
    parent: str | None = ROOT_ID,
    *,
    size: str | None = None,
) -> dict:
    data = {
        "id": file_id,
        "name": name,
        "mimeType": mime_type,
        "modifiedTime": "2026-12-19T05:00:00.000Z",
        "webViewLink": f"https://drive.google.com/file/d/{file_id}/view",
    }
    if parent is not None:
        data["parents"] = [parent]
    if size is not None:
        data["size"] = size
    return data


class FakeInventoryClient:
    def __init__(self) -> None:
        self.files = [
            _metadata(ROOT_ID, "My Drive", FOLDER_MIME_TYPE, None),
            _metadata("folder-1", "Projects", FOLDER_MIME_TYPE),
            _metadata(
                "doc-1",
                "Roadmap",
                "application/vnd.google-apps.document",
                "folder-1",
            ),
            _metadata("file-1", "photo.png", "image/png", size="2048"),
            _metadata("trashed-1", "Old", "text/plain", size="10"),
        ]
        self.files[-1]["trashed"] = True
        self.changes: list[dict] = []
        self.next_token = "token-1"
        self.list_all_calls = 0
        self.change_tokens: list[str] = []
        self.fail = False

    def get_root_folder_id(self) -> str:
        return ROOT_ID

    def get_changes_start_token(self) -> str:
        return "token-0"

    def list_all_items(self) -> list[dict]:
        if self.fail:
            raise OSError("network down")
        self.list_all_calls += 1
        return list(self.files)

    def list_changes(self, page_token: str) -> tuple[list[dict], str]:
        if self.fail:
            raise OSError("network down")
        self.change_tokens.append(page_token)
        changes = list(self.changes)
        self.changes.clear()
        return changes, self.next_token


def _make_monitor(tmp_path: Path):
    config = load_config(
        env={},
        overrides={
            "local_dir": tmp_path / "local",
            "credentials_file": tmp_path / "credentials.json",
            "token_file": tmp_path / "token.json",
            "state_file": tmp_path / "state.json",
            "database_file": tmp_path / "sync.db",
            "drive_monitor_interval": 0.05,
        },
    )
    db = SyncDatabase(config.database_file)
    fake = FakeInventoryClient()
    monitor = DriveMonitor(
        config,
        database=db,
        credentials_loader=lambda _cfg: object(),
        client_factory=lambda _creds: fake,
    )
    return monitor, db, fake


def _wait_for(predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError("condition not met before timeout")


def test_full_inventory_caches_all_drive_items_without_downloads(tmp_path: Path):
    monitor, db, fake = _make_monitor(tmp_path)
    try:
        assert monitor.sync_once() is True
        # Full snapshot was rebuilt once; root itself is not stored as an item.
        assert fake.list_all_calls == 1
        assert fake.change_tokens == ["token-0"]
        items = {item.file_id: item for item in db.list_drive_items()}
        assert set(items) == {"folder-1", "doc-1", "file-1"}

        meta = db.drive_inventory_meta()
        assert meta.initialized is True
        assert meta.count == 3
        assert meta.root_id == ROOT_ID
        assert meta.synced_at is not None

        assert items["folder-1"].parent_id == ROOT_ID
        assert items["doc-1"].parent_id == "folder-1"
        assert items["doc-1"].mime_type == "application/vnd.google-apps.document"
        assert items["doc-1"].size is None
        assert items["file-1"].size == 2048
        assert items["file-1"].web_view_link.endswith("/file-1/view")
    finally:
        monitor.close()


def test_incremental_changes_update_move_add_and_remove_subtree(tmp_path: Path):
    monitor, db, fake = _make_monitor(tmp_path)
    try:
        assert monitor.sync_once() is True
        first_meta = db.drive_inventory_meta()

        fake.next_token = "token-2"
        fake.changes = [
            {
                "fileId": "file-1",
                "file": _metadata("file-1", "renamed.png", "image/png", "folder-1", size="2048"),
            },
            {
                "fileId": "doc-2",
                "file": _metadata(
                    "doc-2", "Notes", "application/vnd.google-apps.document", "folder-1"
                ),
            },
            {
                "fileId": "gone-1",
                "removed": True,
            },
        ]
        assert monitor.sync_once() is True
        assert fake.list_all_calls == 1  # Incremental sync did not relist everything.
        assert fake.change_tokens[-1] == "token-1"

        items = {item.file_id: item for item in db.list_drive_items()}
        assert items["file-1"].name == "renamed.png"
        assert items["file-1"].parent_id == "folder-1"
        assert "doc-2" in items
        assert "gone-1" not in items
        assert db.drive_inventory_meta().revision > first_meta.revision

        # Removing a folder removes all cached descendants as well.
        fake.next_token = "token-3"
        fake.changes = [{"fileId": "folder-1", "removed": True}]
        assert monitor.sync_once() is True
        remaining = {item.file_id for item in db.list_drive_items()}
        assert remaining == set()
        assert db.drive_inventory_meta().count == 0
    finally:
        monitor.close()


def test_failed_sync_keeps_last_cached_inventory(tmp_path: Path):
    monitor, db, fake = _make_monitor(tmp_path)
    try:
        assert monitor.sync_once() is True
        cached = db.list_drive_items()
        fake.fail = True
        assert monitor.sync_once() is False
        assert db.list_drive_items() == cached
        assert "error" in monitor.status().message.lower()
    finally:
        monitor.close()


def test_worker_syncs_when_network_comes_online(tmp_path: Path):
    monitor, db, fake = _make_monitor(tmp_path)
    try:
        monitor.start()
        assert fake.list_all_calls == 0  # Waiting for connectivity.
        monitor.set_online(True)
        _wait_for(lambda: db.drive_inventory_meta().count == 3)
        assert monitor.status().item_count == 3

        monitor.set_online(False)
        _wait_for(lambda: monitor.status().online is False)
        assert "offline" in monitor.status().message.lower()
        # Cached snapshot remains available offline.
        assert len(db.list_drive_items()) == 3
    finally:
        monitor.close()


def test_normalize_drive_item_handles_missing_fields():
    from wallpapers_drive.drive_monitor import normalize_drive_item

    assert normalize_drive_item({}) is None
    record = normalize_drive_item(
        {"id": "x", "name": "Doc", "mimeType": "text/plain", "size": "bad"}
    )
    assert isinstance(record, DriveItemRecord)
    assert record.file_id == "x"
    assert record.parent_id is None
    assert record.size is None
