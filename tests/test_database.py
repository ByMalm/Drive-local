from pathlib import Path

from wallpapers_drive.database import ITEM_FILE, ITEM_FOLDER, RemoteItem, SyncDatabase


def test_queue_round_trip_and_attempts(tmp_path: Path):
    db = SyncDatabase(tmp_path / "sync.db")
    first = db.enqueue("upload_file", {"path": "a.txt", "wait": True})
    second = db.enqueue("delete_item", {"path": "b.txt"})

    pending = db.pending_operations()
    assert [op.id for op in pending] == [first, second]
    assert pending[0].payload == {"path": "a.txt", "wait": True}
    assert db.pending_count() == 2

    assert db.bump_attempt(first, "boom") == 1
    assert db.bump_attempt(first, "boom again") == 2
    db.delete_operation(first)
    remaining = db.pending_operations()
    assert len(remaining) == 1
    assert remaining[0].id == second
    assert remaining[0].attempts == 0
    db.close()


def test_remote_item_prefix_rewrite_and_delete(tmp_path: Path):
    db = SyncDatabase(tmp_path / "sync.db")
    folder = RemoteItem("docs", "id-docs", ITEM_FOLDER, "docs")
    file_a = RemoteItem("docs/a.txt", "id-a", ITEM_FILE, "a.txt", "aaa")
    file_b = RemoteItem("docs/sub/b.txt", "id-b", ITEM_FILE, "b.txt", "bbb")
    other = RemoteItem("other.txt", "id-o", ITEM_FILE, "other.txt", "ooo")
    for item in (folder, file_a, file_b, other):
        db.upsert_remote_item(item)

    db.rewrite_prefix("docs", "archive/old", new_name="old")
    assert db.get_remote_item("docs") is None
    assert db.get_remote_item("docs/a.txt") is None
    moved = db.get_remote_item("archive/old")
    assert moved is not None and moved.file_id == "id-docs" and moved.name == "old"
    assert db.get_remote_item("archive/old/a.txt").file_id == "id-a"
    assert db.get_remote_item("archive/old/sub/b.txt").file_id == "id-b"
    assert db.get_remote_item("other.txt") is not None

    db.delete_remote_prefix("archive/old")
    assert db.get_remote_item("archive/old") is None
    assert db.get_remote_item("archive/old/a.txt") is None
    assert db.get_remote_item("archive/old/sub/b.txt") is None
    assert db.get_remote_item("other.txt") is not None
    db.close()


def test_reset_workspace_clears_queue_and_mappings_but_keeps_folder(tmp_path: Path):
    db = SyncDatabase(tmp_path / "sync.db")
    db.set_setting("local_dir", "/tmp/wallpapers")
    db.set_setting("bootstrapped", "root-id")
    db.enqueue("create_folder", {"path": "docs"})
    db.upsert_remote_item(RemoteItem("a.txt", "id-a", ITEM_FILE, "a.txt", "aaa"))

    db.reset_workspace()

    assert db.pending_count() == 0
    assert db.list_remote_items() == []
    assert db.get_setting("bootstrapped") is None
    assert db.get_setting("local_dir") == "/tmp/wallpapers"
    db.close()


def test_queue_revision_tracks_every_queue_mutation(tmp_path: Path):
    db = SyncDatabase(tmp_path / "sync.db")
    try:
        revisions = [db.queue_revision()]
        first = db.enqueue("upload_file", {"path": "docs/a.txt"})
        revisions.append(db.queue_revision())
        second = db.enqueue("upload_file", {"path": "docs/b.txt"})
        revisions.append(db.queue_revision())
        db.bump_attempt(first, "boom")
        revisions.append(db.queue_revision())
        db.rewrite_pending_prefix("docs", "archive")
        revisions.append(db.queue_revision())
        db.delete_operation(first)
        revisions.append(db.queue_revision())
        db.delete_operations([second])
        revisions.append(db.queue_revision())
        db.enqueue("create_folder", {"path": "docs"})
        revisions.append(db.queue_revision())
        db.reset_workspace()
        revisions.append(db.queue_revision())
        assert len(revisions) == len(set(revisions))
        assert db.pending_count() == 0
    finally:
        db.close()
