"""Internet connectivity detection for fast offline/online transitions."""

from __future__ import annotations

import logging
import socket
import threading
from typing import Callable

logger = logging.getLogger(__name__)


def check_internet(host: str = "drive.googleapis.com", port: int = 443, timeout: float = 1.0) -> bool:
    """Return True if a TCP connection to ``host:port`` can be opened quickly."""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


class ConnectivityMonitor:
    """Polls connectivity in a background thread and notifies listeners on changes."""

    def __init__(
        self,
        *,
        host: str = "drive.googleapis.com",
        port: int = 443,
        timeout: float = 1.0,
        interval: float = 1.5,
        checker: Callable[[], bool] | None = None,
    ) -> None:
        self._checker = checker or (lambda: check_internet(host, port, timeout))
        self._interval = interval
        self._listeners: list[Callable[[bool], None]] = []
        self._stop_event = threading.Event()
        self._thread = threading.Thread(
            target=self._run, name="connectivity-monitor", daemon=True
        )
        self._lock = threading.Lock()
        self._online: bool | None = None

    @property
    def online(self) -> bool | None:
        with self._lock:
            return self._online

    def add_listener(self, callback: Callable[[bool], None]) -> None:
        self._listeners.append(callback)

    def start(self) -> None:
        self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        self._stop_event.set()
        self._thread.join(timeout=timeout)

    def check_now(self) -> bool:
        """Run a connectivity check immediately and notify listeners if the state changed."""
        try:
            online = bool(self._checker())
        except Exception:  # pragma: no cover - defensive
            logger.debug("Connectivity check failed unexpectedly", exc_info=True)
            online = False

        with self._lock:
            changed = online != self._online
            self._online = online

        if changed:
            logger.info("Network status: %s", "online" if online else "offline")
            for listener in list(self._listeners):
                try:
                    listener(online)
                except Exception:  # pragma: no cover - defensive
                    logger.exception("Connectivity listener failed")
        return online

    def _run(self) -> None:
        while not self._stop_event.is_set():
            self.check_now()
            self._stop_event.wait(self._interval)
