"""Thin wrapper around the Google Drive v3 API."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Iterator

from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaFileUpload

from .state import StateStore

logger = logging.getLogger(__name__)

FOLDER_MIME_TYPE = "application/vnd.google-apps.folder"
DEFAULT_FILE_FIELDS = "id,name,md5Checksum"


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

    def iter_files(self, query: str, fields: str = DEFAULT_FILE_FIELDS) -> Iterator[dict[str, Any]]:
        """Yield all files matching ``query``, handling pagination."""
        page_token: str | None = None
        while True:
            response = (
                self._service.files()
                .list(
                    q=query,
                    fields=f"nextPageToken, files({fields})",
                    pageSize=1000,
                    pageToken=page_token,
                )
                .execute()
            )
            yield from response.get("files", [])
            page_token = response.get("nextPageToken")
            if not page_token:
                return

    def list_folder_files(self, folder_id: str) -> list[dict[str, Any]]:
        """Return the non-trashed files directly inside ``folder_id``."""
        query = (
            f"'{_escape_query_value(folder_id)}' in parents and trashed = false"
            f" and mimeType != '{FOLDER_MIME_TYPE}'"
        )
        return list(self.iter_files(query))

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

    def create_folder(self, name: str) -> str:
        """Create a new folder at the root of My Drive and return its ID."""
        metadata = {"name": name, "mimeType": FOLDER_MIME_TYPE}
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
