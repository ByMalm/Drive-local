"""Thin wrapper around the Google Drive v3 API."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Iterator

from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaFileUpload, MediaIoBaseDownload

from .state import StateStore

logger = logging.getLogger(__name__)

FOLDER_MIME_TYPE = "application/vnd.google-apps.folder"
DEFAULT_FILE_FIELDS = "id,name,md5Checksum"
INVENTORY_FILE_FIELDS = (
    "id,name,mimeType,parents,size,md5Checksum,modifiedTime,webViewLink,trashed"
)


def _escape_query_value(value: str) -> str:
    return value.replace("\\", "\\\\").replace("'", "\\'")


class DriveClient:
    """Minimal Drive API surface needed to list, find and upload files."""

    def __init__(self, service: Any) -> None:
        self._service = service

    @classmethod
    def from_credentials(cls, credentials: Credentials) -> "DriveClient":
        service = build("drive", "v3", credentials=credentials, cache_discovery=False)
        return cls(service)

    def iter_files(
        self,
        query: str,
        fields: str = DEFAULT_FILE_FIELDS,
        extra_params: dict[str, Any] | None = None,
    ) -> Iterator[dict[str, Any]]:
        """Yield all files matching ``query``, handling pagination."""
        page_token: str | None = None
        while True:
            params: dict[str, Any] = {
                "q": query,
                "fields": f"nextPageToken, files({fields})",
                "pageSize": 1000,
                "pageToken": page_token,
            }
            if extra_params:
                params.update(extra_params)
            response = self._service.files().list(**params).execute()
            yield from response.get("files", [])
            page_token = response.get("nextPageToken")
            if not page_token:
                return

    def list_all_items(self) -> list[dict[str, Any]]:
        """Return metadata for every non-trashed item in the user's Google Drive."""
        return list(
            self.iter_files(
                "trashed = false",
                fields=INVENTORY_FILE_FIELDS,
                extra_params={
                    "corpora": "allDrives",
                    "includeItemsFromAllDrives": True,
                    "supportsAllDrives": True,
                },
            )
        )

    def get_root_folder_id(self) -> str:
        """Return the real Drive root folder ID for the authenticated user."""
        response = (
            self._service.files()
            .get(fileId="root", fields="id")
            .execute()
        )
        return str(response["id"])

    def get_changes_start_token(self) -> str:
        """Return a fresh Drive changes page token."""
        response = self._service.changes().getStartPageToken().execute()
        return str(response["startPageToken"])

    def list_changes(self, page_token: str) -> tuple[list[dict[str, Any]], str]:
        """Return ``(changes, new_token)`` for everything after ``page_token``."""
        changes: list[dict[str, Any]] = []
        token = page_token
        while True:
            response = (
                self._service.changes()
                .list(
                    pageToken=token,
                    pageSize=1000,
                    fields=(
                        "nextPageToken, newStartPageToken, "
                        f"changes(changeType, fileId, removed, file({INVENTORY_FILE_FIELDS}))"
                    ),
                    includeRemoved=True,
                    includeCorpusRemovals=True,
                    includeItemsFromAllDrives=True,
                    supportsAllDrives=True,
                )
                .execute()
            )
            changes.extend(response.get("changes", []))
            next_token = response.get("nextPageToken")
            if next_token:
                token = str(next_token)
                continue
            final_token = response.get("newStartPageToken") or token
            return changes, str(final_token)

    def list_folder_files(self, folder_id: str) -> list[dict[str, Any]]:
        """Return the non-trashed files directly inside ``folder_id``."""
        query = (
            f"'{_escape_query_value(folder_id)}' in parents and trashed = false"
            f" and mimeType != '{FOLDER_MIME_TYPE}'"
        )
        return list(self.iter_files(query))

    def list_folder_items(self, folder_id: str) -> list[dict[str, Any]]:
        """Return all non-trashed files and subfolders directly inside ``folder_id``."""
        query = f"'{_escape_query_value(folder_id)}' in parents and trashed = false"
        return list(self.iter_files(query, fields="id,name,mimeType,md5Checksum"))

    def find_folder(self, name: str) -> str | None:
        """Find a non-trashed folder by name, preferring one at the root of My Drive."""
        escaped = _escape_query_value(name)
        base = (
            f"name = '{escaped}' and mimeType = '{FOLDER_MIME_TYPE}' and trashed = false"
        )
        for extra in (" and 'root' in parents", ""):
            response = (
                self._service.files()
                .list(q=base + extra, fields="files(id,name)", pageSize=10)
                .execute()
            )
            folders = response.get("files", [])
            if folders:
                return folders[0]["id"]
        return None

    def get_folder_metadata(self, folder_id: str) -> dict[str, Any] | None:
        """Return basic metadata for a folder, or ``None`` if it cannot be read."""
        try:
            return (
                self._service.files()
                .get(fileId=folder_id, fields="id,name,trashed")
                .execute()
            )
        except HttpError as exc:
            logger.debug("Could not read folder %s: %s", folder_id, exc)
            return None

    def get_file_parents(self, file_id: str) -> list[str]:
        """Return the IDs of the Drive folders that currently contain ``file_id``."""
        metadata = (
            self._service.files()
            .get(fileId=file_id, fields="id,parents")
            .execute()
        )
        return [str(parent) for parent in metadata.get("parents", [])]

    def create_file(
        self,
        parent_id: str,
        name: str,
        mime_type: str = "application/octet-stream",
    ) -> dict[str, Any]:
        """Create an empty binary/text Drive file inside ``parent_id``."""
        metadata = {
            "name": name,
            "parents": [parent_id],
            "mimeType": mime_type,
        }
        return (
            self._service.files()
            .create(body=metadata, fields="id,name,mimeType")
            .execute()
        )

    def create_folder(self, name: str, parent_id: str | None = None) -> str:
        """Create a folder (inside ``parent_id`` or at My Drive root) and return its ID."""
        metadata: dict[str, Any] = {"name": name, "mimeType": FOLDER_MIME_TYPE}
        if parent_id is not None:
            metadata["parents"] = [parent_id]
        result = self._service.files().create(body=metadata, fields="id").execute()
        return result["id"]

    def upload_file(
        self,
        folder_id: str,
        path: Path,
        remote_name: str,
        mime_type: str,
    ) -> dict[str, Any]:
        """Upload ``path`` into ``folder_id`` under ``remote_name`` (resumable)."""
        media = MediaFileUpload(str(path), mimetype=mime_type, resumable=True)
        metadata = {"name": remote_name, "parents": [folder_id]}
        return (
            self._service.files()
            .create(body=metadata, media_body=media, fields="id,name")
            .execute()
        )

    def update_file_content(
        self,
        file_id: str,
        path: Path,
        mime_type: str,
    ) -> dict[str, Any]:
        """Replace the content of an existing Drive file."""
        media = MediaFileUpload(str(path), mimetype=mime_type, resumable=True)
        return (
            self._service.files()
            .update(fileId=file_id, media_body=media, fields="id,name")
            .execute()
        )

    def download_file(
        self,
        file_id: str,
        destination: Path,
        *,
        export_mime_type: str | None = None,
    ) -> None:
        """Download a Drive file to ``destination``.

        Google-native documents (Docs/Sheets/Slides) must be exported and pass
        an explicit ``export_mime_type``; regular files use ``get_media``.
        """
        destination.parent.mkdir(parents=True, exist_ok=True)
        if export_mime_type:
            request = self._service.files().export_media(
                fileId=file_id, mimeType=export_mime_type
            )
        else:
            request = self._service.files().get_media(fileId=file_id)
        with destination.open("wb") as handle:
            downloader = MediaIoBaseDownload(handle, request)
            done = False
            while not done:
                _, done = downloader.next_chunk()

    def move_file(
        self,
        file_id: str,
        *,
        new_name: str | None = None,
        add_parent_id: str | None = None,
        remove_parent_id: str | None = None,
    ) -> dict[str, Any]:
        """Rename and/or move a Drive file or folder."""
        body: dict[str, Any] = {}
        if new_name is not None:
            body["name"] = new_name
        kwargs: dict[str, Any] = {"fileId": file_id, "body": body, "fields": "id,name"}
        if add_parent_id is not None:
            kwargs["addParents"] = add_parent_id
        if remove_parent_id is not None:
            kwargs["removeParents"] = remove_parent_id
        return self._service.files().update(**kwargs).execute()

    def copy_file(
        self,
        file_id: str,
        name: str | None = None,
        parent_id: str | None = None,
    ) -> dict[str, Any]:
        """Create a Drive copy of a file inside ``parent_id``."""
        body: dict[str, Any] = {}
        if name is not None:
            body["name"] = name
        if parent_id is not None:
            body["parents"] = [parent_id]
        return (
            self._service.files()
            .copy(fileId=file_id, body=body, fields="id,name,mimeType")
            .execute()
        )

    def trash_file(self, file_id: str) -> None:
        """Move a Drive file or folder (and its contents) to the Drive trash."""
        self._service.files().update(
            fileId=file_id, body={"trashed": True}, fields="id"
        ).execute()


def resolve_target_folder(client: DriveClient, folder_name: str, state: StateStore) -> str:
    """Return the destination folder ID, reusing cached state when still valid."""
    cached_id = state.get_folder_id()
    if cached_id:
        metadata = client.get_folder_metadata(cached_id)
        if (
            metadata
            and str(metadata.get("name", "")).lower() == folder_name.lower()
            and not metadata.get("trashed")
        ):
            return cached_id
        logger.warning("Stored folder id %s is no longer valid; looking it up again.", cached_id)

    folder_id = client.find_folder(folder_name)
    if folder_id:
        logger.info("Using existing Drive folder '%s' (id=%s).", folder_name, folder_id)
    else:
        folder_id = client.create_folder(folder_name)
        logger.info("Created Drive folder '%s' (id=%s).", folder_name, folder_id)

    state.set_folder_id(folder_id)
    return folder_id
