"""Remote folder index and duplicate-aware, numbered uploads."""

from __future__ import annotations

import logging
import mimetypes
import time
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

from googleapiclient.errors import HttpError

from .drive import DriveClient
from .files import compute_md5
from .naming import NamingScheme

logger = logging.getLogger(__name__)


class UploadStatus(str, Enum):
    UPLOADED = "uploaded"
    DUPLICATE = "duplicate"
    DRY_RUN = "dry_run"
    FAILED = "failed"


@dataclass(frozen=True)
class UploadResult:
    status: UploadStatus
    source: Path
    remote_name: str | None = None
    file_id: str | None = None
    duplicate_of: str | None = None


class RemoteIndex:
    """In-memory view of the files already stored in one Drive folder."""

    def __init__(self, naming_scheme: NamingScheme) -> None:
        self._naming = naming_scheme
        self._name_by_hash: dict[str, str] = {}
        self._used_names: set[str] = set()
        self._next_index = 1

    @classmethod
    def load(cls, client: DriveClient, folder_id: str, naming_scheme: NamingScheme) -> "RemoteIndex":
        index = cls(naming_scheme)
        index.rebuild(client.list_folder_files(folder_id))
        return index

    def rebuild(self, files: Iterable[Mapping[str, Any]]) -> None:
        self._name_by_hash.clear()
        self._used_names.clear()
        highest = 0
        for item in files:
            name = str(item["name"])
            self.register(name, item.get("md5Checksum"))
            parsed = self._naming.parse_index(name)
            if parsed is not None and parsed > highest:
                highest = parsed
        self._next_index = highest + 1

    def register(self, name: str, md5: str | None) -> None:
        self._used_names.add(name)
        if md5:
            self._name_by_hash.setdefault(md5, name)

    def duplicate_of(self, md5: str) -> str | None:
        """Return the existing remote name with this checksum, if any."""
        return self._name_by_hash.get(md5)

    def allocate_name(self, suffix: str) -> str:
        """Return the next free numbered filename for ``suffix``."""
        index = self._next_index
        while True:
            candidate = self._naming.format(index, suffix)
            if candidate not in self._used_names:
                self._next_index = index + 1
                return candidate
            index += 1


class DriveUploader:
    """Uploads local files to a Drive folder, skipping duplicates and retrying failures."""

    def __init__(
        self,
        client: DriveClient,
        folder_id: str,
        index: RemoteIndex,
        *,
        max_retries: int = 3,
        retry_backoff: float = 2.0,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._client = client
        self._folder_id = folder_id
        self._index = index
        self._max_retries = max_retries
        self._retry_backoff = retry_backoff
        self._sleep = sleep

    def upload(self, path: Path, *, dry_run: bool = False) -> UploadResult:
        """Upload ``path`` unless its content already exists in the Drive folder."""
        md5 = compute_md5(path)
        duplicate_of = self._index.duplicate_of(md5)
        if duplicate_of is not None:
            logger.info("Skipped (already in Drive as %s): %s", duplicate_of, path.name)
            return UploadResult(
                UploadStatus.DUPLICATE,
                path,
                remote_name=duplicate_of,
                duplicate_of=duplicate_of,
            )

        remote_name = self._index.allocate_name(path.suffix)
        if dry_run:
            logger.info("[dry-run] Would upload %s -> %s", path.name, remote_name)
            self._index.register(remote_name, md5)
            return UploadResult(UploadStatus.DRY_RUN, path, remote_name=remote_name)

        mime_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        for attempt in range(1, self._max_retries + 1):
            try:
                result = self._client.upload_file(
                    self._folder_id, path, remote_name, mime_type
                )
            except (HttpError, OSError) as exc:
                logger.warning(
                    "Attempt %d/%d failed for %s: %s",
                    attempt,
                    self._max_retries,
                    path.name,
                    exc,
                )
                if attempt < self._max_retries:
                    self._sleep(self._retry_backoff ** attempt)
            else:
                logger.info(
                    "Uploaded: %s -> %s (id=%s)",
                    path.name,
                    result["name"],
                    result["id"],
                )
                self._index.register(result["name"], md5)
                return UploadResult(
                    UploadStatus.UPLOADED,
                    path,
                    remote_name=result["name"],
                    file_id=result["id"],
                )

        logger.error("Failed to upload %s after %d attempt(s)", path.name, self._max_retries)
        return UploadResult(UploadStatus.FAILED, path, remote_name=remote_name)
