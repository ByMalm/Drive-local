"""SQLite persistence for the offline operation queue and synced item mappings."""

from __future__ import annotations

import json
import sqlite3
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence

ITEM_FILE = "file"
ITEM_FOLDER = "folder"


@dataclass(frozen=True)
class PendingOperation:
    id: int
    operation: str
    payload: dict[str, Any]
    attempts: int
    created_at: str


@dataclass(frozen=True)
class RemoteItem:
    """A Drive file/folder mapped to a local path relative to the synced root."""

    relative_path: str
    file_id: str
    item_type: str
    name: str
    md5: str | None = None
    local_present: bool = True


@dataclass(frozen=True)
class DriveItemRecord:
    """Metadata of any item in the user's Google Drive (cached, never downloaded)."""

    file_id: str
    name: str
    mime_type: str
    parent_id: str | None = None
    size: int | None = None
    modified_time: str | None = None
    web_view_link: str | None = None
    md5: str | None = None


@dataclass(frozen=True)
class DriveInventoryMeta:
    count: int
    initialized: bool
    synced_at: str | None
    revision: int
    root_id: str | None


class SyncDatabase:
    """Thread-safe SQLite store shared by the engine and the user interface."""

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self._lock = threading.RLock()
        self._connection = sqlite3.connect(str(path), check_same_thread=False)
        self._connection.row_factory = sqlite3.Row
        with self._lock:
            self._connection.execute("PRAGMA journal_mode=WAL")
            self._create_schema()

    def _create_schema(self) -> None:
        self._connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS pending_operations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                operation TEXT NOT NULL,
                payload TEXT NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0,
                last_error TEXT,
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            );
            CREATE TABLE IF NOT EXISTS remote_items (
                relative_path TEXT PRIMARY KEY,
                file_id TEXT NOT NULL,
                item_type TEXT NOT NULL,
                name TEXT NOT NULL,
                md5 TEXT,
                local_present INTEGER NOT NULL DEFAULT 1
            );
            CREATE TABLE IF NOT EXISTS app_settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS drive_items (
                file_id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                mime_type TEXT NOT NULL,
                parent_id TEXT,
                size INTEGER,
                modified_time TEXT,
                web_view_link TEXT,
                md5 TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_drive_items_parent
                ON drive_items(parent_id);
            """
        )
        self._connection.commit()

    def close(self) -> None:
        with self._lock:
            self._connection.close()

    # ----------------------------- settings -----------------------------

    def get_setting(self, key: str, default: str | None = None) -> str | None:
        with self._lock:
            row = self._connection.execute(
                "SELECT value FROM app_settings WHERE key = ?", (key,)
            ).fetchone()
        return str(row["value"]) if row is not None else default

    def set_setting(self, key: str, value: str) -> None:
        with self._lock:
            self._connection.execute(
                "INSERT INTO app_settings (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )
            self._connection.commit()

    # ------------------------- Drive-wide inventory -------------------------

    _SETTING_INVENTORY_TOKEN = "drive_changes_token"
    _SETTING_INVENTORY_SYNCED = "drive_inventory_synced_at"
    _SETTING_INVENTORY_ROOT = "drive_inventory_root_id"
    _SETTING_INVENTORY_REVISION = "drive_inventory_revision"

    def _set_setting_locked(self, key: str, value: str) -> None:
        self._connection.execute(
            "INSERT INTO app_settings (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )

    def _bump_inventory_revision_locked(self) -> None:
        row = self._connection.execute(
            "SELECT value FROM app_settings WHERE key = ?",
            (self._SETTING_INVENTORY_REVISION,),
        ).fetchone()
        current = int(row["value"]) if row is not None else 0
        self._set_setting_locked(self._SETTING_INVENTORY_REVISION, str(current + 1))

    @staticmethod
    def _insert_drive_item(connection: sqlite3.Connection, item: DriveItemRecord) -> None:
        connection.execute(
            "INSERT INTO drive_items "
            "(file_id, name, mime_type, parent_id, size, modified_time, "
            "web_view_link, md5) VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(file_id) DO UPDATE SET "
            "name = excluded.name, mime_type = excluded.mime_type, "
            "parent_id = excluded.parent_id, size = excluded.size, "
            "modified_time = excluded.modified_time, "
            "web_view_link = excluded.web_view_link, md5 = excluded.md5",
            (
                item.file_id,
                item.name,
                item.mime_type,
                item.parent_id,
                item.size,
                item.modified_time,
                item.web_view_link,
                item.md5,
            ),
        )

    def _delete_drive_subtree_locked(self, file_id: str) -> None:
        pending = [file_id]
        seen: set[str] = set()
        while pending:
            current = pending.pop()
            if current in seen:
                continue
            seen.add(current)
            rows = self._connection.execute(
                "SELECT file_id FROM drive_items WHERE parent_id = ?", (current,)
            ).fetchall()
            pending.extend(str(row["file_id"]) for row in rows)
            self._connection.execute(
                "DELETE FROM drive_items WHERE file_id = ?", (current,)
            )

    def replace_drive_inventory(
        self,
        items: Sequence[DriveItemRecord],
        root_id: str | None,
        changes_token: str,
        synced_at: str,
    ) -> None:
        """Replace the cached Drive-wide snapshot atomically."""
        with self._lock:
            self._connection.execute("DELETE FROM drive_items")
            for item in items:
                self._insert_drive_item(self._connection, item)
            self._set_setting_locked(
                self._SETTING_INVENTORY_ROOT, root_id or "root"
            )
            self._set_setting_locked(self._SETTING_INVENTORY_TOKEN, changes_token)
            self._set_setting_locked(self._SETTING_INVENTORY_SYNCED, synced_at)
            self._bump_inventory_revision_locked()
            self._connection.commit()

    def apply_drive_changes(
        self,
        upserts: Sequence[DriveItemRecord],
        removed_file_ids: Sequence[str],
        changes_token: str,
        synced_at: str,
    ) -> None:
        """Apply incremental Drive changes to the cached snapshot."""
        with self._lock:
            for file_id in removed_file_ids:
                self._delete_drive_subtree_locked(str(file_id))
            for item in upserts:
                self._insert_drive_item(self._connection, item)
            self._set_setting_locked(self._SETTING_INVENTORY_TOKEN, changes_token)
            self._set_setting_locked(self._SETTING_INVENTORY_SYNCED, synced_at)
            if upserts or removed_file_ids:
                self._bump_inventory_revision_locked()
            self._connection.commit()

    def set_drive_inventory_cursor(
        self, changes_token: str, synced_at: str
    ) -> None:
        """Store a new Drive changes cursor after a poll with no changes."""
        with self._lock:
            self._set_setting_locked(self._SETTING_INVENTORY_TOKEN, changes_token)
            self._set_setting_locked(self._SETTING_INVENTORY_SYNCED, synced_at)
            self._connection.commit()

    def list_drive_items(self) -> list[DriveItemRecord]:
        with self._lock:
            rows = self._connection.execute(
                "SELECT file_id, name, mime_type, parent_id, size, "
                "modified_time, web_view_link, md5 FROM drive_items "
                "ORDER BY name COLLATE NOCASE"
            ).fetchall()
        return [
            DriveItemRecord(
                file_id=str(row["file_id"]),
                name=str(row["name"]),
                mime_type=str(row["mime_type"]),
                parent_id=row["parent_id"],
                size=int(row["size"]) if row["size"] is not None else None,
                modified_time=row["modified_time"],
                web_view_link=row["web_view_link"],
                md5=row["md5"],
            )
            for row in rows
        ]

    def drive_inventory_meta(self) -> DriveInventoryMeta:
        with self._lock:
            row = self._connection.execute(
                "SELECT COUNT(*) AS total FROM drive_items"
            ).fetchone()
            settings = {
                str(item["key"]): str(item["value"])
                for item in self._connection.execute(
                    "SELECT key, value FROM app_settings WHERE key IN (?, ?, ?, ?)",
                    (
                        self._SETTING_INVENTORY_TOKEN,
                        self._SETTING_INVENTORY_SYNCED,
                        self._SETTING_INVENTORY_ROOT,
                        self._SETTING_INVENTORY_REVISION,
                    ),
                ).fetchall()
            }
        synced_at = settings.get(self._SETTING_INVENTORY_SYNCED)
        return DriveInventoryMeta(
            count=int(row["total"]) if row is not None else 0,
            initialized=synced_at is not None,
            synced_at=synced_at,
            revision=int(settings.get(self._SETTING_INVENTORY_REVISION, "0")),
            root_id=settings.get(self._SETTING_INVENTORY_ROOT),
        )

    def reset_workspace(self) -> None:
        """Forget pending operations and Drive mappings (used when changing local folder)."""
        with self._lock:
            self._connection.execute("DELETE FROM pending_operations")
            self._connection.execute("DELETE FROM remote_items")
            self._connection.execute("DELETE FROM app_settings WHERE key = 'bootstrapped'")
            self._connection.commit()

    # ------------------------- pending operations -------------------------

    def enqueue(self, operation: str, payload: Mapping[str, Any]) -> int:
        with self._lock:
            cursor = self._connection.execute(
                "INSERT INTO pending_operations (operation, payload) VALUES (?, ?)",
                (operation, json.dumps(payload)),
            )
            self._connection.commit()
            return int(cursor.lastrowid)

    def pending_operations(self) -> list[PendingOperation]:
        with self._lock:
            rows = self._connection.execute(
                "SELECT id, operation, payload, attempts, created_at "
                "FROM pending_operations ORDER BY id"
            ).fetchall()
        return [
            PendingOperation(
                id=int(row["id"]),
                operation=str(row["operation"]),
                payload=json.loads(row["payload"]),
                attempts=int(row["attempts"]),
                created_at=str(row["created_at"]),
            )
            for row in rows
        ]

    def pending_count(self) -> int:
        with self._lock:
            row = self._connection.execute(
                "SELECT COUNT(*) AS total FROM pending_operations"
            ).fetchone()
        return int(row["total"]) if row is not None else 0

    def delete_operation(self, operation_id: int) -> None:
        with self._lock:
            self._connection.execute(
                "DELETE FROM pending_operations WHERE id = ?", (operation_id,)
            )
            self._connection.commit()

    def delete_operations(self, operation_ids: list[int]) -> None:
        if not operation_ids:
            return
        placeholders = ",".join("?" for _ in operation_ids)
        with self._lock:
            self._connection.execute(
                f"DELETE FROM pending_operations WHERE id IN ({placeholders})",
                operation_ids,
            )
            self._connection.commit()

    def bump_attempt(self, operation_id: int, error: str) -> int:
        with self._lock:
            self._connection.execute(
                "UPDATE pending_operations SET attempts = attempts + 1, last_error = ? "
                "WHERE id = ?",
                (error[:2000], operation_id),
            )
            self._connection.commit()
            row = self._connection.execute(
                "SELECT attempts FROM pending_operations WHERE id = ?", (operation_id,)
            ).fetchone()
        return int(row["attempts"]) if row is not None else 0

    # ----------------------------- remote items -----------------------------

    def get_remote_item(self, relative_path: str) -> RemoteItem | None:
        with self._lock:
            row = self._connection.execute(
                "SELECT * FROM remote_items WHERE relative_path = ?", (relative_path,)
            ).fetchone()
        return self._row_to_item(row) if row is not None else None

    def get_remote_item_by_file_id(self, file_id: str) -> RemoteItem | None:
        with self._lock:
            row = self._connection.execute(
                "SELECT * FROM remote_items WHERE file_id = ?", (file_id,)
            ).fetchone()
        return self._row_to_item(row) if row is not None else None

    def list_remote_items(self) -> list[RemoteItem]:
        with self._lock:
            rows = self._connection.execute(
                "SELECT * FROM remote_items ORDER BY relative_path"
            ).fetchall()
        return [self._row_to_item(row) for row in rows]

    def upsert_remote_item(self, item: RemoteItem) -> None:
        with self._lock:
            self._connection.execute(
                "INSERT INTO remote_items "
                "(relative_path, file_id, item_type, name, md5, local_present) "
                "VALUES (?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(relative_path) DO UPDATE SET "
                "file_id = excluded.file_id, item_type = excluded.item_type, "
                "name = excluded.name, md5 = excluded.md5, "
                "local_present = excluded.local_present",
                (
                    item.relative_path,
                    item.file_id,
                    item.item_type,
                    item.name,
                    item.md5,
                    int(item.local_present),
                ),
            )
            self._connection.commit()

    def delete_remote_item(self, relative_path: str) -> None:
        with self._lock:
            self._connection.execute(
                "DELETE FROM remote_items WHERE relative_path = ?", (relative_path,)
            )
            self._connection.commit()

    def delete_remote_prefix(self, relative_path: str) -> None:
        """Delete an item mapping and all descendant mappings."""
        prefix = relative_path + "/"
        with self._lock:
            rows = self._connection.execute(
                "SELECT relative_path FROM remote_items"
            ).fetchall()
            doomed = [
                row["relative_path"]
                for row in rows
                if row["relative_path"] == relative_path
                or str(row["relative_path"]).startswith(prefix)
            ]
            for path in doomed:
                self._connection.execute(
                    "DELETE FROM remote_items WHERE relative_path = ?", (path,)
                )
            self._connection.commit()

    def rewrite_prefix(
        self,
        source: str,
        target: str,
        *,
        new_name: str | None = None,
    ) -> None:
        """Move all mappings under ``source`` to ``target`` after a local move/rename."""
        source_prefix = source + "/"
        with self._lock:
            items = self.list_remote_items()
            moved: list[RemoteItem] = []
            for item in items:
                if item.relative_path == source:
                    moved.append(
                        RemoteItem(
                            relative_path=target,
                            file_id=item.file_id,
                            item_type=item.item_type,
                            name=new_name or item.name,
                            md5=item.md5,
                            local_present=item.local_present,
                        )
                    )
                elif item.relative_path.startswith(source_prefix):
                    new_path = target + item.relative_path[len(source):]
                    moved.append(
                        RemoteItem(
                            relative_path=new_path,
                            file_id=item.file_id,
                            item_type=item.item_type,
                            name=item.name,
                            md5=item.md5,
                            local_present=item.local_present,
                        )
                    )
            for item in moved:
                old_candidates = [
                    existing.relative_path
                    for existing in items
                    if existing.file_id == item.file_id
                ]
                for old_path in old_candidates:
                    self._connection.execute(
                        "DELETE FROM remote_items WHERE relative_path = ?", (old_path,)
                    )
                self._connection.execute(
                    "DELETE FROM remote_items WHERE relative_path = ?",
                    (item.relative_path,),
                )
                self._connection.execute(
                    "INSERT INTO remote_items "
                    "(relative_path, file_id, item_type, name, md5, local_present) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        item.relative_path,
                        item.file_id,
                        item.item_type,
                        item.name,
                        item.md5,
                        int(item.local_present),
                    ),
                )
            self._connection.commit()

    def rewrite_pending_prefix(self, source: str, target: str) -> None:
        """Rewrite queued operation payload paths after a local move/rename."""
        source_prefix = source + "/"

        def remap(value: Any) -> Any:
            if isinstance(value, str):
                if value == source:
                    return target
                if value.startswith(source_prefix):
                    return target + value[len(source):]
            return value

        with self._lock:
            rows = self._connection.execute(
                "SELECT id, payload FROM pending_operations"
            ).fetchall()
            for row in rows:
                payload = json.loads(row["payload"])
                if not isinstance(payload, dict):
                    continue
                updated = {
                    key: remap(value)
                    for key, value in payload.items()
                    if key in ("path", "source", "target")
                }
                if updated == {key: payload[key] for key in updated}:
                    continue
                merged = dict(payload)
                merged.update(updated)
                self._connection.execute(
                    "UPDATE pending_operations SET payload = ? WHERE id = ?",
                    (json.dumps(merged), int(row["id"])),
                )
            self._connection.commit()

    def set_local_present(self, relative_path: str, present: bool) -> None:
        with self._lock:
            self._connection.execute(
                "UPDATE remote_items SET local_present = ? WHERE relative_path = ?",
                (int(present), relative_path),
            )
            self._connection.commit()

    @staticmethod
    def _row_to_item(row: sqlite3.Row) -> RemoteItem:
        return RemoteItem(
            relative_path=str(row["relative_path"]),
            file_id=str(row["file_id"]),
            item_type=str(row["item_type"]),
            name=str(row["name"]),
            md5=row["md5"],
            local_present=bool(row["local_present"]),
        )
