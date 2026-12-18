"""Filesystem event handling and sequential background upload worker."""

from __future__ import annotations

import logging
import queue
import threading
from pathlib import Path
from typing import Callable, Iterable

from watchdog.events import FileSystemEventHandler

from .files import is_ignored

logger = logging.getLogger(__name__)

_STOP = object()


class NewFileHandler(FileSystemEventHandler):
    """Forwards newly created or moved-in files to a callback."""

    def __init__(self, on_file: Callable[[Path], None], *, ignored_suffixes: Iterable[str] = ()) -> None:
        super().__init__()
        self._on_file = on_file
        self._ignored_suffixes = tuple(ignored_suffixes)

    def _accept(self, raw_path: str) -> None:
        path = Path(raw_path)
        if path.is_dir() or is_ignored(path, self._ignored_suffixes):
            return
        self._on_file(path)

    def on_created(self, event) -> None:
        if not event.is_directory:
            self._accept(event.src_path)

    def on_moved(self, event) -> None:
        # Covers files that arrive via rename (e.g. downloads going .part -> final).
        if not event.is_directory:
            self._accept(event.dest_path)


class UploadWorker:
    """Processes submitted paths sequentially on a single background thread."""

    def __init__(self, process: Callable[[Path], object]) -> None:
        self._process = process
        self._queue: "queue.Queue[Path | object]" = queue.Queue()
        self._thread = threading.Thread(target=self._run, name="upload-worker", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def submit(self, path: Path) -> None:
        self._queue.put(path)

    def close(self, timeout: float = 10.0) -> None:
        """Process already queued items and stop the worker thread."""
        self._queue.put(_STOP)
        self._queue.join()
        self._thread.join(timeout=timeout)

    def _run(self) -> None:
        while True:
            item = self._queue.get()
            try:
                if item is _STOP:
                    return
                try:
                    self._process(item)  # type: ignore[arg-type]
                except Exception:
                    logger.exception("Unexpected error while processing %s", item)
            finally:
                self._queue.task_done()
