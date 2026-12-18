"""Wait until a file stops growing before uploading it."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Callable


def wait_until_stable(
    path: Path,
    *,
    checks: int = 2,
    interval: float = 1.0,
    timeout: float = 120.0,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> bool:
    """Wait until ``path`` has a non-zero size that stays unchanged for ``checks`` reads.

    Returns ``False`` if the file disappears or does not stabilize before ``timeout``.
    """
    deadline = clock() + timeout
    last_size = -1
    stable_count = 0

    while clock() < deadline:
        try:
            size = path.stat().st_size
        except (FileNotFoundError, OSError):
            return False

        if size == last_size and size > 0:
            stable_count += 1
            if stable_count >= checks:
                return True
        else:
            stable_count = 0
            last_size = size

        sleep(interval)

    return False
