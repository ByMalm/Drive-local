import hashlib
import json
import threading
import time
from pathlib import Path

from wallpapers_drive.config import load_config
from wallpapers_drive.connectivity import ConnectivityMonitor
from wallpapers_drive.drive import FOLDER_MIME_TYPE
from wallpapers_drive.files import compute_md5
from wallpapers_drive.sync_engine import SyncEngine

ROOT_ID = "root-id"


class FakeDriveClient:
    """In-memory fake of the Drive operations used by the sync engine."""

    def __init__(self):
        self.lock = threading.RLock()
        self.online = True
        self._next_id = 1
        self.items = {
            ROOT_ID: {
                "id": ROOT_ID,
                "name": "wallpapers",
                "mimeType": FOLDER_MIME_TYPE,
                "parent": None,
                "trashed": False,
                "md5": None,
            }
        }
        self.children = {ROOT_ID: set()}

    def _guard(self) -> None:
        if not self.online:
            raise OSError("network is down")

    def _new_id(self) -> str:
        value = f"id-{self._next_id}"
        self._next_id += 1
        return value

    def add_remote_file(self, name: str, content: bytes, folder_id: str = ROOT_ID) -> str:
        file_id = self._new_id()
        self.items[file_id] = {
            "id": file_id,
            "name": name,
            "mimeType": "image/png",
            "parent": folder_id,
            "trashed": False,
            "md5": hashlib.md5(content).hexdigest(),
        }
        self.children[folder_id].add(file_id)
        return file_id

    def get_folder_metadata(self, folder_id: str):
        self._guard()
        with self.lock:
            item = self.items.get(folder_id)
            if item is None:
                return None
            return {"id": folder_id, "name": item["name"], "trashed": item["trashed"]}

    def find_folder(self, name: str):
        self._guard()
        with self.lock:
            item = self.items[ROOT_ID]
            if not item["trashed"] and item["name"].lower() == name.lower():
                return ROOT_ID
        return None

    def create_folder(self, name: str, parent_id: str | None = None) -> str:
        self._guard()
        with self.lock:
            folder_id = self._new_id()
            parent = parent_id or ROOT_ID
            self.items[folder_id] = {
                "id": folder_id,
                "name": name,
                "mimeType": FOLDER_MIME_TYPE,
                "parent": parent,
                "trashed": False,
                "md5": None,
            }
            self.children.setdefault(parent, set()).add(folder_id)
            self.children[folder_id] = set()
            return folder_id

    def list_folder_items(self, folder_id: str):
        self._guard()
        with self.lock:
            result = []
            for child_id in self.children.get(folder_id, set()):
                item = self.items[child_id]
                if item["trashed"]:
                    continue
                result.append(
                    {
                        "id": item["id"],
                        "name": item["name"],
                        "mimeType": item["mimeType"],
                        "md5Checksum": item["md5"],
                    }
                )
            return result

    def list_folder_files(self, folder_id: str):
        return [
            item
            for item in self.list_folder_items(folder_id)
            if item["mimeType"] != FOLDER_MIME_TYPE
        ]

    def upload_file(self, folder_id: str, path: Path, remote_name: str, mime_type: str):
        self._guard()
        with self.lock:
            file_id = self._new_id()
            self.items[file_id] = {
                "id": file_id,
                "name": remote_name,
                "mimeType": mime_type,
                "parent": folder_id,
                "trashed": False,
                "md5": compute_md5(path),
            }
            self.children.setdefault(folder_id, set()).add(file_id)
            return {"id": file_id, "name": remote_name}

    def update_file_content(self, file_id: str, path: Path, mime_type: str):
        self._guard()
        with self.lock:
            item = self.items[file_id]
            item["md5"] = compute_md5(path)
            item["mimeType"] = mime_type
            return {"id": file_id, "name": item["name"]}

    def get_file_parents(self, file_id: str) -> list[str]:
        self._guard()
        with self.lock:
            item = self.items.get(file_id)
            if item is None or item["trashed"] or item["parent"] is None:
                return []
            return [item["parent"]]

    def move_file(
        self,
        file_id: str,
        *,
        new_name: str | None = None,
        add_parent_id: str | None = None,
        remove_parent_id: str | None = None,
    ):
        self._guard()
        with self.lock:
            item = self.items[file_id]
            if new_name is not None:
                item["name"] = new_name
            if add_parent_id is not None or remove_parent_id is not None:
                old_parent = item["parent"]
                if old_parent is not None:
                    self.children.get(old_parent, set()).discard(file_id)
                item["parent"] = add_parent_id or old_parent
                if item["parent"] is not None:
                    self.children.setdefault(item["parent"], set()).add(file_id)
            return {"id": file_id, "name": item["name"]}

    def trash_file(self, file_id: str) -> None:
        self._guard()
        with self.lock:
            stack = [file_id]
            while stack:
                current = stack.pop()
                item = self.items.get(current)
                if item is None or item["trashed"]:
                    continue
                item["trashed"] = True
                stack.extend(self.children.get(current, set()))

    def path_map(self) -> dict[str, dict]:
        """Return active (non-trashed) items keyed by path relative to ROOT_ID."""
        with self.lock:
            result: dict[str, dict] = {}

            def walk(folder_id: str, prefix: str) -> None:
                for child_id in self.children.get(folder_id, set()):
                    item = self.items[child_id]
                    if item["trashed"]:
                        continue
                    rel = f"{prefix}/{item['name']}" if prefix else item["name"]
                    result[rel] = item
                    if item["mimeType"] == FOLDER_MIME_TYPE:
                        walk(child_id, rel)

            walk(ROOT_ID, "")
            return result


