"""Offline-first local folder <-> Google Drive synchronization engine.

The local folder is the source of truth. Filesystem operations (create folder,
create/modify file, delete, rename, move) are recorded as persistent operations
in SQLite. When the network is available they are replayed against Google Drive;
if the connection drops, operations stay queued and are retried automatically.
"""

from __future__ import annotations

import logging
import mimetypes
import os
import threading
import time
from collections import deque
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable

from google.auth.exceptions import TransportError
from googleapiclient.errors import HttpError
from watchdog.events import FileSystemEventHandler
from watchdog.observers import Observer

from .auth import load_credentials
from .config import Config
from .connectivity import ConnectivityMonitor
from .database import ITEM_FILE, ITEM_FOLDER, PendingOperation, RemoteItem, SyncDatabase
from .drive import FOLDER_MIME_TYPE, DriveClient, resolve_target_folder
from .errors import AuthenticationError, NetworkUnavailableError
from .files import compute_md5
from .stability import wait_until_stable
from .state import StateStore

logger = logging.getLogger(__name__)

OP_CREATE_FOLDER = "create_folder"
OP_UPLOAD_FILE = "upload_file"
OP_MOVE_ITEM = "move_item"
OP_DELETE_ITEM = "delete_item"

SETTING_LOCAL_DIR = "local_dir"
SETTING_BOOTSTRAPPED = "bootstrapped"
SETTING_ONLINE_MODE = "online_mode"

_TRANSIENT_HTTP_STATUS = {408, 429, 500, 502, 503, 504}


@dataclass(frozen=True)
class EngineStatus:
    online: bool | None = None
    online_mode: bool = True
    ready: bool = False
    syncing: bool = False
    pending: int = 0
    message: str = ""
    local_dir: Path | None = None


class _RetryLater(Exception):
    """Internal signal: the current operation should be retried shortly."""


def _dirname(relative_path: str) -> str:
    return relative_path.rsplit("/", 1)[0] if "/" in relative_path else ""


def _basename(relative_path: str) -> str:
    return relative_path.rsplit("/", 1)[-1]


def _http_status(exc: HttpError) -> int | None:
    try:
        return int(getattr(exc.resp, "status", None))
    except (TypeError, ValueError):
        return None


def _is_transient_error(exc: BaseException) -> bool:
    if isinstance(exc, (OSError, TimeoutError, ConnectionError, TransportError)):
        return True
    if isinstance(exc, HttpError):
        return _http_status(exc) in _TRANSIENT_HTTP_STATUS
    return False


class _LocalEventHandler(FileSystemEventHandler):
    def __init__(self, engine: "SyncEngine") -> None:
        super().__init__()
        self._engine = engine

    def on_created(self, event) -> None:
        rel = self._engine.to_relative(event.src_path)
        if rel is not None:
            self._engine._handle_local_created(rel, event.is_directory)

    def on_deleted(self, event) -> None:
        rel = self._engine.to_relative(event.src_path)
        if rel is not None:
            self._engine._handle_local_deleted(rel, event.is_directory)

    def on_moved(self, event) -> None:
        source = self._engine.to_relative(event.src_path)
        target = self._engine.to_relative(event.dest_path)
        if source is not None and target is not None:
            self._engine._handle_local_moved(source, target, event.is_directory)

    def on_modified(self, event) -> None:
        if event.is_directory:
            return
        rel = self._engine.to_relative(event.src_path)
        if rel is not None:
            self._engine._handle_local_modified(rel)


