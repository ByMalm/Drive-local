"""Persistent offline queue for Google Drive browser and transfer actions.

Drive actions performed while offline (create folder, create file, rename) are
applied optimistically to the cached Drive snapshot with temporary IDs. Moves
and copies between the local folder and Google Drive are queued with their
source and destination metadata. When connectivity returns all queued
operations are replayed in order; temporary IDs are replaced with the real
Google Drive IDs in both the cache and the remaining queued payloads, and local
sync work waits until queued cross-section transfers finish.
"""

from __future__ import annotations

import logging
import mimetypes
import shutil
import threading
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Sequence

from google.auth.exceptions import TransportError
from googleapiclient.errors import HttpError

from .config import Config
from .database import (
    ITEM_FILE,
    ITEM_FOLDER,
    DriveItemRecord,
    PendingOperation,
    RemoteItem,
    SyncDatabase,
)
from .drive import FOLDER_MIME_TYPE
from .drive_actions import DriveRemoteService, validate_item_name
from .files import compute_md5

if TYPE_CHECKING:  # pragma: no cover - typing only
    from .sync_engine import SyncEngine

logger = logging.getLogger(__name__)

OP_CREATE_FOLDER = "drive_create_folder"
OP_CREATE_FILE = "drive_create_file"
OP_RENAME_ITEM = "drive_rename_item"
OP_LOCAL_TO_DRIVE = "drive_local_to_drive"
OP_DRIVE_TO_LOCAL = "drive_drive_to_local"
_TRANSFER_OPERATIONS = frozenset({OP_LOCAL_TO_DRIVE, OP_DRIVE_TO_LOCAL})

_TEMP_ID_PREFIX = "local-pending-"
_TRANSIENT_HTTP_STATUS = {408, 429, 500, 502, 503, 504}


def is_temp_drive_id(file_id: str) -> bool:
    return str(file_id).startswith(_TEMP_ID_PREFIX)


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


class _RetryLater(Exception):
    """Signal that the queue should wait before retrying the failed action."""


