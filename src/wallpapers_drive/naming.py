"""Numbered file naming scheme used for files stored in Google Drive."""

from __future__ import annotations

import re
from typing import Iterable

_TOKEN_RE = re.compile(r"\{index(?::[^}]*)?\}|\{suffix\}")


class NamingScheme:
    """Formats and recognizes numbered names such as ``01-Wallpaper.png``.

    The template understands two placeholders:

    - ``{index}`` (optionally with a format spec, e.g. ``{index:02d}``)
    - ``{suffix}`` (the original file extension, lowercased, including the dot)
    """

    def __init__(self, template: str = "{index:02d}-Wallpaper{suffix}") -> None:
        if "{index" not in template:
            raise ValueError("Filename template must contain an {index} placeholder")
        self.template = template
        self._regex = self._compile(template)
        self.format(1, ".png")  # Fail fast on invalid format placeholders.

    @staticmethod
    def _compile(template: str) -> re.Pattern[str]:
        parts: list[str] = []
        position = 0
        for match in _TOKEN_RE.finditer(template):
            parts.append(re.escape(template[position:match.start()]))
            token = match.group(0)
            if token.startswith("{index"):
                parts.append(r"(?P<index>\d+)")
            else:
                parts.append(r"(?P<suffix>\.[^.]+)?")
            position = match.end()
        parts.append(re.escape(template[position:]))
        try:
            return re.compile("^" + "".join(parts) + "$")
        except re.error as exc:  # pragma: no cover - defensive
            raise ValueError(f"Invalid filename template: {template!r}") from exc

    def format(self, index: int, suffix: str) -> str:
        """Return the remote filename for ``index`` and ``suffix``."""
        try:
            return self.template.format(index=index, suffix=suffix.lower())
        except (KeyError, IndexError, ValueError) as exc:
            raise ValueError(f"Invalid filename template: {self.template!r}") from exc

    def parse_index(self, name: str) -> int | None:
        """Return the numeric index encoded in ``name``, or ``None`` if it does not match."""
        match = self._regex.match(name)
        return int(match.group("index")) if match else None

    def max_index(self, names: Iterable[str]) -> int:
        """Return the highest index found among ``names`` (0 if none match)."""
        highest = 0
        for name in names:
            index = self.parse_index(name)
            if index is not None and index > highest:
                highest = index
        return highest
