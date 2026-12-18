"""High-level synchronization service tying the components together."""

from __future__ import annotations

import logging
from pathlib import Path

from google.oauth2.credentials import Credentials
from watchdog.observers import Observer

from .auth import load_credentials
from .config import Config
from .drive import DriveClient, resolve_target_folder
from .files import iter_local_files
from .naming import NamingScheme
from .stability import wait_until_stable
from .state import StateStore
from .uploader import DriveUploader, RemoteIndex, UploadResult
from .watcher import NewFileHandler, UploadWorker

logger = logging.getLogger(__name__)


class SyncService:
    """Coordinates authentication, folder resolution, initial sync and live watching."""

    def __init__(
        self,
        config: Config,
        client: DriveClient,
        folder_id: str,
        uploader: DriveUploader,
    ) -> None:
        self.config = config
        self.client = client
        self.folder_id = folder_id
        self.uploader = uploader

    @classmethod
    def create(cls, config: Config, credentials: Credentials | None = None) -> "SyncService":
        credentials = credentials or load_credentials(config)
        client = DriveClient.from_credentials(credentials)
        state = StateStore(config.state_file)
        folder_id = resolve_target_folder(client, config.drive_folder_name, state)
        naming = NamingScheme(config.filename_template)
        index = RemoteIndex.load(client, folder_id, naming)
        uploader = DriveUploader(
            client,
            folder_id,
            index,
            max_retries=config.max_retries,
            retry_backoff=config.retry_backoff,
        )
        return cls(config, client, folder_id, uploader)

    def process_file(self, path: Path, *, dry_run: bool = False) -> UploadResult | None:
        """Wait for a file to stabilize and upload it if needed."""
        if not wait_until_stable(
            path,
            checks=self.config.stable_checks,
            interval=self.config.stable_interval,
            timeout=self.config.stable_timeout,
        ):
            logger.warning("File skipped (disappeared or did not stabilize): %s", path)
            return None
        return self.uploader.upload(path, dry_run=dry_run)

    def sync_existing_files(self, *, dry_run: bool = False) -> None:
        """Upload files already present in the local folder, skipping duplicates."""
        files = iter_local_files(self.config.local_dir, self.config.ignored_suffixes)
        logger.info("Checking %d local file(s) in %s...", len(files), self.config.local_dir)
        for path in files:
            self.process_file(path, dry_run=dry_run)

    def watch(self) -> None:
        """Watch the local folder and upload new files until interrupted."""
        worker = UploadWorker(lambda path: self.process_file(path))
        worker.start()
        handler = NewFileHandler(worker.submit, ignored_suffixes=self.config.ignored_suffixes)
        observer = Observer()
        observer.schedule(handler, str(self.config.local_dir), recursive=False)
        observer.start()
        logger.info(
            "Watching %s -> Drive/%s (Ctrl+C to stop)",
            self.config.local_dir,
            self.config.drive_folder_name,
        )
        try:
            while observer.is_alive():
                observer.join(timeout=1.0)
        except KeyboardInterrupt:
            logger.info("Stopping...")
        finally:
            observer.stop()
            observer.join()
            worker.close()
