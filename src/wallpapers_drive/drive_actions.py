"""Direct Google Drive operations used by the Drive-wide browser and transfers."""

from __future__ import annotations

import mimetypes
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping

from googleapiclient.errors import HttpError

from .auth import load_credentials
from .config import Config
from .drive import FOLDER_MIME_TYPE, DriveClient
from .files import compute_md5

_GOOGLE_APPS_PREFIX = "application/vnd.google-apps."
_GOOGLE_EXPORTS: dict[str, tuple[str, str]] = {
    "application/vnd.google-apps.document": (
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        ".docx",
    ),
    "application/vnd.google-apps.spreadsheet": (
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        ".xlsx",
    ),
    "application/vnd.google-apps.presentation": (
        "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        ".pptx",
    ),
    "application/vnd.google-apps.drawing": ("image/png", ".png"),
}


def _http_status(exc: HttpError) -> int | None:
    try:
        return int(getattr(exc.resp, "status", None))
    except (TypeError, ValueError):
        return None


def validate_item_name(name: str) -> str:
    """Validate and normalize a single Drive item name."""
    cleaned = name.strip()
    if not cleaned or cleaned in (".", "..") or "/" in cleaned or "\\" in cleaned:
        raise ValueError("Enter a valid single file or folder name.")
    return cleaned


def _unique_local_path(path: Path) -> Path:
    """Return ``path`` or a numbered sibling if it already exists."""
    if not path.exists():
        return path
    stem = path.stem if path.suffix else path.name
    suffix = path.suffix
    counter = 2
    while True:
        candidate = path.with_name(f"{stem} ({counter}){suffix}")
        if not candidate.exists():
            return candidate
        counter += 1


@dataclass(frozen=True)
class DriveTransferItem:
    """One Drive item created/updated while sending a local path to Drive."""

    relative_path: str
    file_id: str
    name: str
    is_folder: bool


@dataclass(frozen=True)
class ReceivedDriveItem:
    """One local item created while receiving a Drive file/folder."""

    file_id: str
    name: str
    mime_type: str
    local_path: Path
    is_folder: bool


