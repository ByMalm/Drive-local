import time
from pathlib import Path

from wallpapers_drive.config import load_config
from wallpapers_drive.database import DriveItemRecord, RemoteItem, SyncDatabase
from wallpapers_drive.drive import FOLDER_MIME_TYPE
from wallpapers_drive.drive_actions import DriveTransferItem, ReceivedDriveItem
from wallpapers_drive.drive_queue import DriveMutationQueue, is_temp_drive_id


def _wait_for(predicate, timeout=4.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    raise AssertionError("condition not met before timeout")


class FakeDriveService:
    def __init__(self) -> None:
        self.fail: Exception | None = None
        self.folders: list[tuple[str, str, str]] = []
        self.files: list[tuple[str, str, str]] = []
        self.renames: list[tuple[str, str]] = []
        self.sent_to_drive: list[tuple[Path, str, dict]] = []
        self.received: list[tuple[str, str, str, Path]] = []
        self.deleted: list[str] = []
        self._next = 0

    def _id(self, prefix: str) -> str:
        self._next += 1
        return f"{prefix}-{self._next}"

    def create_folder(self, name: str, parent_id: str) -> str:
        if self.fail is not None:
            raise self.fail
        folder_id = self._id("real-folder")
        self.folders.append((name, parent_id, folder_id))
        return folder_id

    def create_file(self, name: str, parent_id: str) -> str:
        if self.fail is not None:
            raise self.fail
        file_id = self._id("real-file")
        self.files.append((name, parent_id, file_id))
        return file_id

    def rename(self, file_id: str, new_name: str) -> None:
        if self.fail is not None:
            raise self.fail
        self.renames.append((file_id, new_name))

    def send_local_path_to_drive(
        self,
        path: Path,
        destination_folder_id: str,
        *,
        existing_items=None,
    ) -> list[DriveTransferItem]:
        if self.fail is not None:
            raise self.fail
        source = Path(path)
        self.sent_to_drive.append(
            (source, destination_folder_id, dict(existing_items or {}))
        )
        results = [
            DriveTransferItem(
                relative_path="",
                file_id=self._id("uploaded"),
                name=source.name,
                is_folder=source.is_dir(),
            )
        ]
        if source.is_dir():
            for child in sorted(source.iterdir(), key=lambda entry: entry.name):
                if child.is_file() and not child.name.startswith("."):
                    results.append(
                        DriveTransferItem(
                            relative_path=child.name,
                            file_id=self._id("uploaded-child"),
                            name=child.name,
                            is_folder=False,
                        )
                    )
        return results

    def receive_from_drive(
        self,
        file_id: str,
        name: str,
        mime_type: str,
        destination_dir: Path,
    ) -> list[ReceivedDriveItem]:
        if self.fail is not None:
            raise self.fail
        destination = Path(destination_dir)
        self.received.append((file_id, name, mime_type, destination))
        target = destination / name
        if mime_type == FOLDER_MIME_TYPE:
            target.mkdir(exist_ok=True)
            return [
                ReceivedDriveItem(
                    file_id=file_id,
                    name=name,
                    mime_type=mime_type,
                    local_path=target,
                    is_folder=True,
                )
            ]
        target.write_bytes(b"downloaded")
        return [
            ReceivedDriveItem(
                file_id=file_id,
                name=name,
                mime_type=mime_type,
                local_path=target,
                is_folder=False,
            )
        ]

    def delete(self, file_id: str) -> None:
        if self.fail is not None:
            raise self.fail
        self.deleted.append(file_id)


class FakeLocalEngine:
    def __init__(self, root: Path, db: SyncDatabase) -> None:
        self.local_dir = root
        self.db = db
        self.barrier_values: list[bool] = []
        self.cancelled: list[str] = []
        self.forgotten: list[str] = []
        self.rescans = 0

    def set_transfer_barrier(self, active: bool) -> None:
        self.barrier_values.append(bool(active))

    def cancel_pending_for_prefix(self, relative_path: str) -> None:
        self.cancelled.append(relative_path)

    def forget_local_path(self, relative_path: str) -> None:
        self.forgotten.append(relative_path)
        self.db.delete_remote_prefix(relative_path)

    def request_rescan(self) -> None:
        self.rescans += 1


def _make_queue(tmp_path: Path, *, max_attempts: int = 5):
    local_dir = tmp_path / "local"
    local_dir.mkdir()
    config = load_config(
        env={},
        overrides={
            "local_dir": local_dir,
            "credentials_file": tmp_path / "credentials.json",
            "token_file": tmp_path / "token.json",
            "state_file": tmp_path / "state.json",
            "database_file": tmp_path / "sync.db",
            "max_operation_attempts": max_attempts,
        },
    )
    db = SyncDatabase(config.database_file)
    db.replace_drive_inventory(
        [
            DriveItemRecord(
                "file-1", "existing.png", "image/png", "root-real", size=10
            )
        ],
        "root-real",
        "token-1",
        "2026-12-19T05:00:00Z",
    )
    service = FakeDriveService()
    queue = DriveMutationQueue(
        config,
        database=db,
        service_provider=lambda: service,
    )
    return queue, db, service


def test_queue_applies_optimistic_changes_and_replays_in_order(tmp_path: Path):
    queue, db, service = _make_queue(tmp_path)
    try:
        temp_folder = queue.queue_create_folder("Album", "root-real")
        temp_file = queue.queue_create_file("note.txt", temp_folder)
        queue.queue_rename(temp_file, "renamed.txt")
        queue.queue_rename("file-1", "new.png")

        assert is_temp_drive_id(temp_folder)
        assert is_temp_drive_id(temp_file)
        assert db.drive_pending_count() == 4
        cached = {item.file_id: item for item in db.list_drive_items()}
        assert cached[temp_folder].name == "Album"
        assert cached[temp_folder].parent_id == "root-real"
        assert cached[temp_file].name == "renamed.txt"
        assert cached[temp_file].parent_id == temp_folder
        assert cached["file-1"].name == "new.png"

        queue.start()
        queue.set_online(True)
        _wait_for(lambda: db.drive_pending_count() == 0)

        folder_id = service.folders[0][2]
        file_id = service.files[0][2]
        assert service.folders == [("Album", "root-real", folder_id)]
        assert service.files == [("note.txt", folder_id, file_id)]
        assert service.renames == [
            (file_id, "renamed.txt"),
            ("file-1", "new.png"),
        ]
        cached = {item.file_id: item for item in db.list_drive_items()}
        assert all(not is_temp_drive_id(file_id) for file_id in cached)
        assert cached[folder_id].name == "Album"
        assert cached[folder_id].parent_id == "root-real"
        assert cached[file_id].name == "renamed.txt"
        assert cached[file_id].parent_id == folder_id
        assert cached["file-1"].name == "new.png"
    finally:
        queue.stop()
        db.close()


def test_queue_keeps_transient_failures_until_reconnect(tmp_path: Path):
    queue, db, service = _make_queue(tmp_path)
    try:
        temp_folder = queue.queue_create_folder("Album", "root-real")
        service.fail = OSError("network is down")
        queue.start()
        queue.set_online(True)
        time.sleep(0.2)
        assert db.drive_pending_count() == 1
        assert db.get_drive_item(temp_folder) is not None
        assert service.folders == []

        service.fail = None
        _wait_for(lambda: db.drive_pending_count() == 0)
        assert len(service.folders) == 1
        assert db.get_drive_item(temp_folder) is None
        assert db.get_drive_item(service.folders[0][2]) is not None
    finally:
        queue.stop()
        db.close()


def test_queue_rolls_back_optimistic_item_after_permanent_failure(tmp_path: Path):
    queue, db, service = _make_queue(tmp_path, max_attempts=1)
    try:
        temp_id = queue.queue_create_folder("Broken", "root-real")
        service.fail = ValueError("permission denied")
        queue.start()
        queue.set_online(True)
        _wait_for(lambda: db.drive_pending_count() == 0)
        assert db.get_drive_item(temp_id) is None
        assert db.list_drive_items()[0].file_id == "file-1"
    finally:
        queue.stop()
        db.close()


def test_queue_cleans_up_optimistic_item_when_parent_is_missing(tmp_path: Path):
    from googleapiclient.errors import HttpError

    class NotFoundResponse:
        status = 404
        reason = "Not Found"

    queue, db, service = _make_queue(tmp_path)
    try:
        temp_id = queue.queue_create_file("orphan.txt", "missing-parent")
        service.fail = HttpError(NotFoundResponse(), b"parent not found")
        queue.start()
        queue.set_online(True)
        _wait_for(lambda: db.drive_pending_count() == 0)
        assert db.get_drive_item(temp_id) is None
        assert service.files == []
    finally:
        queue.stop()
        db.close()


def test_queue_persists_across_restart_and_replays(tmp_path: Path):
    queue, db, service = _make_queue(tmp_path)
    try:
        temp_folder = queue.queue_create_folder("Persisted", "root-real")
        temp_file = queue.queue_create_file("note.txt", temp_folder)
        # Simulate closing the GUI before connectivity returns.
        db.close()
        queue.stop()
    except Exception:
        raise

    db2 = SyncDatabase(queue.config.database_file)
    service2 = FakeDriveService()
    queue2 = DriveMutationQueue(
        queue.config,
        database=db2,
        service_provider=lambda: service2,
    )
    try:
        # Restored optimistic items are still visible in the cache.
        restored_folder = db2.get_drive_item(temp_folder)
        restored_file = db2.get_drive_item(temp_file)
        assert restored_folder is not None and restored_folder.name == "Persisted"
        assert restored_file is not None and restored_file.parent_id == temp_folder
        assert db2.drive_pending_count() == 2

        queue2.start()
        queue2.set_online(True)
        _wait_for(lambda: db2.drive_pending_count() == 0)
        folder_id = service2.folders[0][2]
        file_id = service2.files[0][2]
        assert db2.get_drive_item(folder_id) is not None
        assert db2.get_drive_item(file_id) is not None
        assert db2.get_drive_item(temp_folder) is None
        assert db2.get_drive_item(temp_file) is None
    finally:
        queue2.stop()
        db2.close()


def _make_transfer_queue(tmp_path: Path, *, max_attempts: int = 5):
    local_dir = tmp_path / "local"
    local_dir.mkdir(exist_ok=True)
    config = load_config(
        env={},
        overrides={
            "local_dir": local_dir,
            "credentials_file": tmp_path / "credentials.json",
            "token_file": tmp_path / "token.json",
            "state_file": tmp_path / "state.json",
            "database_file": tmp_path / "sync.db",
            "max_operation_attempts": max_attempts,
        },
    )
    db = SyncDatabase(config.database_file)
    db.replace_drive_inventory(
        [
            DriveItemRecord(
                "folder-1", "Projects", FOLDER_MIME_TYPE, "root-real"
            ),
            DriveItemRecord(
                "file-1", "existing.png", "image/png", "folder-1", size=10
            ),
            DriveItemRecord(
                "file-2", "move-me.png", "image/png", "folder-1", size=20
            ),
        ],
        "root-real",
        "token-1",
        "2026-12-19T05:00:00Z",
    )
    service = FakeDriveService()
    engine = FakeLocalEngine(local_dir, db)
    queue = DriveMutationQueue(
        config,
        database=db,
        service_provider=lambda: service,
        engine=engine,
    )
    return queue, db, service, engine


def test_queue_local_to_drive_stores_source_and_replays_copy_and_move(tmp_path: Path):
    queue, db, service, engine = _make_transfer_queue(tmp_path)
    local_dir = engine.local_dir
    try:
        album = local_dir / "Album"
        album.mkdir()
        (album / "song.txt").write_text("music")
        single = local_dir / "photo.png"
        single.write_bytes(b"image")
        temp_dest = queue.queue_create_folder("Destination", "root-real")

        # Queue a folder move into a Drive folder that is itself queued
        # offline (temporary ID), and a file copy into the Drive root.
        assert (
            queue.queue_local_to_drive(
                [album], temp_dest, remove_local_sources=True
            )
            == 1
        )
        assert (
            queue.queue_local_to_drive(
                [single], "root-real", remove_local_sources=False
            )
            == 1
        )
        assert db.drive_pending_count() == 3
        assert album.exists() and single.exists()
        assert service.sent_to_drive == []
        assert engine.barrier_values[-1] is True

        pending = db.drive_pending_operations()
        move_payload = pending[1].payload
        assert move_payload["relative_path"] == "Album"
        assert move_payload["root"] == str(local_dir.resolve())
        assert move_payload["destination_folder_id"] == temp_dest
        assert move_payload["remove_local_sources"] is True

        queue.start()
        queue.set_online(True)
        _wait_for(lambda: db.drive_pending_count() == 0)
        _wait_for(lambda: engine.barrier_values[-1] is False)

        real_destination = service.folders[0][2]
        assert service.sent_to_drive[0][0] == album.resolve()
        assert service.sent_to_drive[0][1] == real_destination
        assert service.sent_to_drive[1][0] == single.resolve()
        assert service.sent_to_drive[1][1] == "root-real"
        # Move removes the local source and its sync mapping; copy keeps it.
        assert not album.exists()
        assert single.exists()
        assert "Album" in engine.forgotten
        assert "photo.png" in engine.cancelled
        assert db.get_remote_item("Album") is None
        copied = db.get_remote_item("photo.png")
        assert copied is not None
        assert copied.name == "photo.png"
        assert engine.rescans >= 1
    finally:
        queue.stop()
        db.close()


def test_queue_drive_to_local_stores_origin_and_replays_copy_and_move(tmp_path: Path):
    queue, db, service, engine = _make_transfer_queue(tmp_path)
    local_dir = engine.local_dir
    downloads = local_dir / "Downloads"
    downloads.mkdir()
    try:
        assert (
            queue.queue_drive_to_local(
                [
                    {
                        "file_id": "file-1",
                        "name": "existing.png",
                        "is_folder": False,
                        "mime_type": "image/png",
                    }
                ],
                downloads,
                remove_drive_sources=False,
            )
            == 1
        )
        assert (
            queue.queue_drive_to_local(
                [
                    {
                        "file_id": "file-2",
                        "name": "move-me.png",
                        "is_folder": False,
                        "mime_type": "image/png",
                    }
                ],
                downloads,
                remove_drive_sources=True,
            )
            == 1
        )
        assert db.drive_pending_count() == 2
        assert service.received == [] and service.deleted == []
        assert not (downloads / "existing.png").exists()
        payloads = [op.payload for op in db.drive_pending_operations()]
        assert payloads[0]["destination_relative"] == "Downloads"
        assert payloads[0]["item"]["file_id"] == "file-1"
        assert payloads[0]["item"]["parent_id"] == "folder-1"
        assert payloads[0]["remove_drive_sources"] is False
        assert payloads[1]["remove_drive_sources"] is True
        assert engine.barrier_values[-1] is True

        queue.start()
        queue.set_online(True)
        _wait_for(lambda: db.drive_pending_count() == 0)
        _wait_for(lambda: engine.barrier_values[-1] is False)

        assert [(item[0], item[3]) for item in service.received] == [
            ("file-1", downloads.resolve()),
            ("file-2", downloads.resolve()),
        ]
        assert (downloads / "existing.png").read_bytes() == b"downloaded"
        assert (downloads / "move-me.png").read_bytes() == b"downloaded"
        assert service.deleted == ["file-2"]
        # Copy keeps the Drive source cached; move removes it from the cache.
        assert db.get_drive_item("file-1") is not None
        assert db.get_drive_item("file-2") is None
        copied_mapping = db.get_remote_item("Downloads/existing.png")
        assert copied_mapping is not None and copied_mapping.file_id == "file-1"
        assert db.get_remote_item("Downloads/move-me.png") is None
        assert "Downloads/existing.png" in engine.cancelled
        assert "Downloads/move-me.png" in engine.cancelled
    finally:
        queue.stop()
        db.close()


def test_queue_failed_local_to_drive_keeps_source_and_releases_barrier(tmp_path: Path):
    queue, db, service, engine = _make_transfer_queue(tmp_path, max_attempts=1)
    local_dir = engine.local_dir
    try:
        source = local_dir / "keep.txt"
        source.write_text("keep me")
        assert (
            queue.queue_local_to_drive(
                [source], "root-real", remove_local_sources=True
            )
            == 1
        )
        service.fail = ValueError("permission denied")
        queue.start()
        queue.set_online(True)
        _wait_for(lambda: db.drive_pending_count() == 0)
        _wait_for(lambda: engine.barrier_values[-1] is False)
        assert source.exists()
        assert source.read_text() == "keep me"
        assert engine.rescans >= 1
        assert service.sent_to_drive == []
    finally:
        queue.stop()
        db.close()


def test_queued_transfers_persist_across_restart_and_replay(tmp_path: Path):
    queue, db, service, engine = _make_transfer_queue(tmp_path)
    local_dir = engine.local_dir
    config = queue.config
    downloads = local_dir / "Downloads"
    downloads.mkdir()
    song = local_dir / "song.txt"
    song.write_text("lyrics")
    try:
        temp_dest = queue.queue_create_folder("Destination", "root-real")
        assert (
            queue.queue_local_to_drive(
                [song], temp_dest, remove_local_sources=True
            )
            == 1
        )
        assert (
            queue.queue_drive_to_local(
                [
                    {
                        "file_id": "file-2",
                        "name": "move-me.png",
                        "is_folder": False,
                        "mime_type": "image/png",
                    }
                ],
                downloads,
                remove_drive_sources=True,
            )
            == 1
        )
        assert db.drive_pending_count() == 3
        assert service.sent_to_drive == [] and service.received == []
    finally:
        queue.stop()
        db.close()

    # Reopen the same database and queue as a fresh application instance.
    restarted_db = SyncDatabase(config.database_file)
    restarted_service = FakeDriveService()
    restarted_engine = FakeLocalEngine(local_dir, restarted_db)
    restarted = DriveMutationQueue(
        config,
        database=restarted_db,
        service_provider=lambda: restarted_service,
        engine=restarted_engine,
    )
    try:
        operations = restarted_db.drive_pending_operations()
        assert [op.operation for op in operations] == [
            "drive_create_folder",
            "drive_local_to_drive",
            "drive_drive_to_local",
        ]
        local_payload = operations[1].payload
        assert local_payload["root"] == str(local_dir.resolve())
        assert local_payload["relative_path"] == "song.txt"
        assert local_payload["destination_folder_id"] == operations[0].payload[
            "temp_id"
        ]
        assert local_payload["remove_local_sources"] is True
        drive_payload = operations[2].payload
        assert drive_payload["destination_relative"] == "Downloads"
        assert drive_payload["item"] == {
            "file_id": "file-2",
            "name": "move-me.png",
            "is_folder": False,
            "mime_type": "image/png",
            "parent_id": "folder-1",
        }
        assert drive_payload["remove_drive_sources"] is True
        assert song.exists() and not (downloads / "move-me.png").exists()

        restarted.start()
        assert restarted_engine.barrier_values[-1] is True
        restarted.set_online(True)
        _wait_for(lambda: restarted_db.drive_pending_count() == 0)
        _wait_for(lambda: restarted_engine.barrier_values[-1] is False)

        real_destination = restarted_service.folders[0][2]
        assert restarted_service.sent_to_drive[0][0] == song.resolve()
        assert restarted_service.sent_to_drive[0][1] == real_destination
        assert not song.exists()
        assert restarted_db.get_remote_item("song.txt") is None
        assert (
            restarted_service.received[0][0],
            restarted_service.received[0][3],
        ) == ("file-2", downloads.resolve())
        assert (downloads / "move-me.png").read_bytes() == b"downloaded"
        assert restarted_service.deleted == ["file-2"]
        assert restarted_db.get_drive_item("file-2") is None
        assert restarted_db.get_remote_item("Downloads/move-me.png") is None
        assert "Downloads/move-me.png" in restarted_engine.cancelled
    finally:
        restarted.stop()
        restarted_db.close()
