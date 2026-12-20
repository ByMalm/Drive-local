"""Full Google Drive metadata monitoring with a persistent offline snapshot.

Only file and folder metadata is cached in SQLite (names, types, parents, sizes,
dates and links); file contents are never downloaded. The monitor builds a
complete snapshot once, then keeps it current with the Drive Changes API.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Any, Callable

from googleapiclient.errors import HttpError

from .auth import load_credentials
from .config import Config
from .database import DriveInventoryMeta, DriveItemRecord, SyncDatabase
from .drive import DriveClient

logger = logging.getLogger(__name__)

_TOKEN_SETTING = "drive_changes_token"


@dataclass(frozen=True)
class DriveMonitorStatus:
    online: bool | None = None
    syncing: bool = False
    message: str = ""
    initialized: bool = False
    item_count: int = 0
    last_sync: str | None = None


def _http_status(exc: HttpError) -> int | None:
    try:
        return int(getattr(exc.resp, "status", None))
    except (TypeError, ValueError):
        return None


def _utc_now() -> str:
    return (
        datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _parse_size(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def normalize_drive_item(metadata: dict[str, Any]) -> DriveItemRecord | None:
    """Convert a Drive API file resource into a cache record."""
    file_id = metadata.get("id")
    if not file_id:
        return None
    parents = metadata.get("parents") or []
    parent_id = str(parents[0]) if parents else None
    return DriveItemRecord(
        file_id=str(file_id),
        name=str(metadata.get("name") or "(unnamed)"),
        mime_type=str(metadata.get("mimeType") or "application/octet-stream"),
        parent_id=parent_id,
        size=_parse_size(metadata.get("size")),
        modified_time=metadata.get("modifiedTime"),
        web_view_link=metadata.get("webViewLink"),
        md5=metadata.get("md5Checksum"),
    )


class DriveMonitor:
    """Keeps a complete, offline-readable snapshot of the user's Google Drive."""

    def __init__(
        self,
        config: Config,
        *,
        database: SyncDatabase | None = None,
        credentials_loader: Callable[[Config], Any] = load_credentials,
        client_factory: Callable[[Any], DriveClient] = DriveClient.from_credentials,
    ) -> None:
        self.config = config
        self._owns_database = database is None
        self.db = database or SyncDatabase(config.database_file)
        self._credentials_loader = credentials_loader
        self._client_factory = client_factory
        self._client: DriveClient | None = None

        self._state_lock = threading.RLock()
        self._sync_lock = threading.Lock()
        self._online: bool | None = None
        self._sync_requested = True
        self._force_full_requested = False
        self._request_min_interval = 0.0
        self._last_sync_monotonic = 0.0
        self._status = DriveMonitorStatus(message="Waiting for connection...")

        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._started = False

    # ------------------------------ public API ------------------------------

    def status(self) -> DriveMonitorStatus:
        meta: DriveInventoryMeta = self.db.drive_inventory_meta()
        with self._state_lock:
            online = self._online
            status = replace(
                self._status,
                online=online,
                initialized=meta.initialized,
                item_count=meta.count,
                last_sync=meta.synced_at,
            )
        if online is False:
            status = replace(status, message="Offline - showing cached Drive snapshot")
        return status

    def start(self) -> None:
        if self._started:
            return
        self._started = True
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run, name="drive-monitor", daemon=True
        )
        self._thread.start()

    def stop(self, timeout: float = 3.0) -> None:
        if not self._started:
            return
        self._started = False
        self._stop_event.set()
        self._wake_event.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=timeout)

    def close(self) -> None:
        self.stop()
        if self._owns_database:
            self.db.close()

    def set_online(self, online: bool) -> None:
        with self._state_lock:
            previous = self._online
            self._online = online
            if online and previous is not True:
                self._sync_requested = True
                self._force_full_requested = False
                self._request_min_interval = 0.0
        self._wake_event.set()

    def request_sync(self, *, force_full: bool = False, min_interval: float = 0.0) -> None:
        """Ask the worker to refresh the Drive inventory as soon as possible."""
        with self._state_lock:
            self._sync_requested = True
            if force_full:
                self._force_full_requested = True
            self._request_min_interval = max(self._request_min_interval, min_interval)
        self._wake_event.set()

    def sync_once(self, *, force_full: bool = False) -> bool:
        """Synchronize the cached inventory synchronously (used by the worker/tests)."""
        with self._sync_lock:
            self._set_status(syncing=True, message="Updating Google Drive inventory...")
            try:
                self._sync_inventory(force_full=force_full)
            except Exception as exc:
                logger.warning("Google Drive inventory sync failed: %s", exc)
                self._set_status(syncing=False, message=f"Drive monitor error: {exc}")
                return False
            self._set_status(syncing=False, message="Google Drive inventory updated")
            return True

    # ------------------------------ internals ------------------------------

    def _set_status(self, **changes: Any) -> None:
        with self._state_lock:
            self._status = replace(self._status, **changes)

    def _ensure_client(self) -> DriveClient:
        if self._client is None:
            credentials = self._credentials_loader(self.config)
            self._client = self._client_factory(credentials)
        return self._client

    def _sync_inventory(self, *, force_full: bool) -> None:
        client = self._ensure_client()
        token = None if force_full else self.db.get_setting(_TOKEN_SETTING)
        meta = self.db.drive_inventory_meta()
        if force_full or not meta.initialized or not token:
            start_token = client.get_changes_start_token()
            root_id = client.get_root_folder_id()
            raw_items = client.list_all_items()
            unique: dict[str, DriveItemRecord] = {}
            for metadata in raw_items:
                if metadata.get("trashed"):
                    continue
                record = normalize_drive_item(metadata)
                if record is not None and record.file_id != root_id:
                    unique[record.file_id] = record
            self.db.replace_drive_inventory(
                list(unique.values()), root_id, start_token, _utc_now()
            )
            logger.info("Cached %d Google Drive item(s).", len(unique))
            token = start_token

        assert token is not None
        try:
            changes, new_token = client.list_changes(token)
        except HttpError as exc:
            if _http_status(exc) == 410 and not force_full:
                logger.info("Drive changes cursor expired; rebuilding full inventory.")
                self._sync_inventory(force_full=True)
                return
            raise

        upserts: list[DriveItemRecord] = []
        removed: list[str] = []
        for change in changes:
            file_metadata = change.get("file") or {}
            file_id = change.get("fileId") or file_metadata.get("id")
            if not file_id:
                continue
            if change.get("removed") or file_metadata.get("trashed"):
                removed.append(str(file_id))
                continue
            record = normalize_drive_item(file_metadata)
            if record is not None:
                upserts.append(record)

        now = _utc_now()
        if upserts or removed:
            self.db.apply_drive_changes(upserts, removed, new_token, now)
            logger.info(
                "Applied %d Drive change(s): %d upsert(s), %d removal(s).",
                len(changes),
                len(upserts),
                len(removed),
            )
        else:
            self.db.set_drive_inventory_cursor(new_token, now)

    def _run(self) -> None:
        next_sync = 0.0
        while not self._stop_event.is_set():
            with self._state_lock:
                online = self._online
            if online is not True:
                self._wake_event.wait(timeout=0.5)
                self._wake_event.clear()
                continue

            now = time.monotonic()
            with self._state_lock:
                requested = self._sync_requested
                force_full = self._force_full_requested
                min_interval = self._request_min_interval

            if not requested and now < next_sync:
                self._wake_event.wait(timeout=min(next_sync - now, 0.5))
                self._wake_event.clear()
                continue

            if requested and min_interval > 0 and self._last_sync_monotonic:
                elapsed = now - self._last_sync_monotonic
                if elapsed < min_interval:
                    self._wake_event.wait(timeout=min(min_interval - elapsed, 0.5))
                    self._wake_event.clear()
                    continue

            with self._state_lock:
                if self._online is not True:
                    continue
                self._sync_requested = False
                self._force_full_requested = False
                self._request_min_interval = 0.0

            succeeded = self.sync_once(force_full=force_full)
            self._last_sync_monotonic = time.monotonic()
            if succeeded:
                next_sync = self._last_sync_monotonic + self.config.drive_monitor_interval
            else:
                next_sync = self._last_sync_monotonic + min(
                    5.0, self.config.drive_monitor_interval
                )
            self._wake_event.clear()