class DriveMutationQueue:
    """Threaded persistent replay queue for Drive actions and transfers."""

    def __init__(
        self,
        config: Config,
        *,
        database: SyncDatabase,
        service_provider: Callable[[], DriveRemoteService],
        on_flush: Callable[[], None] | None = None,
        engine: "SyncEngine | None" = None,
    ) -> None:
        self.config = config
        self.db = database
        self._service_provider = service_provider
        self._on_flush = on_flush
        self._engine = engine

        self._lock = threading.RLock()
        self._online = False
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._started = False

    # ------------------------------ lifecycle ------------------------------

    def start(self) -> None:
        if self._started:
            return
        self._started = True
        self._update_local_sync_barrier()
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run, name="drive-mutation-queue", daemon=True
        )
        self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        if not self._started:
            return
        self._started = False
        self._stop_event.set()
        self._wake_event.set()
        self._update_local_sync_barrier(force_inactive=True)
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=timeout)

    def set_online(self, online: bool) -> None:
        with self._lock:
            self._online = bool(online)
        self._wake_event.set()

    @property
    def online(self) -> bool:
        with self._lock:
            return self._online

    def pending_count(self) -> int:
        return self.db.drive_pending_count()

    def pending_operations(self) -> list[PendingOperation]:
        return self.db.drive_pending_operations()

    # ------------------------------ queue API ------------------------------

    @staticmethod
    def _new_temp_id() -> str:
        return f"{_TEMP_ID_PREFIX}{uuid.uuid4().hex}"

    def queue_create_folder(self, name: str, parent_id: str) -> str:
        folder_name = validate_item_name(name)
        temp_id = self._new_temp_id()
        self.db.upsert_drive_item(
            DriveItemRecord(
                file_id=temp_id,
                name=folder_name,
                mime_type=FOLDER_MIME_TYPE,
                parent_id=str(parent_id),
            )
        )
        self.db.enqueue_drive_operation(
            OP_CREATE_FOLDER,
            {
                "temp_id": temp_id,
                "name": folder_name,
                "parent_id": str(parent_id),
            },
        )
        self._wake_event.set()
        return temp_id

    def queue_create_file(
        self,
        name: str,
        parent_id: str,
        *,
        mime_type: str | None = None,
    ) -> str:
        file_name = validate_item_name(name)
        resolved_mime = (
            mime_type
            or mimetypes.guess_type(file_name)[0]
            or "application/octet-stream"
        )
        temp_id = self._new_temp_id()
        self.db.upsert_drive_item(
            DriveItemRecord(
                file_id=temp_id,
                name=file_name,
                mime_type=resolved_mime,
                parent_id=str(parent_id),
                size=0,
            )
        )
        self.db.enqueue_drive_operation(
            OP_CREATE_FILE,
            {
                "temp_id": temp_id,
                "name": file_name,
                "parent_id": str(parent_id),
                "mime_type": resolved_mime,
            },
        )
        self._wake_event.set()
        return temp_id

    def queue_rename(self, file_id: str, new_name: str) -> None:
        cleaned = validate_item_name(new_name)
        item = self.db.get_drive_item(file_id)
        old_name = item.name if item is not None else None
        if old_name == cleaned:
            return
        if item is not None:
            self.db.rename_drive_item(file_id, cleaned)
        self.db.enqueue_drive_operation(
            OP_RENAME_ITEM,
            {
                "file_id": str(file_id),
                "new_name": cleaned,
                "old_name": old_name,
            },
        )
        self._wake_event.set()

    def _local_root(self) -> Path:
        if self._engine is not None:
            return Path(self._engine.local_dir).resolve()
        return self.config.local_dir.expanduser().resolve()

    def queue_local_to_drive(
        self,
        sources: Sequence[Path],
        destination_folder_id: str,
        *,
        remove_local_sources: bool = False,
    ) -> int:
        """Queue moving/sending local files or folders into a Drive folder.

        Each top-level local source is stored as its own persistent operation
        with its relative path inside the sync folder, the Drive destination
        folder ID and whether the local source must be removed once the upload
        succeeds. While these operations are pending, local sync work is
        paused so the source is not uploaded twice to the configured folder.
        """
        root = self._local_root()
        resolved_sources: list[Path] = []
        seen: set[str] = set()
        for source in sources:
            try:
                resolved = Path(source).resolve()
                resolved.relative_to(root)
            except (OSError, ValueError) as exc:
                raise ValueError(
                    "The selected item is not inside the local sync folder."
                ) from exc
            if not resolved.exists():
                continue
            key = str(resolved)
            if key in seen or resolved == root:
                continue
            seen.add(key)
            resolved_sources.append(resolved)
        selected_set = set(resolved_sources)
        resolved_sources = [
            source
            for source in resolved_sources
            if not (set(source.parents) & selected_set)
        ]
        queued = 0
        for resolved in resolved_sources:
            relative = resolved.relative_to(root).as_posix()
            self.db.enqueue_drive_operation(
                OP_LOCAL_TO_DRIVE,
                {
                    "root": str(root),
                    "relative_path": relative,
                    "destination_folder_id": str(destination_folder_id),
                    "remove_local_sources": bool(remove_local_sources),
                },
            )
            queued += 1
        if queued:
            self._update_local_sync_barrier()
            self._wake_event.set()
        return queued

    def queue_drive_to_local(
        self,
        items: Sequence[dict[str, Any]],
        destination_dir: Path,
        *,
        remove_drive_sources: bool = False,
    ) -> int:
        """Queue downloading/moving Drive items into a local folder.

        The Drive source metadata (ID, name, MIME type and cached parent) and
        the local destination folder are stored so the download and, for cut
        moves, trashing the Drive originals happen when connectivity returns.
        """
        root = self._local_root()
        try:
            destination = Path(destination_dir).resolve()
            destination.relative_to(root)
        except (OSError, ValueError) as exc:
            raise ValueError(
                "Drive items can only be moved inside the local sync folder."
            ) from exc
        if not destination.is_dir():
            raise ValueError("The local destination is not a folder.")
        if destination == root:
            destination_relative = ""
        else:
            destination_relative = destination.relative_to(root).as_posix()
        queued = 0
        seen: set[str] = set()
        for raw in items:
            file_id = str(raw.get("file_id") or "")
            name = str(raw.get("name") or "")
            if not file_id or not name or file_id in seen:
                continue
            seen.add(file_id)
            cached = self.db.get_drive_item(file_id)
            is_folder = bool(raw.get("is_folder")) or (
                cached is not None and cached.mime_type == FOLDER_MIME_TYPE
            )
            mime_type = str(raw.get("mime_type") or "") or (
                cached.mime_type
                if cached is not None
                else FOLDER_MIME_TYPE
                if is_folder
                else "application/octet-stream"
            )
            parent_id = str(raw.get("parent_id") or "") or (
                cached.parent_id if cached is not None else None
            )
            self.db.enqueue_drive_operation(
                OP_DRIVE_TO_LOCAL,
                {
                    "root": str(root),
                    "destination_relative": destination_relative,
                    "item": {
                        "file_id": file_id,
                        "name": name,
                        "is_folder": is_folder,
                        "mime_type": mime_type,
                        "parent_id": parent_id,
                    },
                    "remove_drive_sources": bool(remove_drive_sources),
                },
            )
            queued += 1
        if queued:
            self._update_local_sync_barrier()
            self._wake_event.set()
        return queued

    # ---------------------------- sync barrier ----------------------------

    def _update_local_sync_barrier(self, *, force_inactive: bool = False) -> None:
        if self._engine is None or not hasattr(self._engine, "set_transfer_barrier"):
            return
        active = False
        if not force_inactive:
            active = any(
                operation.operation in _TRANSFER_OPERATIONS
                for operation in self.db.drive_pending_operations()
            )
        self._engine.set_transfer_barrier(active)

    def _cancel_pending_local(self, relative_path: str) -> None:
        if self._engine is not None:
            self._engine.cancel_pending_for_prefix(relative_path)

    def _forget_local_path(self, relative_path: str) -> None:
        if self._engine is not None:
            self._engine.forget_local_path(relative_path)
        else:
            self.db.delete_remote_prefix(relative_path)

    def _request_local_rescan(self) -> None:
        if self._engine is not None:
            self._engine.request_rescan()

    # ------------------------------ worker ------------------------------

    def _run(self) -> None:
        while not self._stop_event.is_set():
            with self._lock:
                online = self._online
            if not online or self.db.drive_pending_count() == 0:
                self._wake_event.wait(timeout=0.5)
                self._wake_event.clear()
                continue

            processed = 0
            while not self._stop_event.is_set():
                with self._lock:
                    if not self._online:
                        break
                operations = self.db.drive_pending_operations()
                if not operations:
                    break
                try:
                    self._execute(operations[0])
                except _RetryLater:
                    self._stop_event.wait(1.0)
                    break
                processed += 1

            if processed and self._on_flush is not None:
                try:
                    self._on_flush()
                except Exception:  # pragma: no cover - defensive
                    logger.exception("Drive queue flush callback failed")
            self._update_local_sync_barrier()

    def _execute(self, operation: PendingOperation) -> None:
        handlers = {
            OP_CREATE_FOLDER: self._execute_create_folder,
            OP_CREATE_FILE: self._execute_create_file,
            OP_RENAME_ITEM: self._execute_rename,
            OP_LOCAL_TO_DRIVE: self._execute_local_to_drive,
            OP_DRIVE_TO_LOCAL: self._execute_drive_to_local,
        }
        handler = handlers.get(operation.operation)
        if handler is None:
            logger.warning("Unknown queued Drive operation %s; dropping", operation.operation)
            self.db.delete_drive_operation(operation.id)
            return
        try:
            handler(operation.payload)
        except _RetryLater:
            raise
        except Exception as exc:
            if isinstance(exc, FileNotFoundError) and operation.operation in _TRANSFER_OPERATIONS:
                logger.warning(
                    "Queued Drive transfer %s source/destination no longer exists: %s",
                    operation.operation,
                    exc,
                )
                self._rollback_failed_operation(operation)
                self.db.delete_drive_operation(operation.id)
                return
            if _is_transient_error(exc):
                logger.info("Queued Drive action waiting for connection: %s", exc)
                raise _RetryLater() from exc
            if isinstance(exc, HttpError) and _http_status(exc) == 404:
                if operation.operation in _TRANSFER_OPERATIONS:
                    self._discard_missing_transfer(operation, exc)
                else:
                    self._discard_missing_target(operation, exc)
                return
            attempts = self.db.bump_drive_attempt(operation.id, str(exc))
            if attempts >= self.config.max_operation_attempts:
                logger.error(
                    "Queued Drive action %s failed after %d attempts: %s",
                    operation.operation,
                    attempts,
                    exc,
                )
                self._rollback_failed_operation(operation)
                self.db.delete_drive_operation(operation.id)
                return
            logger.warning(
                "Queued Drive action %s failed (attempt %d): %s",
                operation.operation,
                attempts,
                exc,
            )
            raise _RetryLater() from exc
        else:
            self.db.delete_drive_operation(operation.id)

    def _execute_create_folder(self, payload: dict[str, Any]) -> None:
        temp_id = str(payload["temp_id"])
        name = str(payload["name"])
        parent_id = str(payload["parent_id"])
        service = self._service_provider()
        real_id = str(service.create_folder(name, parent_id))
        self._resolve_temp_item(
            temp_id,
            real_id,
            name=name,
            mime_type=FOLDER_MIME_TYPE,
            parent_id=parent_id,
        )

    def _execute_create_file(self, payload: dict[str, Any]) -> None:
        temp_id = str(payload["temp_id"])
        name = str(payload["name"])
        parent_id = str(payload["parent_id"])
        mime_type = str(payload.get("mime_type") or "application/octet-stream")
        service = self._service_provider()
        real_id = str(service.create_file(name, parent_id))
        self._resolve_temp_item(
            temp_id,
            real_id,
            name=name,
            mime_type=mime_type,
            parent_id=parent_id,
            size=0,
        )

    def _execute_rename(self, payload: dict[str, Any]) -> None:
        file_id = str(payload["file_id"])
        new_name = str(payload["new_name"])
        service = self._service_provider()
        service.rename(file_id, new_name)
        self.db.rename_drive_item(file_id, new_name)

    @staticmethod
    def _existing_local_items(
        db: SyncDatabase, relative: str
    ) -> dict[str, tuple[str, str | None, bool]]:
        prefix = relative + "/"
        existing_items: dict[str, tuple[str, str | None, bool]] = {}
        for item in db.list_remote_items():
            if item.relative_path == relative:
                suffix = ""
            elif item.relative_path.startswith(prefix):
                suffix = item.relative_path[len(prefix):]
            else:
                continue
            existing_items[suffix] = (
                item.file_id,
                item.md5,
                item.item_type == ITEM_FOLDER,
            )
        return existing_items

    def _check_transfer_root(self, payload: dict[str, Any]) -> Path:
        root = Path(str(payload["root"])).resolve()
        if root != self._local_root():
            raise FileNotFoundError(
                f"Queued transfer belongs to previous local folder: {root}"
            )
        return root

    def _execute_local_to_drive(self, payload: dict[str, Any]) -> None:
        root = self._check_transfer_root(payload)
        relative = str(payload["relative_path"])
        destination_folder_id = str(payload["destination_folder_id"])
        remove_source = bool(payload.get("remove_local_sources"))
        source = root.joinpath(*relative.split("/"))
        if not source.exists():
            raise FileNotFoundError(f"Local source not found: {source}")
        existing_items = self._existing_local_items(self.db, relative)
        service = self._service_provider()
        transferred = service.send_local_path_to_drive(
            source,
            destination_folder_id,
            existing_items=existing_items,
        )
        self._cancel_pending_local(relative)
        for entry in transferred:
            entry_relative = str(entry.relative_path)
            if entry_relative:
                rel_path = f"{relative}/{entry_relative}"
                local_child = source.joinpath(*entry_relative.split("/"))
            else:
                rel_path = relative
                local_child = source
            digest = None
            if not entry.is_folder and local_child.is_file():
                digest = compute_md5(local_child)
            self.db.upsert_remote_item(
                RemoteItem(
                    relative_path=rel_path,
                    file_id=str(entry.file_id),
                    item_type=ITEM_FOLDER if entry.is_folder else ITEM_FILE,
                    name=str(entry.name),
                    md5=digest,
                    local_present=True,
                )
            )
        if remove_source:
            # Forget the mapping before deleting the local copy so the watcher
            # treats the cut as a move out instead of trashing the Drive item.
            self._forget_local_path(relative)
            try:
                if source.is_dir():
                    shutil.rmtree(source)
                else:
                    source.unlink()
            except OSError as exc:
                logger.warning(
                    "Could not remove local source %s after moving to Drive: %s",
                    source,
                    exc,
                )
        self._request_local_rescan()

    def _execute_drive_to_local(self, payload: dict[str, Any]) -> None:
        root = self._check_transfer_root(payload)
        destination_relative = str(payload.get("destination_relative") or "")
        destination = (
            root.joinpath(*destination_relative.split("/"))
            if destination_relative
            else root
        )
        if not destination.is_dir():
            raise FileNotFoundError(
                f"Local destination folder not found: {destination}"
            )
        item = dict(payload.get("item") or {})
        file_id = str(item.get("file_id") or "")
        name = str(item.get("name") or "")
        mime_type = str(item.get("mime_type") or "application/octet-stream")
        if not file_id or not name:
            raise ValueError("Queued Drive transfer is missing source metadata.")
        remove_source = bool(payload.get("remove_drive_sources"))
        service = self._service_provider()
        received = service.receive_from_drive(
            file_id, name, mime_type, destination
        )
        source_file_ids: set[str] = {file_id}
        received_paths: list[str] = []
        for entry in received:
            entry_id = str(entry.file_id)
            source_file_ids.add(entry_id)
            try:
                rel_path = (
                    Path(entry.local_path).resolve().relative_to(root).as_posix()
                )
            except ValueError:
                continue
            received_paths.append(rel_path)
            if remove_source:
                continue
            self._cancel_pending_local(rel_path)
            if entry.is_folder:
                item_type = ITEM_FOLDER
                digest = None
            else:
                item_type = ITEM_FILE
                digest = (
                    compute_md5(entry.local_path)
                    if entry.local_path.is_file()
                    else None
                )
            self.db.upsert_remote_item(
                RemoteItem(
                    relative_path=rel_path,
                    file_id=entry_id,
                    item_type=item_type,
                    name=str(entry.name),
                    md5=digest,
                    local_present=True,
                )
            )
        if remove_source:
            service.delete(file_id)
            for rel_path in received_paths:
                self.db.delete_remote_prefix(rel_path)
                self._cancel_pending_local(rel_path)
            for mapping in self.db.list_remote_items():
                if mapping.file_id in source_file_ids:
                    self.db.delete_remote_item(mapping.relative_path)
            self.db.delete_drive_item(file_id)
        self._request_local_rescan()

    def _discard_missing_transfer(
        self, operation: PendingOperation, exc: Exception
    ) -> None:
        logger.warning(
            "Queued Drive transfer %s target no longer exists; dropping: %s",
            operation.operation,
            exc,
        )
        if operation.operation == OP_DRIVE_TO_LOCAL:
            item = operation.payload.get("item") or {}
            file_id = str(item.get("file_id") or "")
            if file_id:
                if is_temp_drive_id(file_id):
                    self._cleanup_temp_item(file_id)
                else:
                    self.db.delete_drive_item(file_id)
        self._rollback_failed_operation(operation)
        self.db.delete_drive_operation(operation.id)

    def _resolve_temp_item(
        self,
        temp_id: str,
        real_id: str,
        *,
        name: str,
        mime_type: str,
        parent_id: str,
        size: int | None = None,
    ) -> None:
        self.db.remap_drive_item_id(temp_id, real_id)
        self.db.remap_drive_pending_ids(temp_id, real_id)
        self.db.upsert_drive_item(
            DriveItemRecord(
                file_id=real_id,
                name=name,
                mime_type=mime_type,
                parent_id=parent_id,
                size=size,
            )
        )
        logger.info("Queued Drive item created: %s (id=%s)", name, real_id)

    def _subtree_ids(self, root_id: str) -> set[str]:
        items = self.db.list_drive_items()
        children: dict[str | None, list[str]] = {}
        for item in items:
            children.setdefault(item.parent_id, []).append(item.file_id)
        found: set[str] = set()
        pending = [root_id]
        while pending:
            current = pending.pop()
            if current in found:
                continue
            found.add(current)
            pending.extend(children.get(current, []))
        return found

    def _cleanup_temp_item(self, temp_id: str) -> None:
        ids = self._subtree_ids(temp_id)
        self.db.delete_drive_item(temp_id)
        self.db.delete_drive_operations_referencing(ids)

    def _discard_missing_target(
        self, operation: PendingOperation, exc: Exception
    ) -> None:
        logger.warning(
            "Queued Drive action %s target no longer exists; dropping: %s",
            operation.operation,
            exc,
        )
        temp_id = operation.payload.get("temp_id")
        file_id = operation.payload.get("file_id")
        if temp_id:
            self._cleanup_temp_item(str(temp_id))
            return
        if file_id:
            if is_temp_drive_id(str(file_id)):
                self._cleanup_temp_item(str(file_id))
            else:
                self.db.delete_drive_item(str(file_id))
        self.db.delete_drive_operation(operation.id)

    def _rollback_failed_operation(self, operation: PendingOperation) -> None:
        if operation.operation in _TRANSFER_OPERATIONS:
            # The source stays untouched when a transfer fails permanently.
            # Ask local sync to pick it up again (for local -> Drive sources)
            # and reflect anything already present in the local folder.
            self._request_local_rescan()
            return
        if operation.operation in (OP_CREATE_FOLDER, OP_CREATE_FILE):
            temp_id = str(operation.payload.get("temp_id") or "")
            if temp_id:
                self._cleanup_temp_item(temp_id)
            return
        if operation.operation == OP_RENAME_ITEM:
            file_id = str(operation.payload.get("file_id") or "")
            old_name = operation.payload.get("old_name")
            if not file_id:
                return
            if is_temp_drive_id(file_id):
                self._cleanup_temp_item(file_id)
            elif old_name:
                self.db.rename_drive_item(file_id, str(old_name))