def _wait_for(predicate, timeout=6.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    raise AssertionError("condition not met before timeout")


def _make_engine(tmp_path: Path):
    local_dir = tmp_path / "local"
    local_dir.mkdir()
    (tmp_path / "state.json").write_text(json.dumps({"folder_id": ROOT_ID}))
    config = load_config(
        env={},
        overrides={
            "local_dir": local_dir,
            "drive_folder_name": "wallpapers",
            "credentials_file": tmp_path / "credentials.json",
            "token_file": tmp_path / "token.json",
            "state_file": tmp_path / "state.json",
            "database_file": tmp_path / "sync.db",
            "stable_checks": 1,
            "stable_interval": 0.01,
            "stable_timeout": 1.0,
            "max_retries": 2,
            "retry_backoff": 1.0,
            "connectivity_host": "127.0.0.1",
            "connectivity_port": 1,
            "connectivity_timeout": 0.05,
            "connectivity_interval": 0.02,
        },
    )
    fake = FakeDriveClient()
    state = {"online": True}
    monitor = ConnectivityMonitor(checker=lambda: state["online"], interval=0.02)
    engine = SyncEngine(
        config,
        monitor=monitor,
        credentials_loader=lambda _cfg: object(),
        client_factory=lambda _creds: fake,
    )
    return engine, fake, state, local_dir, monitor


def test_initial_sync_and_offline_queue_replayed_on_reconnect(tmp_path: Path):
    engine, fake, state, local_dir, monitor = _make_engine(tmp_path)
    (local_dir / "a.txt").write_text("alpha")
    engine.start()
    try:
        _wait_for(lambda: engine.status().pending == 0 and "a.txt" in fake.path_map())
        assert fake.path_map()["a.txt"]["md5"] == compute_md5(local_dir / "a.txt")

        # Simulate going offline.
        state["online"] = False
        monitor.check_now()
        _wait_for(lambda: engine.status().online is False)

        # Local operations while offline: new folder, new file, rename + move.
        (local_dir / "docs").mkdir()
        (local_dir / "docs" / "b.txt").write_text("bravo")
        (local_dir / "a.txt").rename(local_dir / "c.txt")
        (local_dir / "c.txt").rename(local_dir / "docs" / "c.txt")

        _wait_for(lambda: engine.status().pending >= 4)
        assert set(fake.path_map()) == {"a.txt"}  # Remote unchanged while offline.

        # Reconnect: queue is flushed automatically.
        state["online"] = True
        monitor.check_now()
        _wait_for(
            lambda: engine.status().pending == 0
            and set(fake.path_map()) == {"docs", "docs/b.txt", "docs/c.txt"}
        )
        remote = fake.path_map()
        assert remote["docs/c.txt"]["md5"] == compute_md5(local_dir / "docs" / "c.txt")
        assert remote["docs/b.txt"]["md5"] == compute_md5(local_dir / "docs" / "b.txt")

        # Offline delete + content update.
        state["online"] = False
        monitor.check_now()
        _wait_for(lambda: engine.status().online is False)
        (local_dir / "docs" / "b.txt").unlink()
        (local_dir / "docs" / "c.txt").write_text("updated content")
        _wait_for(lambda: engine.status().pending >= 2)
        assert "docs/b.txt" in fake.path_map()

        state["online"] = True
        monitor.check_now()
        _wait_for(
            lambda: engine.status().pending == 0
            and "docs/b.txt" not in fake.path_map()
            and fake.path_map()["docs/c.txt"]["md5"]
            == compute_md5(local_dir / "docs" / "c.txt")
        )

        # Offline folder deletion removes the remote folder tree (trash).
        state["online"] = False
        monitor.check_now()
        _wait_for(lambda: engine.status().online is False)
        import shutil

        shutil.rmtree(local_dir / "docs")
        _wait_for(lambda: engine.status().pending >= 1)

        state["online"] = True
        monitor.check_now()
        _wait_for(
            lambda: engine.status().pending == 0 and "docs" not in fake.path_map()
        )
    finally:
        engine.stop()
        engine.db.close()


def test_offline_moves_and_deletes_coalesce_to_latest_state(tmp_path: Path):
    engine, fake, state, local_dir, monitor = _make_engine(tmp_path)
    (local_dir / "a.txt").write_text("alpha")
    (local_dir / "keep.txt").write_text("keep")
    engine.start()
    try:
        _wait_for(
            lambda: engine.status().pending == 0
            and set(fake.path_map()) == {"a.txt", "keep.txt"}
        )

        state["online"] = False
        monitor.check_now()
        _wait_for(lambda: engine.status().online is False)

        # Chained move + delete of a moved remote file while offline.
        (local_dir / "a.txt").rename(local_dir / "b.txt")
        (local_dir / "b.txt").rename(local_dir / "c.txt")
        (local_dir / "c.txt").unlink()

        # Delete then recreate with the same name.
        (local_dir / "keep.txt").unlink()
        (local_dir / "keep.txt").write_text("recreated")

        _wait_for(lambda: engine.status().pending >= 3)

        state["online"] = True
        monitor.check_now()
        _wait_for(
            lambda: engine.status().pending == 0
            and set(fake.path_map()) == {"keep.txt"}
        )
        remote = fake.path_map()
        assert remote["keep.txt"]["md5"] == compute_md5(local_dir / "keep.txt")
        assert "a.txt" not in remote and "b.txt" not in remote and "c.txt" not in remote
    finally:
        engine.stop()
        engine.db.close()


def test_offline_folder_move_with_new_file_reuses_remote_folder(tmp_path: Path):
    engine, fake, state, local_dir, monitor = _make_engine(tmp_path)
    (local_dir / "photos").mkdir()
    (local_dir / "photos" / "old.txt").write_text("old")
    engine.start()
    try:
        _wait_for(
            lambda: engine.status().pending == 0
            and set(fake.path_map()) == {"photos", "photos/old.txt"}
        )
        state["online"] = False
        monitor.check_now()
        _wait_for(lambda: engine.status().online is False)

        (local_dir / "photos" / "new.txt").write_text("new")
        (local_dir / "photos").rename(local_dir / "gallery")
        _wait_for(lambda: engine.status().pending >= 2)

        state["online"] = True
        monitor.check_now()
        _wait_for(
            lambda: engine.status().pending == 0
            and set(fake.path_map())
            == {"gallery", "gallery/old.txt", "gallery/new.txt"}
        )
        assert "gallery" in fake.path_map()
        assert "photos" not in fake.path_map()
    finally:
        engine.stop()
        engine.db.close()


def test_forget_local_path_prevents_remote_delete_after_removal(tmp_path: Path):
    engine, fake, _state, local_dir, _monitor = _make_engine(tmp_path)
    (local_dir / "a.txt").write_text("alpha")
    engine.start()
    try:
        _wait_for(
            lambda: engine.status().pending == 0 and "a.txt" in fake.path_map()
        )
        engine.forget_local_path("a.txt")
        (local_dir / "a.txt").unlink()
        engine.request_rescan()
        time.sleep(0.3)
        assert "a.txt" in fake.path_map()
        assert engine.status().pending == 0
        assert engine.db.get_remote_item("a.txt") is None
    finally:
        engine.stop()
        engine.db.close()


def test_cancel_pending_for_prefix_only_removes_matching_operations(tmp_path: Path):
    engine, _fake, _state, _local_dir, _monitor = _make_engine(tmp_path)
    try:
        engine.db.enqueue("create_folder", {"path": "Album/Sub"})
        engine.db.enqueue("upload_file", {"path": "Album/photo.png", "wait": True})
        engine.db.enqueue("create_folder", {"path": "Other"})
        engine.cancel_pending_for_prefix("Album")
        remaining = [op.payload.get("path") for op in engine.pending_operations()]
        assert remaining == ["Other"]
    finally:
        engine.db.close()


def test_bootstrap_adopts_remote_duplicate_without_uploading_again(tmp_path: Path):
    engine, fake, _state, local_dir, _monitor = _make_engine(tmp_path)
    (local_dir / "photo.png").write_bytes(b"same-image-bytes")
    remote_id = fake.add_remote_file("01-Wallpaper.png", b"same-image-bytes")
    fake.add_remote_file("remote-only.png", b"remote-only")

    engine.start()
    try:
        _wait_for(lambda: engine.status().ready and engine.status().pending == 0)
        time.sleep(0.2)  # Give the worker time to finish reconciliation.
        adopted = engine.db.get_remote_item("photo.png")
        assert adopted is not None
        assert adopted.file_id == remote_id
        assert adopted.name == "01-Wallpaper.png"
        assert len([p for p in fake.path_map() if p.endswith(".png")]) == 2
        # Remote-only files are preserved (never deleted during bootstrap).
        assert "remote-only.png" in fake.path_map()
    finally:
        engine.stop()
        engine.db.close()


def test_manual_offline_mode_queues_changes_and_replays_when_reenabled(
    tmp_path: Path,
):
    engine, fake, _state, local_dir, _monitor = _make_engine(tmp_path)
    (local_dir / "a.txt").write_text("alpha")
    engine.start()
    try:
        _wait_for(
            lambda: engine.status().pending == 0 and "a.txt" in fake.path_map()
        )
        engine.set_online_mode(False)
        assert engine.online_mode is False
        assert engine.status().online_mode is False
        assert engine.status().online is False
        assert engine.db.get_setting("online_mode") == "0"

        (local_dir / "Album").mkdir()
        (local_dir / "Album" / "offline.txt").write_text("queued while offline")
        _wait_for(lambda: engine.status().pending >= 2)
        time.sleep(0.3)
        assert "Album" not in fake.path_map()
        assert "Album/offline.txt" not in fake.path_map()

        engine.set_online_mode(True)
        assert engine.online_mode is True
        assert engine.db.get_setting("online_mode") == "1"
        _wait_for(
            lambda: engine.status().pending == 0
            and "Album" in fake.path_map()
            and "Album/offline.txt" in fake.path_map()
        )
        assert fake.path_map()["Album/offline.txt"]["md5"] == compute_md5(
            local_dir / "Album" / "offline.txt"
        )
    finally:
        engine.stop()
        engine.db.close()


def test_online_mode_setting_persists_across_engine_instances(tmp_path: Path):
    engine, _fake, _state, _local_dir, _monitor = _make_engine(tmp_path)
    config = engine.config
    try:
        assert engine.online_mode is True
        engine.set_online_mode(False)
        assert engine.db.get_setting("online_mode") == "0"
    finally:
        engine.db.close()

    second = SyncEngine(
        config,
        monitor=ConnectivityMonitor(checker=lambda: True, interval=0.02),
        credentials_loader=lambda _cfg: object(),
        client_factory=lambda _creds: FakeDriveClient(),
    )
    try:
        assert second.online_mode is False
        assert second.status().online_mode is False
        assert second.status().online is False
    finally:
        second.db.close()


def test_transfer_barrier_pauses_local_sync_until_released(tmp_path: Path):
    engine, fake, _state, local_dir, _monitor = _make_engine(tmp_path)
    (local_dir / "first.txt").write_text("first")
    engine.start()
    try:
        _wait_for(
            lambda: engine.status().pending == 0 and "first.txt" in fake.path_map()
        )
        engine.set_transfer_barrier(True)
        assert engine.transfer_barrier is True
        (local_dir / "second.txt").write_text("second")
        _wait_for(lambda: engine.status().pending >= 1)
        time.sleep(0.3)
        assert "second.txt" not in fake.path_map()

        engine.set_transfer_barrier(False)
        assert engine.transfer_barrier is False
        _wait_for(
            lambda: engine.status().pending == 0
            and "second.txt" in fake.path_map()
        )
    finally:
        engine.stop()
        engine.db.close()
