"""Local filesystem helpers: content hashing and file filtering."""

from __future__ import annotations

import hashlib
import shutil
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


def unique_path(path: Path) -> Path:
    """Return ``path`` or the first free numbered sibling (``name (2).ext``)."""
    candidate = Path(path)
    if not candidate.exists():
        return candidate
    suffix = candidate.suffix
    stem = candidate.name[: -len(suffix)] if suffix else candidate.name
    counter = 2
    while True:
        numbered = candidate.with_name(f"{stem} ({counter}){suffix}")
        if not numbered.exists():
            return numbered
        counter += 1


def copy_local_entry(source: Path, destination_dir: Path) -> Path:
    """Copy a local file or folder into ``destination_dir`` with a unique name."""
    source = Path(source)
    target = unique_path(Path(destination_dir) / source.name)
    if source.is_dir():
        shutil.copytree(source, target)
    elif source.is_file():
        shutil.copy2(source, target)
    else:
        raise FileNotFoundError(f"Local path not found: {source}")
    return target
