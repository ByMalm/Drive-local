"""Local filesystem helpers: content hashing and file filtering."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Iterable


def compute_md5(path: Path, chunk_size: int = 1024 * 1024) -> str:
    """Compute the MD5 checksum of a file by streaming it in chunks."""
    digest = hashlib.md5()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(chunk_size), b""):
            digest.update(chunk)
    return digest.hexdigest()


def is_ignored(path: Path, ignored_suffixes: Iterable[str]) -> bool:
    """Return True if ``path`` is a hidden file or has an ignored suffix."""
    suffixes = {str(suffix).lower() for suffix in ignored_suffixes}
    return path.name.startswith(".") or path.suffix.lower() in suffixes


def iter_local_files(directory: Path, ignored_suffixes: Iterable[str]) -> list[Path]:
    """Return the relevant files in ``directory``, sorted by name."""
    suffixes = {str(suffix).lower() for suffix in ignored_suffixes}
    files = [
        path
        for path in directory.iterdir()
        if path.is_file()
        and not path.name.startswith(".")
        and path.suffix.lower() not in suffixes
    ]
    return sorted(files)
