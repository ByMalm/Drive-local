"""Internal clipboard state for cut/copy/paste operations in the GUI."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Mapping, Sequence

ClipboardMode = Literal["cut", "copy"]
ClipboardSource = Literal["local", "drive"]


@dataclass(frozen=True)
class TransferClipboard:
    """Snapshot of items selected for a cut or copy operation."""

    mode: ClipboardMode
    source: ClipboardSource
    paths: tuple[Path, ...] = ()
    items: tuple[dict[str, Any], ...] = ()

    @property
    def is_cut(self) -> bool:
        return self.mode == "cut"

    @property
    def is_copy(self) -> bool:
        return self.mode == "copy"

    @property
    def count(self) -> int:
        return len(self.paths) if self.source == "local" else len(self.items)

    @classmethod
    def for_local(cls, mode: ClipboardMode, paths: Sequence[Path]) -> "TransferClipboard":
        return cls(mode=mode, source="local", paths=tuple(Path(path) for path in paths))

    @classmethod
    def for_drive(
        cls, mode: ClipboardMode, items: Sequence[Mapping[str, Any]]
    ) -> "TransferClipboard":
        copied = tuple(
            {
                "file_id": str(item.get("file_id", "")),
                "name": str(item.get("name", "")),
                "is_folder": bool(item.get("is_folder")),
                "mime_type": str(item.get("mime_type") or ""),
            }
            for item in items
            if str(item.get("file_id", "")) and str(item.get("name", ""))
        )
        return cls(mode=mode, source="drive", items=copied)
