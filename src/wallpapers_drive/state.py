"""Small persistent store for the Drive folder ID."""

from __future__ import annotations

import json
from pathlib import Path

_STATE_KEY = "folder_id"


class StateStore:
    """Reads and writes the cached destination folder ID as JSON."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def get_folder_id(self) -> str | None:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        value = data.get(_STATE_KEY) if isinstance(data, dict) else None
        return value if isinstance(value, str) and value else None

    def set_folder_id(self, folder_id: str) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps({_STATE_KEY: folder_id}, indent=2) + "\n"
        temp_path = self.path.with_name(self.path.name + ".tmp")
        temp_path.write_text(payload, encoding="utf-8")
        temp_path.replace(self.path)