class SyncEngine:
    """Threaded offline-first synchronization engine with persistent queue."""

    def __init__(
        self,
        config: Config,
        *,
        database: SyncDatabase | None = None,
        monitor: ConnectivityMonitor | None = None,
        credentials_loader: Callable[[Config], Any] = load_credentials,
        client_factory: Callable[[Any], DriveClient] = DriveClient.from_credentials,
    ) -> None:
        self.config = config
        self.db = database or SyncDatabase(config.database_file)
        self._credentials_loader = credentials_loader
        self._client_factory = client_factory
        self._monitor = monitor or ConnectivityMonitor(
            host=config.connectivity_host,
            port=config.connectivity_port,
            timeout=config.connectivity_timeout,
            interval=config.connectivity_interval,
        )
        self._monitor.add_listener(self._on_connectivity_change)
        self._listeners: list[Callable[[bool], None]] = []

        stored_dir = self.db.get_setting(SETTING_LOCAL_DIR)
        self._root: Path = Path(stored_dir).expanduser().resolve() if stored_dir else config.local_dir.expanduser().resolve()
        self._online_mode = self.db.get_setting(SETTING_ONLINE_MODE, "1") != "0"

        self._lock = threading.RLock()
        self._status = EngineStatus(
            local_dir=self._root, online_mode=self._online_mode
        )
        self._online: bool | None = None
        self._client: DriveClient | None = None
        self._root_folder_id: str | None = None
        self._bootstrapped = False
        self._rescan_requested = True
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._transfer_barrier = False
        self._worker = threading.Thread(target=self._run_worker, name="sync-worker", daemon=True)
        self._observer: Observer | None = None
        self._started = False
        self._ignored_suffixes = {suffix.lower() for suffix in config.ignored_suffixes}

    # ---------------------------- public API ----------------------------

    @property
    def local_dir(self) -> Path:
        return self._root

    @property
    def online_mode(self) -> bool:
        with self._lock:
            return self._online_mode

    def status(self) -> EngineStatus:
        with self._lock:
            effective_online = self._online if self._online_mode else False
            return replace(
                self._status,
                online=effective_online,
                online_mode=self._online_mode,
                pending=self.db.pending_count(),
                local_dir=self._root,
            )

    def pending_operations(self) -> list[PendingOperation]:
        return self.db.pending_operations()

    def add_connectivity_listener(self, callback: Callable[[bool], None]) -> None:
        """Register a callback invoked with ``True``/``False`` on effective connectivity changes."""
        self._listeners.append(callback)

    def set_online_mode(self, enabled: bool) -> None:
        """Enable or disable network activity without stopping the app.

        While disabled the engine performs no network requests. Local changes
        keep being recorded in the persistent queue and are replayed as soon as
        online mode is enabled again.
        """
        enabled = bool(enabled)
        with self._lock:
            if enabled == self._online_mode:
                return
            self._online_mode = enabled
            self.db.set_setting(SETTING_ONLINE_MODE, "1" if enabled else "0")
        if enabled:
            self._set_status(
                online=None,
                online_mode=True,
                message="Online mode enabled - checking connection...",
            )
            self._monitor.set_enabled(True)
            self._rescan_requested = True
            self._wake_event.set()
        else:
            self._monitor.set_enabled(False)
            self._set_status(
                online=False,
                online_mode=False,
                syncing=False,
                message="Offline mode - local changes are queued",
            )
            self._wake_event.set()

    @property
    def transfer_barrier(self) -> bool:
        with self._lock:
            return self._transfer_barrier

    def set_transfer_barrier(self, active: bool) -> None:
        """Pause local sync work while queued cross-section transfers replay.

        When local files are moved to Google Drive (or Drive items are moved
        into the local folder) while offline, the transfer queue must finish
        before the sync worker rescans the local tree; otherwise the same file
        could be uploaded twice or a moved-out source could be re-queued.
        """
        active = bool(active)
        with self._lock:
            if active == self._transfer_barrier:
                return
            self._transfer_barrier = active
        self._wake_event.set()

    def start(self) -> None:
        if self._started:
            return
        self._started = True
        self._stop_event.clear()
        self._start_watcher()
        self._worker.start()
        if not self._online_mode:
            self._monitor.set_enabled(False)
        self._monitor.start()
        self._set_status(message="Starting...")

    def stop(self) -> None:
        if not self._started:
            return
        self._started = False
        self._stop_event.set()
        self._wake_event.set()
        with self._lock:
            self._transfer_barrier = False
        self._stop_watcher()
        self._monitor.stop()
        if self._worker.is_alive():
            self._worker.join(timeout=3.0)

    def set_local_dir(self, path: Path | str) -> None:
        """Select a new local folder, resetting the workspace mappings and queue."""
        new_root = Path(path).expanduser().resolve()
        with self._lock:
            if new_root == self._root:
                return
            self._stop_watcher()
            self.db.reset_workspace()
            self.db.set_setting(SETTING_LOCAL_DIR, str(new_root))
            self._root = new_root
            self._root_folder_id = None
            self._bootstrapped = False
            self._rescan_requested = True
            self._set_status(message=f"Selected folder: {new_root}")
            if self._started:
                self._start_watcher()
        self._wake_event.set()

    def request_rescan(self) -> None:
        self._rescan_requested = True
        self._wake_event.set()

    def trigger_sync_now(self) -> None:
        self._monitor.check_now()
        self.request_rescan()

    def forget_local_path(self, relative_path: str) -> None:
        """Stop tracking a local path without touching its Drive item.

        Used when a local file/folder is intentionally moved out of the synced
        folder (for example into another Google Drive folder), so the resulting
        local deletion event must not trash the remote item.
        """
        with self._lock:
            self._cancel_pending_for_prefix(relative_path)
            self.db.delete_remote_prefix(relative_path)
            self._wake_event.set()

    def cancel_pending_for_prefix(self, relative_path: str) -> None:
        """Drop queued operations for a path and its descendants."""
        with self._lock:
            self._cancel_pending_for_prefix(relative_path)
            self._wake_event.set()

    # --------------------------- path helpers ---------------------------

    def to_relative(self, raw_path: str) -> str | None:
        try:
            candidate = Path(os.path.abspath(raw_path))
            rel = candidate.relative_to(self._root)
        except ValueError:
            return None
        if rel == Path("."):
            return None
        rel_posix = rel.as_posix()
        if self._is_ignored(rel_posix, candidate.is_dir()):
            return None
        return rel_posix

    def _absolute(self, relative_path: str) -> Path:
        return self._root / Path(*relative_path.split("/"))

    def _is_ignored(self, relative_path: str, is_dir: bool) -> bool:
        parts = relative_path.split("/")
        if any(part.startswith(".") for part in parts):
            return True
        if not is_dir and Path(relative_path).suffix.lower() in self._ignored_suffixes:
            return True
        return False

    # --------------------------- status helpers ---------------------------

    def _set_status(self, **changes: Any) -> None:
        with self._lock:
            self._status = replace(self._status, **changes)

    # --------------------------- local events ---------------------------

    def _handle_local_created(self, relative_path: str, is_dir: bool) -> None:
        if relative_path in ("", "."):
            return
        if is_dir:
            self._queue_create_folder(relative_path)
        else:
            self._queue_upload(relative_path, wait=True)

    def _handle_local_modified(self, relative_path: str) -> None:
        if (self._root / Path(*relative_path.split("/"))).is_file():
            self._queue_upload(relative_path, wait=True)

    def _handle_local_deleted(self, relative_path: str, is_dir: bool) -> None:
        self._cancel_pending_for_prefix(relative_path)
        item = self.db.get_remote_item(relative_path)
        if item is not None and item.local_present:
            self._queue_delete(relative_path)

    def _handle_local_moved(self, source: str, target: str, is_dir: bool) -> None:
        if source == target:
            return
        if self._has_pending_move(source, target):
            return
        item = self.db.get_remote_item(source)
        # Keep the mapping table aligned with the current local tree immediately.
        if item is not None:
            self.db.rewrite_prefix(source, target, new_name=_basename(target))
        self.db.rewrite_pending_prefix(source, target)
        if item is not None:
            self.db.enqueue(
                OP_MOVE_ITEM,
                {
                    "source": source,
                    "target": target,
                    "is_dir": is_dir,
                    "file_id": item.file_id,
                },
            )
        elif is_dir:
            # The folder was created locally while offline; its pending creation
            # operation was rewritten above. Nothing else to move remotely.
            pass
        self._wake_event.set()

    # --------------------------- queue helpers ---------------------------

    def _pending_snapshot(self) -> list[PendingOperation]:
        return self.db.pending_operations()

    def _has_pending_path(self, operation: str, path: str, pending: list[PendingOperation] | None = None) -> bool:
        for op in pending if pending is not None else self._pending_snapshot():
            if op.operation == operation and op.payload.get("path") == path:
                return True
        return False

    def _has_pending_move(self, source: str, target: str) -> bool:
        for op in self._pending_snapshot():
            if (
                op.operation == OP_MOVE_ITEM
                and op.payload.get("file_id") is not None
                and op.payload.get("target") == target
            ):
                return True
        return False

    def _queue_create_folder(self, relative_path: str) -> None:
        if self._has_pending_path(OP_CREATE_FOLDER, relative_path):
            return
        self.db.enqueue(OP_CREATE_FOLDER, {"path": relative_path})
        self._wake_event.set()

    def _queue_upload(self, relative_path: str, *, wait: bool) -> None:
        pending = self._pending_snapshot()
        for op in pending:
            if op.operation == OP_UPLOAD_FILE and op.payload.get("path") == relative_path:
                return
        self.db.enqueue(OP_UPLOAD_FILE, {"path": relative_path, "wait": wait})
        self._wake_event.set()

    def _queue_delete(self, relative_path: str) -> None:
        if not self._has_pending_path(OP_DELETE_ITEM, relative_path):
            self.db.enqueue(OP_DELETE_ITEM, {"path": relative_path})
            self._wake_event.set()

    def _cancel_pending_for_prefix(self, relative_path: str) -> None:
        prefix = relative_path + "/"
        doomed: list[int] = []
        for op in self._pending_snapshot():
            values = [
                op.payload.get(key)
                for key in ("path", "source", "target")
                if isinstance(op.payload.get(key), str)
            ]
            if any(
                value == relative_path or value.startswith(prefix)
                for value in values
            ):
                doomed.append(op.id)
        self.db.delete_operations(doomed)

    # --------------------------- connectivity ---------------------------

    def _on_connectivity_change(self, online: bool) -> None:
        with self._lock:
            self._online = online
            effective = online and self._online_mode
        self._set_status(online=effective)
        for listener in list(self._listeners):
            try:
                listener(effective)
            except Exception:  # pragma: no cover - defensive
                logger.exception("Connectivity listener failed")
        if effective:
            self._rescan_requested = True
            self._wake_event.set()

    # --------------------------- worker ---------------------------

    def _run_worker(self) -> None:
        while not self._stop_event.is_set():
            with self._lock:
                blocked = self._transfer_barrier
                online = self._online_mode and bool(self._online)
            if blocked or not online:
                self._wake_event.wait(timeout=0.5)
                self._wake_event.clear()
                continue

            try:
                self._ensure_ready()
                if self._rescan_requested:
                    self._rescan_requested = False
                    self._reconcile_local()
                pending = self._pending_snapshot()
                if not pending:
                    self._set_status(syncing=False)
                    self._wake_event.wait(timeout=0.5)
                    self._wake_event.clear()
                    continue

                operation = pending[0]
                self._set_status(syncing=True, ready=True)
                self._execute_operation(operation)
                self._set_status(syncing=False, ready=True)
            except _RetryLater:
                self._set_status(syncing=False)
                self._stop_event.wait(0.5)
            except AuthenticationError as exc:
                self._set_status(
                    ready=False,
                    syncing=False,
                    message=f"Authentication error: {exc}",
                )
                self._stop_event.wait(2.0)
            except NetworkUnavailableError as exc:
                self._set_status(
                    syncing=False,
                    message=f"Waiting for connection: {exc}",
                )
                self._stop_event.wait(1.0)
            except Exception as exc:  # pragma: no cover - defensive
                logger.exception("Unexpected sync worker error")
                self._set_status(syncing=False, message=f"Error: {exc}")
                self._stop_event.wait(2.0)

    def _ensure_ready(self) -> None:
        if self._client is None:
            credentials = self._credentials_loader(self.config)
            self._client = self._client_factory(credentials)
        if self._root_folder_id is None:
            state = StateStore(self.config.state_file)
            self._root_folder_id = resolve_target_folder(
                self._client, self.config.drive_folder_name, state
            )
        if not self._bootstrapped:
            if self.db.get_setting(SETTING_BOOTSTRAPPED) == self._root_folder_id:
                self._bootstrapped = True
            else:
                self._bootstrap_remote()
                self._bootstrapped = True
                self._rescan_requested = True
        self._set_status(ready=True)

    def _list_remote_tree(self, root_folder_id: str) -> dict[str, dict[str, Any]]:
        assert self._client is not None
        tree: dict[str, dict[str, Any]] = {}
        queue: deque[tuple[str, str]] = deque([("", root_folder_id)])
        while queue:
            parent_rel, parent_id = queue.popleft()
            for meta in self._client.list_folder_items(parent_id):
                name = str(meta.get("name", ""))
                if not name:
                    continue
                rel = f"{parent_rel}/{name}" if parent_rel else name
                if rel in tree:
                    continue
                tree[rel] = meta
                if meta.get("mimeType") == FOLDER_MIME_TYPE:
                    queue.append((rel, str(meta["id"])))
        return tree

    def _bootstrap_remote(self) -> None:
        """Initial remote snapshot: map existing Drive files to relative paths."""
        assert self._client is not None and self._root_folder_id is not None
        # Fresh mapping for this Drive folder.
        for existing in self.db.list_remote_items():
            self.db.delete_remote_item(existing.relative_path)

        tree = self._list_remote_tree(self._root_folder_id)
        for rel, meta in sorted(tree.items(), key=lambda item: item[0].count("/")):
            is_folder = meta.get("mimeType") == FOLDER_MIME_TYPE
            self.db.upsert_remote_item(
                RemoteItem(
                    relative_path=rel,
                    file_id=str(meta["id"]),
                    item_type=ITEM_FOLDER if is_folder else ITEM_FILE,
                    name=str(meta["name"]),
                    md5=meta.get("md5Checksum"),
                    local_present=False,
                )
            )

        # Link local files/folders that already exist at the same relative path.
        local_files: dict[str, Path] = {}
        local_dirs: set[str] = set()
        if self._root.is_dir():
            for dirpath, dirnames, filenames in os.walk(self._root):
                dirnames[:] = [d for d in dirnames if not d.startswith(".")]
                dir_rel = Path(dirpath).relative_to(self._root).as_posix()
                if dir_rel == ".":
                    dir_rel = ""
                for d in dirnames:
                    local_dirs.add(f"{dir_rel}/{d}" if dir_rel else d)
                for f in filenames:
                    if f.startswith("."):
                        continue
                    rel = f"{dir_rel}/{f}" if dir_rel else f
                    if Path(f).suffix.lower() in self._ignored_suffixes:
                        continue
                    local_files[rel] = Path(dirpath) / f

        for rel in local_dirs:
            item = self.db.get_remote_item(rel)
            if item is not None and item.item_type == ITEM_FOLDER:
                self.db.set_local_present(rel, True)

        unclaimed_remote_files = [
            item
            for item in self.db.list_remote_items()
            if item.item_type == ITEM_FILE and not item.local_present and item.md5
        ]
        for rel, abs_path in local_files.items():
            item = self.db.get_remote_item(rel)
            if item is not None and item.item_type == ITEM_FILE:
                self.db.set_local_present(rel, True)
                continue
            if item is not None:
                continue
            digest = compute_md5(abs_path)
            match = next(
                (candidate for candidate in unclaimed_remote_files if candidate.md5 == digest),
                None,
            )
            if match is not None:
                unclaimed_remote_files.remove(match)
                self.db.delete_remote_item(match.relative_path)
                self.db.upsert_remote_item(
                    RemoteItem(
                        relative_path=rel,
                        file_id=match.file_id,
                        item_type=ITEM_FILE,
                        name=match.name,
                        md5=match.md5,
                        local_present=True,
                    )
                )

        self.db.set_setting(SETTING_BOOTSTRAPPED, self._root_folder_id)
        logger.info("Loaded Drive folder snapshot (%d remote item(s)).", len(tree))

    # --------------------------- local reconciliation ---------------------------

    def _reconcile_local(self) -> None:
        """Scan local folder and enqueue operations for changes not yet queued."""
        if not self._root.is_dir():
            self._set_status(message=f"Local folder does not exist: {self._root}")
            return

        pending = self._pending_snapshot()
        local_dirs: set[str] = set()
        local_files: dict[str, Path] = {}
        for dirpath, dirnames, filenames in os.walk(self._root):
            dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
            dir_rel = Path(dirpath).relative_to(self._root).as_posix()
            if dir_rel == ".":
                dir_rel = ""
            for d in dirnames:
                local_dirs.add(f"{dir_rel}/{d}" if dir_rel else d)
            for f in sorted(filenames):
                if f.startswith("."):
                    continue
                rel = f"{dir_rel}/{f}" if dir_rel else f
                if Path(f).suffix.lower() in self._ignored_suffixes:
                    continue
                local_files[rel] = Path(dirpath) / f

        # Folders first (shallow to deep).
        for rel in sorted(local_dirs, key=lambda p: p.count("/")):
            item = self.db.get_remote_item(rel)
            if item is None:
                self._queue_create_folder(rel)
            elif item.item_type == ITEM_FOLDER and not item.local_present:
                self.db.set_local_present(rel, True)

        # Files.
        for rel, abs_path in sorted(local_files.items()):
            item = self.db.get_remote_item(rel)
            if item is not None and item.item_type == ITEM_FOLDER:
                logger.warning("Local file conflicts with Drive folder at %s; skipping", rel)
                continue
            try:
                digest = compute_md5(abs_path)
            except OSError:
                continue
            if item is None:
                if not self._has_pending_path(OP_UPLOAD_FILE, rel, pending):
                    self._queue_upload(rel, wait=True)
            else:
                if not item.local_present:
                    self.db.set_local_present(rel, True)
                if item.md5 != digest:
                    if not self._has_pending_path(OP_UPLOAD_FILE, rel, pending):
                        self._queue_upload(rel, wait=True)

        # Missing local entries previously present locally -> delete remotely.
        missing_folders: list[str] = []
        missing_files: list[str] = []
        for item in self.db.list_remote_items():
            if not item.local_present:
                continue
            path = item.relative_path
            abs_path = self._absolute(path)
            if item.item_type == ITEM_FOLDER:
                if path in local_dirs:
                    continue
                if path in local_files:
                    continue
                missing_folders.append(path)
            else:
                if path in local_files:
                    continue
                if abs_path.exists() and abs_path.is_file():
                    continue
                missing_files.append(path)

        top_missing_folders: list[str] = []
        for folder in sorted(missing_folders, key=lambda p: p.count("/")):
            if any(folder == top or folder.startswith(top + "/") for top in top_missing_folders):
                continue
            top_missing_folders.append(folder)
            self._queue_delete(folder)

        for file_path in sorted(missing_files):
            if any(file_path == top or file_path.startswith(top + "/") for top in top_missing_folders):
                continue
            self._queue_delete(file_path)

        self._set_status(message="Local folder scanned")

    # --------------------------- operations ---------------------------

    def _execute_operation(self, operation: PendingOperation) -> None:
        handlers = {
            OP_CREATE_FOLDER: self._op_create_folder,
            OP_UPLOAD_FILE: self._op_upload_file,
            OP_MOVE_ITEM: self._op_move_item,
            OP_DELETE_ITEM: self._op_delete_item,
        }
        handler = handlers.get(operation.operation)
        if handler is None:
            logger.warning("Unknown queued operation %s; dropping", operation.operation)
            self.db.delete_operation(operation.id)
            return
        try:
            handler(operation.payload)
        except _RetryLater:
            raise
        except Exception as exc:
            if _is_transient_error(exc):
                raise NetworkUnavailableError(f"{type(exc).__name__}: {exc}") from exc
            if isinstance(exc, HttpError) and _http_status(exc) == 404 and operation.operation == OP_MOVE_ITEM:
                logger.warning("Operation %s on missing Drive item; dropping: %s", operation.operation, operation.payload)
                self.db.delete_operation(operation.id)
                return
            attempts = self.db.bump_attempt(operation.id, str(exc))
            if attempts >= self.config.max_operation_attempts:
                logger.error("Operation %s failed after %d attempts: %s", operation.operation, attempts, exc)
                self.db.delete_operation(operation.id)
                self._set_status(message=f"Operation failed: {exc}")
                return
            logger.warning("Operation %s failed (attempt %d): %s", operation.operation, attempts, exc)
            raise _RetryLater() from exc
        else:
            self.db.delete_operation(operation.id)

    def _ensure_remote_folder(self, relative_path: str) -> str:
        assert self._client is not None and self._root_folder_id is not None
        if relative_path == "":
            return self._root_folder_id
        item = self.db.get_remote_item(relative_path)
        if item is not None:
            if item.item_type != ITEM_FOLDER:
                raise RuntimeError(f"A Drive file already exists at folder path {relative_path}")
            if not item.local_present:
                self.db.set_local_present(relative_path, True)
            return item.file_id
        parent_id = self._ensure_remote_folder(_dirname(relative_path))
        name = _basename(relative_path)
        folder_id = self._client.create_folder(name, parent_id=parent_id)
        self.db.upsert_remote_item(
            RemoteItem(relative_path, folder_id, ITEM_FOLDER, name, None, True)
        )
        logger.info("Created Drive folder: %s", relative_path)
        return folder_id

    def _op_create_folder(self, payload: dict[str, Any]) -> None:
        relative_path = str(payload["path"])
        self._ensure_remote_folder(relative_path)

    def _op_upload_file(self, payload: dict[str, Any]) -> None:
        assert self._client is not None
        relative_path = str(payload["path"])
        abs_path = self._absolute(relative_path)
        if not abs_path.is_file():
            return
        if payload.get("wait", True):
            if abs_path.stat().st_size == 0:
                # Allow writers a brief moment, then accept an intentional empty file.
                time.sleep(min(self.config.stable_interval, 1.0))
                if not abs_path.is_file():
                    return
            if abs_path.stat().st_size > 0 and not wait_until_stable(
                abs_path,
                checks=self.config.stable_checks,
                interval=self.config.stable_interval,
                timeout=self.config.stable_timeout,
            ):
                if abs_path.exists():
                    raise _RetryLater()
                return

        digest = compute_md5(abs_path)
        name = _basename(relative_path)
        mime_type = mimetypes.guess_type(abs_path.name)[0] or "application/octet-stream"
        existing = self.db.get_remote_item(relative_path)

        if existing is not None and existing.item_type == ITEM_FILE:
            if existing.md5 == digest:
                if not existing.local_present:
                    self.db.set_local_present(relative_path, True)
                return
            self._client.update_file_content(existing.file_id, abs_path, mime_type)
            self.db.upsert_remote_item(
                RemoteItem(relative_path, existing.file_id, ITEM_FILE, existing.name, digest, True)
            )
            logger.info("Updated Drive file: %s", relative_path)
            return

        if existing is not None and existing.item_type == ITEM_FOLDER:
            raise RuntimeError(f"Cannot upload file over Drive folder at {relative_path}")

        parent_id = self._ensure_remote_folder(_dirname(relative_path))
        result = self._client.upload_file(parent_id, abs_path, name, mime_type)
        self.db.upsert_remote_item(
            RemoteItem(relative_path, str(result["id"]), ITEM_FILE, name, digest, True)
        )
        logger.info("Uploaded: %s (id=%s)", relative_path, result["id"])

    def _op_move_item(self, payload: dict[str, Any]) -> None:
        assert self._client is not None and self._root_folder_id is not None
        target = str(payload["target"])
        file_id = payload.get("file_id")
        if not file_id:
            # The item was created locally while offline; its pending creation
            # or upload operation was rewritten to the target path.
            if self._absolute(target).is_dir():
                self._ensure_remote_folder(target)
            return

        new_name = _basename(target)
        new_parent_id = self._ensure_remote_folder(_dirname(target))
        parents = self._client.get_file_parents(str(file_id))
        add_parent_id = new_parent_id if new_parent_id not in parents else None
        remove_ids = [parent for parent in parents if parent != new_parent_id]
        remove_parent_id = ",".join(remove_ids) if remove_ids else None
        try:
            self._client.move_file(
                str(file_id),
                new_name=new_name,
                add_parent_id=add_parent_id,
                remove_parent_id=remove_parent_id,
            )
        except HttpError as exc:
            if _http_status(exc) == 404:
                logger.warning("Drive item %s for %s no longer exists; forgetting it", file_id, target)
                self.db.delete_remote_prefix(target)
                return
            raise
        logger.info("Moved in Drive: %s -> %s", payload.get("source", "?"), target)

    def _op_delete_item(self, payload: dict[str, Any]) -> None:
        assert self._client is not None
        relative_path = str(payload["path"])
        item = self.db.get_remote_item(relative_path)
        if item is not None:
            try:
                self._client.trash_file(item.file_id)
                logger.info("Moved to Drive trash: %s", relative_path)
            except HttpError as exc:
                if _http_status(exc) != 404:
                    raise
                logger.warning("Drive item %s was already gone; forgetting %s", item.file_id, relative_path)
        self.db.delete_remote_prefix(relative_path)

    # --------------------------- watcher ---------------------------

    def _start_watcher(self) -> None:
        self._stop_watcher()
        if not self._root.is_dir():
            return
        observer = Observer()
        observer.schedule(_LocalEventHandler(self), str(self._root), recursive=True)
        observer.start()
        self._observer = observer

    def _stop_watcher(self) -> None:
        observer = self._observer
        self._observer = None
        if observer is not None:
            observer.stop()
            observer.join(timeout=2.0)