class DriveRemoteService:
    """Create, rename, move, trash and transfer Drive items through the API."""

    def __init__(
        self,
        config: Config,
        *,
        credentials_loader: Callable[[Config], Any] = load_credentials,
        client_factory: Callable[[Any], DriveClient] = DriveClient.from_credentials,
    ) -> None:
        self.config = config
        self._credentials_loader = credentials_loader
        self._client_factory = client_factory
        self._client: DriveClient | None = None

    def _ensure_client(self) -> DriveClient:
        if self._client is None:
            credentials = self._credentials_loader(self.config)
            self._client = self._client_factory(credentials)
        return self._client

    def create_folder(self, name: str, parent_id: str) -> str:
        folder_name = validate_item_name(name)
        return self._ensure_client().create_folder(folder_name, parent_id=parent_id)

    def create_file(self, name: str, parent_id: str) -> str:
        file_name = validate_item_name(name)
        mime_type = mimetypes.guess_type(file_name)[0] or "application/octet-stream"
        result = self._ensure_client().create_file(parent_id, file_name, mime_type)
        return str(result["id"])

    def rename(self, file_id: str, new_name: str) -> None:
        self._ensure_client().move_file(
            file_id, new_name=validate_item_name(new_name)
        )

    def move(
        self,
        file_id: str,
        destination_parent_id: str,
        *,
        new_name: str | None = None,
    ) -> None:
        client = self._ensure_client()
        current_parents = client.get_file_parents(file_id)
        remove_ids = [
            parent for parent in current_parents if parent != destination_parent_id
        ]
        already_there = destination_parent_id in current_parents
        if already_there and not remove_ids and new_name is None:
            return
        add_parent_id = None if already_there else destination_parent_id
        client.move_file(
            file_id,
            new_name=validate_item_name(new_name) if new_name is not None else None,
            add_parent_id=add_parent_id,
            remove_parent_id=",".join(remove_ids) if remove_ids else None,
        )

    def send_local_file_to_drive(
        self,
        local_path: Path,
        destination_folder_id: str,
        *,
        existing_file_id: str | None = None,
        existing_md5: str | None = None,
    ) -> str:
        """Move/upload a local file into a Drive folder and return its Drive ID.

        When the file is already mapped to a Drive item, its current content is
        synchronized first (if it changed) and the same Drive item is moved, so
        history and sharing are preserved. Otherwise a new Drive file is created.
        """
        path = Path(local_path)
        if not path.is_file():
            raise FileNotFoundError(f"Local file not found: {path}")
        mime_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        client = self._ensure_client()
        if existing_file_id:
            try:
                digest = compute_md5(path)
                if existing_md5 != digest:
                    client.update_file_content(existing_file_id, path, mime_type)
                self.move(
                    existing_file_id,
                    destination_folder_id,
                    new_name=path.name,
                )
                return existing_file_id
            except HttpError as exc:
                if _http_status(exc) != 404:
                    raise
                # The mapped Drive item disappeared; upload a fresh copy instead.
        result = client.upload_file(
            destination_folder_id, path, path.name, mime_type
        )
        return str(result["id"])

    def send_local_path_to_drive(
        self,
        local_path: Path,
        destination_folder_id: str,
        *,
        existing_items: Mapping[str, tuple[str, str | None, bool]] | None = None,
    ) -> list[DriveTransferItem]:
        """Send a local file or folder tree into a Drive folder.

        The local item is kept. ``existing_items`` maps local sub-paths relative
        to ``local_path`` (``""`` for the root) to ``(file_id, md5, is_folder)``
        so previously synced Drive items are updated/moved instead of duplicated.
        """
        path = Path(local_path)
        if not path.exists():
            raise FileNotFoundError(f"Local path not found: {path}")
        existing = dict(existing_items or {})
        results: list[DriveTransferItem] = []
        if path.is_file():
            entry = existing.get("")
            file_id = self.send_local_file_to_drive(
                path,
                destination_folder_id,
                existing_file_id=entry[0] if entry and not entry[2] else None,
                existing_md5=entry[1] if entry and not entry[2] else None,
            )
            results.append(
                DriveTransferItem(relative_path="", file_id=file_id, name=path.name, is_folder=False)
            )
            return results

        client = self._ensure_client()

        def send_folder(folder: Path, parent_id: str, subpath: str) -> str:
            entry = existing.get(subpath)
            folder_id: str | None = None
            if entry and entry[2]:
                folder_id = entry[0]
                try:
                    self.move(folder_id, parent_id, new_name=folder.name)
                except HttpError as exc:
                    if _http_status(exc) != 404:
                        raise
                    folder_id = None
            if folder_id is None:
                folder_id = client.create_folder(folder.name, parent_id=parent_id)
            results.append(
                DriveTransferItem(
                    relative_path=subpath,
                    file_id=folder_id,
                    name=folder.name,
                    is_folder=True,
                )
            )
            for child in sorted(folder.iterdir(), key=lambda item: item.name.lower()):
                if child.name.startswith("."):
                    continue
                child_subpath = f"{subpath}/{child.name}" if subpath else child.name
                if child.is_dir():
                    send_folder(child, folder_id, child_subpath)
                    continue
                if not child.is_file():
                    continue
                child_entry = existing.get(child_subpath)
                file_id = self.send_local_file_to_drive(
                    child,
                    folder_id,
                    existing_file_id=child_entry[0]
                    if child_entry and not child_entry[2]
                    else None,
                    existing_md5=child_entry[1]
                    if child_entry and not child_entry[2]
                    else None,
                )
                results.append(
                    DriveTransferItem(
                        relative_path=child_subpath,
                        file_id=file_id,
                        name=child.name,
                        is_folder=False,
                    )
                )
            return folder_id

        send_folder(path, destination_folder_id, "")
        return results

    def receive_from_drive(
        self,
        file_id: str,
        name: str,
        mime_type: str,
        destination_dir: Path,
    ) -> list[ReceivedDriveItem]:
        """Download/copy a Drive file or folder into ``destination_dir``.

        The Drive copy is kept. Google Docs/Sheets/Slides/Drawings are exported
        to Office/PNG formats; unsupported Google-native items raise ValueError.
        """
        destination = Path(destination_dir)
        if not destination.is_dir():
            raise NotADirectoryError(f"Local destination not found: {destination}")
        client = self._ensure_client()
        results: list[ReceivedDriveItem] = []

        def receive_folder(remote_id: str, folder_name: str, target_dir: Path) -> None:
            safe_name = validate_item_name(folder_name)
            target = target_dir / safe_name
            if target.exists() and not target.is_dir():
                target = _unique_local_path(target)
            target.mkdir(parents=True, exist_ok=True)
            results.append(
                ReceivedDriveItem(
                    file_id=remote_id,
                    name=safe_name,
                    mime_type=FOLDER_MIME_TYPE,
                    local_path=target,
                    is_folder=True,
                )
            )
            for child in client.list_folder_items(remote_id):
                child_id = str(child.get("id", ""))
                child_name = str(child.get("name", ""))
                child_mime = str(child.get("mimeType", "application/octet-stream"))
                if not child_id or not child_name:
                    continue
                if child_mime == FOLDER_MIME_TYPE:
                    receive_folder(child_id, child_name, target)
                else:
                    receive_file(child_id, child_name, child_mime, target)

        def receive_file(
            remote_id: str, file_name: str, item_mime: str, target_dir: Path
        ) -> None:
            safe_name = validate_item_name(file_name)
            export_mime: str | None = None
            if item_mime.startswith(_GOOGLE_APPS_PREFIX):
                export = _GOOGLE_EXPORTS.get(item_mime)
                if export is None:
                    raise ValueError(
                        f"Google Drive item '{safe_name}' cannot be downloaded "
                        "to the device."
                    )
                export_mime, extension = export
                if not safe_name.lower().endswith(extension):
                    safe_name += extension
            target = _unique_local_path(target_dir / safe_name)
            client.download_file(
                remote_id,
                target,
                export_mime_type=export_mime,
            )
            results.append(
                ReceivedDriveItem(
                    file_id=remote_id,
                    name=target.name,
                    mime_type=item_mime,
                    local_path=target,
                    is_folder=False,
                )
            )

        if mime_type == FOLDER_MIME_TYPE:
            receive_folder(file_id, name, destination)
        else:
            receive_file(file_id, name, mime_type, destination)
        return results

    def copy_item(
        self,
        file_id: str,
        name: str,
        is_folder: bool,
        destination_parent_id: str,
    ) -> str:
        """Copy a Drive file or folder tree into ``destination_parent_id``."""
        client = self._ensure_client()
        safe_name = validate_item_name(name)
        if not is_folder:
            result = client.copy_file(file_id, safe_name, destination_parent_id)
            return str(result["id"])
        new_folder_id = client.create_folder(
            safe_name, parent_id=destination_parent_id
        )
        children = sorted(
            client.list_folder_items(file_id),
            key=lambda child: (
                str(child.get("name", "")).lower(),
                str(child.get("id", "")),
            ),
        )
        for child in children:
            child_id = str(child.get("id", ""))
            child_name = str(child.get("name", ""))
            child_mime = str(child.get("mimeType", "application/octet-stream"))
            if not child_id or not child_name:
                continue
            self.copy_item(
                child_id,
                child_name,
                child_mime == FOLDER_MIME_TYPE,
                new_folder_id,
            )
        return new_folder_id

    def delete(self, file_id: str) -> None:
        """Move a Drive item (and its contents) to the Google Drive trash."""
        self._ensure_client().trash_file(file_id)
