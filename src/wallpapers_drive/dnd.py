"""Drag-and-drop widgets and MIME helpers for the desktop interface."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from PySide6.QtCore import QMimeData, QPoint, QRect, Qt, Signal
from PySide6.QtGui import (
    QColor,
    QDrag,
    QDragEnterEvent,
    QDragLeaveEvent,
    QDragMoveEvent,
    QDropEvent,
    QIcon,
    QPainter,
    QPen,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QListWidget,
    QListWidgetItem,
    QStyle,
    QTabBar,
    QTreeView,
    QTreeWidget,
)

LOCAL_PATH_MIME = "application/x-wallpapers-drive-local-path"
DRIVE_ITEM_MIME = "application/x-wallpapers-drive-item"
LOCAL_PATHS_MIME = "application/x-wallpapers-drive-local-paths"
DRIVE_ITEMS_MIME = "application/x-wallpapers-drive-items"

# Item data roles used by the Google Drive tree (kept stable across versions).
DRIVE_ID_ROLE = 256
DRIVE_URL_ROLE = 257
DRIVE_IS_FOLDER_ROLE = 258
DRIVE_MIME_ROLE = 259

PLACE_ROLE = 260
PLACE_FOLDER_KEY_ROLE = 261
PLACE_DEPTH_ROLE = 262
PLACE_NAME_ROLE = 263

LOCAL_FOLDER_PLACE_PREFIX = "local-folder:"
DRIVE_FOLDER_PLACE_PREFIX = "drive-folder:"

FolderChildrenProvider = Callable[[str | None], Sequence[tuple[str, str]]]


def format_place_destination(section: str, folder_key: str | None = None) -> str:
    """Encode a Places drop destination as a stable string key."""
    if not folder_key:
        return "drive" if section == "drive" else "local"
    if section == "drive":
        return f"{DRIVE_FOLDER_PLACE_PREFIX}{folder_key}"
    return f"{LOCAL_FOLDER_PLACE_PREFIX}{folder_key}"


def parse_place_destination(destination: str) -> tuple[str, str | None]:
    """Decode a Places drop destination into (section, folder key/path)."""
    if destination == "drive":
        return "drive", None
    if destination.startswith(DRIVE_FOLDER_PLACE_PREFIX):
        return "drive", destination[len(DRIVE_FOLDER_PLACE_PREFIX):]
    if destination.startswith(LOCAL_FOLDER_PLACE_PREFIX):
        return "local", destination[len(LOCAL_FOLDER_PLACE_PREFIX):]
    if destination and destination != "local":
        # Backward compatibility: a raw local folder path.
        return "local", destination
    return "local", None


def encode_local_path_mime(path: Path) -> QMimeData:
    mime = QMimeData()
    mime.setData(LOCAL_PATH_MIME, str(path).encode("utf-8"))
    return mime


def encode_drive_item_mime(
    file_id: str,
    name: str,
    is_folder: bool,
    mime_type: str = "",
) -> QMimeData:
    mime = QMimeData()
    payload = {
        "file_id": file_id,
        "name": name,
        "is_folder": bool(is_folder),
        "mime_type": mime_type,
    }
    mime.setData(DRIVE_ITEM_MIME, json.dumps(payload).encode("utf-8"))
    return mime


def parse_local_path_mime(mime: QMimeData) -> Path | None:
    if not mime.hasFormat(LOCAL_PATH_MIME):
        return None
    raw = bytes(mime.data(LOCAL_PATH_MIME)).decode("utf-8", errors="replace").strip()
    return Path(raw) if raw else None


def parse_drive_item_mime(mime: QMimeData) -> dict[str, Any] | None:
    if not mime.hasFormat(DRIVE_ITEM_MIME):
        return None
    try:
        raw = bytes(mime.data(DRIVE_ITEM_MIME)).decode("utf-8")
        payload = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    return _normalize_drive_item(payload)


def _normalize_drive_item(payload: Any) -> dict[str, Any] | None:
    if not isinstance(payload, Mapping):
        return None
    file_id = payload.get("file_id")
    name = payload.get("name")
    if not file_id or not name:
        return None
    return {
        "file_id": str(file_id),
        "name": str(name),
        "is_folder": bool(payload.get("is_folder")),
        "mime_type": str(payload.get("mime_type") or ""),
    }


def encode_local_paths_mime(paths: list[Path]) -> QMimeData:
    mime = QMimeData()
    payload = [str(path) for path in paths]
    mime.setData(LOCAL_PATHS_MIME, json.dumps(payload).encode("utf-8"))
    return mime


def parse_local_paths_mime(mime: QMimeData) -> list[Path]:
    if not mime.hasFormat(LOCAL_PATHS_MIME):
        single = parse_local_path_mime(mime)
        return [single] if single is not None else []
    try:
        raw = bytes(mime.data(LOCAL_PATHS_MIME)).decode("utf-8")
        payload = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return []
    if not isinstance(payload, list):
        return []
    return [Path(str(value)) for value in payload if str(value).strip()]


def encode_drive_items_mime(items: list[Mapping[str, Any]]) -> QMimeData:
    mime = QMimeData()
    payload = [
        {
            "file_id": str(item.get("file_id", "")),
            "name": str(item.get("name", "")),
            "is_folder": bool(item.get("is_folder")),
            "mime_type": str(item.get("mime_type") or ""),
        }
        for item in items
    ]
    mime.setData(DRIVE_ITEMS_MIME, json.dumps(payload).encode("utf-8"))
    return mime


def parse_drive_items_mime(mime: QMimeData) -> list[dict[str, Any]]:
    if not mime.hasFormat(DRIVE_ITEMS_MIME):
        single = parse_drive_item_mime(mime)
        return [single] if single is not None else []
    try:
        raw = bytes(mime.data(DRIVE_ITEMS_MIME)).decode("utf-8")
        payload = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return []
    if not isinstance(payload, list):
        return []
    return [
        normalized
        for value in payload
        if (normalized := _normalize_drive_item(value)) is not None
    ]


def _mime_accepted(mime: QMimeData) -> bool:
    return bool(parse_local_paths_mime(mime) or parse_drive_items_mime(mime))


def _set_drop_rect(widget, rect: QRect) -> None:
    """Store the highlighted drop target and repaint only when it changes."""
    normalized = QRect(rect) if rect.isValid() else QRect()
    previous = getattr(widget, "_drop_rect", QRect())
    if previous == normalized:
        return
    widget._drop_rect = normalized
    widget.viewport().update()


def _paint_drop_rect(widget) -> None:
    rect = getattr(widget, "_drop_rect", QRect())
    if not rect.isValid():
        return
    painter = QPainter(widget.viewport())
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.setPen(QPen(QColor(25, 118, 210), 2))
    painter.setBrush(QColor(25, 118, 210, 45))
    painter.drawRoundedRect(rect.adjusted(1, 1, -2, -2), 4, 4)
    painter.end()


def _row_rect(widget, row: QRect) -> QRect:
    if not row.isValid():
        return widget.viewport().rect().adjusted(2, 2, -3, -3)
    return QRect(1, row.top(), widget.viewport().width() - 2, row.height())


class LocalTreeView(QTreeView):
    """Local folder tree that can drag items to local folders or Drive."""

    localDropped = Signal(list, str)  # source paths, destination directory
    driveDropped = Signal(list, str)  # Drive items, destination directory

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._root_path: Path | None = None
        self._drop_rect = QRect()
        self.setDragEnabled(True)
        self.setAcceptDrops(True)
        self.setDropIndicatorShown(True)
        self.setDragDropMode(QAbstractItemView.DragDropMode.DragDrop)
        self.setDefaultDropAction(Qt.DropAction.MoveAction)
        self.setDragDropOverwriteMode(False)
        self.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)

    @property
    def root_path(self) -> Path | None:
        return self._root_path

    @root_path.setter
    def root_path(self, path: Path | None) -> None:
        self._root_path = Path(path).resolve() if path is not None else None

    def _selected_paths(self) -> list[Path]:
        model: Any = self.model()
        if model is None or not hasattr(model, "filePath"):
            return []
        selection = self.selectionModel()
        indexes = selection.selectedRows(0) if selection is not None else []
        if not indexes:
            indexes = [self.currentIndex()] if self.currentIndex().isValid() else []
        paths: list[Path] = []
        seen: set[str] = set()
        for index in indexes:
            if not index.isValid():
                continue
            path = Path(model.filePath(index))
            try:
                resolved = path.resolve()
            except OSError:
                continue
            if self._root_path is not None and resolved == self._root_path:
                continue
            key = str(resolved)
            if key in seen:
                continue
            seen.add(key)
            paths.append(path)
        return paths

    def startDrag(self, supportedActions) -> None:  # noqa: N802 - Qt API
        paths = self._selected_paths()
        if not paths:
            return
        drag = QDrag(self)
        drag.setMimeData(encode_local_paths_mime(paths))
        drag.exec(Qt.DropAction.MoveAction)

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:  # noqa: N802
        if _mime_accepted(event.mimeData()):
            event.setDropAction(Qt.DropAction.MoveAction)
            event.accept()
            self._update_drop_target(event.position().toPoint())
            return
        _set_drop_rect(self, QRect())
        event.ignore()

    def dragMoveEvent(self, event: QDragMoveEvent) -> None:  # noqa: N802
        if _mime_accepted(event.mimeData()):
            event.setDropAction(Qt.DropAction.MoveAction)
            event.accept()
            self._update_drop_target(event.position().toPoint())
            return
        _set_drop_rect(self, QRect())
        event.ignore()

    def dragLeaveEvent(self, event: QDragLeaveEvent) -> None:  # noqa: N802
        _set_drop_rect(self, QRect())
        super().dragLeaveEvent(event)

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt API
        super().paintEvent(event)
        _paint_drop_rect(self)

    def _destination_directory(self, position: QPoint) -> Path | None:
        index = self.indexAt(position)
        model: Any = self.model()
        if index.isValid() and model is not None and hasattr(model, "filePath"):
            candidate = Path(model.filePath(index))
            if candidate.is_dir():
                return candidate.resolve()
            return candidate.parent.resolve()
        return self._root_path

    def _update_drop_target(self, position: QPoint) -> None:
        destination = self._destination_directory(position)
        if (
            destination is None
            or self._root_path is None
            or destination == self._root_path
        ):
            _set_drop_rect(self, self.viewport().rect().adjusted(2, 2, -3, -3))
            return
        model: Any = self.model()
        index = (
            model.index(str(destination))
            if model is not None and hasattr(model, "index")
            else None
        )
        if index is None or not index.isValid():
            _set_drop_rect(self, self.viewport().rect().adjusted(2, 2, -3, -3))
            return
        _set_drop_rect(self, _row_rect(self, self.visualRect(index)))

    def dropEvent(self, event: QDropEvent) -> None:  # noqa: N802
        mime = event.mimeData()
        destination = self._destination_directory(event.position().toPoint())
        _set_drop_rect(self, QRect())
        if destination is None:
            event.ignore()
            return
        local_paths = parse_local_paths_mime(mime)
        if local_paths:
            self.localDropped.emit([str(path) for path in local_paths], str(destination))
            event.setDropAction(Qt.DropAction.MoveAction)
            event.accept()
            return
        drive_items = parse_drive_items_mime(mime)
        if drive_items:
            self.driveDropped.emit(drive_items, str(destination))
            event.setDropAction(Qt.DropAction.MoveAction)
            event.accept()
            return
        event.ignore()


class DriveTreeWidget(QTreeWidget):
    """Google Drive tree that can drag items to Drive folders or local folders."""

    localDroppedOnDrive = Signal(list, str)  # local source paths, destination folder id
    driveDroppedOnDrive = Signal(list, str)  # Drive items, destination folder id

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._root_folder_id = "root"
        self._drop_rect = QRect()
        self.setDragEnabled(True)
        self.setAcceptDrops(True)
        self.setDropIndicatorShown(True)
        self.setDragDropMode(QAbstractItemView.DragDropMode.DragDrop)
        self.setDefaultDropAction(Qt.DropAction.MoveAction)
        self.setDragDropOverwriteMode(False)
        self.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)

    @property
    def root_folder_id(self) -> str:
        return self._root_folder_id

    @root_folder_id.setter
    def root_folder_id(self, folder_id: str | None) -> None:
        self._root_folder_id = str(folder_id or "root")

    def _draggable_items(self) -> list[Any]:
        items = self.selectedItems()
        if not items:
            current = self.currentItem()
            items = [current] if current is not None else []
        return [
            item
            for item in items
            if item.parent() is not None and item.data(0, DRIVE_ID_ROLE)
        ]

    def startDrag(self, supportedActions) -> None:  # noqa: N802 - Qt API
        items = self._draggable_items()
        if not items:
            return
        drag = QDrag(self)
        drag.setMimeData(
            encode_drive_items_mime(
                [
                    {
                        "file_id": str(item.data(0, DRIVE_ID_ROLE)),
                        "name": item.text(0),
                        "is_folder": bool(item.data(0, DRIVE_IS_FOLDER_ROLE)),
                        "mime_type": str(item.data(0, DRIVE_MIME_ROLE) or ""),
                    }
                    for item in items
                ]
            )
        )
        drag.exec(Qt.DropAction.MoveAction)

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:  # noqa: N802
        if _mime_accepted(event.mimeData()):
            event.setDropAction(Qt.DropAction.MoveAction)
            event.accept()
            self._update_drop_target(event.position().toPoint())
            return
        _set_drop_rect(self, QRect())
        event.ignore()

    def dragMoveEvent(self, event: QDragMoveEvent) -> None:  # noqa: N802
        if _mime_accepted(event.mimeData()):
            event.setDropAction(Qt.DropAction.MoveAction)
            event.accept()
            self._update_drop_target(event.position().toPoint())
            return
        _set_drop_rect(self, QRect())
        event.ignore()

    def dragLeaveEvent(self, event: QDragLeaveEvent) -> None:  # noqa: N802
        _set_drop_rect(self, QRect())
        super().dragLeaveEvent(event)

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt API
        super().paintEvent(event)
        _paint_drop_rect(self)

    def _destination_folder_id(self, position: QPoint) -> str:
        item = self.itemAt(position)
        if item is None:
            return self._root_folder_id
        if bool(item.data(0, DRIVE_IS_FOLDER_ROLE)):
            return str(item.data(0, DRIVE_ID_ROLE) or self._root_folder_id)
        parent = item.parent()
        if parent is not None and parent.data(0, DRIVE_ID_ROLE):
            return str(parent.data(0, DRIVE_ID_ROLE))
        return self._root_folder_id

    def _drop_target_item(self, position: QPoint):
        item = self.itemAt(position)
        if item is None:
            return None
        if bool(item.data(0, DRIVE_IS_FOLDER_ROLE)):
            return item
        return item.parent()

    def _update_drop_target(self, position: QPoint) -> None:
        target = self._drop_target_item(position)
        if target is None:
            _set_drop_rect(self, self.viewport().rect().adjusted(2, 2, -3, -3))
            return
        _set_drop_rect(self, _row_rect(self, self.visualItemRect(target)))

    def dropEvent(self, event: QDropEvent) -> None:  # noqa: N802
        destination = self._destination_folder_id(event.position().toPoint())
        _set_drop_rect(self, QRect())
        mime = event.mimeData()
        local_paths = parse_local_paths_mime(mime)
        if local_paths:
            self.localDroppedOnDrive.emit(
                [str(path) for path in local_paths], destination
            )
            event.setDropAction(Qt.DropAction.MoveAction)
            event.accept()
            return
        drive_items = parse_drive_items_mime(mime)
        if drive_items:
            self.driveDroppedOnDrive.emit(drive_items, destination)
            event.setDropAction(Qt.DropAction.MoveAction)
            event.accept()
            return
        event.ignore()


class PlacesList(QListWidget):
    """Always-visible places that unfold folder trees in place while dragging.

    At rest it shows the section roots ("Local sync" and "Google Drive").
    Hovering a section root while dragging inserts only its main (direct)
    child folders below it, so one of those folders can be highlighted and
    dropped on directly from Places. Nested subfolders stay hidden, keeping
    the sidebar compact. Children collapse again when the drag leaves or
    finishes.
    """

    localDropped = Signal(list, str)  # local source paths, destination key
    driveDropped = Signal(list, str)  # Drive items, destination key
    placeHovered = Signal(str)  # section key under the cursor during a drag

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._drop_rect = QRect()
        self._hover_place: str | None = None
        self._folder_providers: dict[str, FolderChildrenProvider] = {}
        self._children_cache: dict[tuple[str, str], list[tuple[str, str]]] = {}
        self._root_defs: list[tuple[str, str, QIcon, str]] = []
        self._expanded_roots: set[str] = set()
        self.setAcceptDrops(True)
        self.setDropIndicatorShown(True)
        self.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.setDragDropMode(QAbstractItemView.DragDropMode.DropOnly)
        self.setSpacing(4)

    def set_folder_provider(
        self, section: str, provider: FolderChildrenProvider
    ) -> None:
        """Register the child-folder callback used to unfold a section in place."""
        self._folder_providers[str(section)] = provider
        self._children_cache.clear()

    def _snapshot_roots(self) -> None:
        if self._root_defs or self.count() == 0:
            return
        for row in range(self.count()):
            item = self.item(row)
            if item is None:
                continue
            section = item.data(PLACE_ROLE)
            if not section:
                continue
            self._root_defs.append(
                (item.text(), str(section), item.icon(), item.toolTip())
            )

    def _children_for(
        self, section: str, folder_key: str | None
    ) -> list[tuple[str, str]]:
        cache_key = (section, "" if folder_key is None else str(folder_key))
        if cache_key in self._children_cache:
            return self._children_cache[cache_key]
        provider = self._folder_providers.get(section)
        if provider is None:
            return []
        try:
            raw_children = provider(folder_key)
        except Exception:  # pragma: no cover - defensive against filesystem races
            raw_children = []
        children = sorted(
            (
                (str(name), str(key))
                for name, key in raw_children
                if str(name) and str(key)
            ),
            key=lambda entry: entry[0].casefold(),
        )
        self._children_cache[cache_key] = children
        return children

    def _append_main_folder_rows(self, section: str) -> None:
        """Insert only the direct child folders of a section root."""
        folder_icon = self.style().standardIcon(QStyle.StandardPixmap.SP_DirIcon)
        for name, key in self._children_for(section, None):
            item = QListWidgetItem(folder_icon, f"    {name}")
            item.setData(PLACE_ROLE, section)
            item.setData(PLACE_FOLDER_KEY_ROLE, key)
            item.setData(PLACE_DEPTH_ROLE, 1)
            item.setData(PLACE_NAME_ROLE, name)
            item.setToolTip(key if section == "local" else name)
            self.addItem(item)

    def _rebuild_rows(self) -> None:
        self._snapshot_roots()
        self.clear()
        for label, section, icon, tooltip in self._root_defs:
            root_item = QListWidgetItem(icon, label)
            root_item.setData(PLACE_ROLE, section)
            root_item.setData(PLACE_FOLDER_KEY_ROLE, None)
            root_item.setData(PLACE_DEPTH_ROLE, 0)
            root_item.setData(PLACE_NAME_ROLE, label)
            if tooltip:
                root_item.setToolTip(tooltip)
            self.addItem(root_item)
            if section in self._expanded_roots:
                self._append_main_folder_rows(section)

    def expand_place(self, section: str) -> None:
        """Expand a section root in place (as if hovered during a drag)."""
        if section not in ("local", "drive"):
            return
        self._snapshot_roots()
        if section in self._expanded_roots:
            return
        self._expanded_roots.add(section)
        self._rebuild_rows()

    def _reset_expansions(self) -> None:
        had_expansion = bool(self._expanded_roots)
        self._expanded_roots.clear()
        self._children_cache.clear()
        if had_expansion:
            self._rebuild_rows()

    def _hover_expand(self, item: QListWidgetItem) -> None:
        """Unfold only a section root's main folders; child rows are leaves."""
        section_value = item.data(PLACE_ROLE)
        if not section_value:
            return
        section = str(section_value)
        if section not in self._folder_providers:
            return
        folder_key_value = item.data(PLACE_FOLDER_KEY_ROLE)
        if folder_key_value:
            # Nested subfolders are intentionally not unfolded in Places.
            return
        if section in self._expanded_roots:
            return
        self._expanded_roots.add(section)
        if self._children_for(section, None):
            self._rebuild_rows()

    def _clear_drag_state(self) -> None:
        self._hover_place = None
        _set_drop_rect(self, QRect())

    def _reset_places(self) -> None:
        self._clear_drag_state()
        self._reset_expansions()

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:  # noqa: N802
        if _mime_accepted(event.mimeData()):
            event.setDropAction(Qt.DropAction.MoveAction)
            event.accept()
            self._reset_places()
            self._update_drop_target(event.position().toPoint())
            return
        self._reset_places()
        event.ignore()

    def dragMoveEvent(self, event: QDragMoveEvent) -> None:  # noqa: N802
        if _mime_accepted(event.mimeData()):
            event.setDropAction(Qt.DropAction.MoveAction)
            event.accept()
            self._update_drop_target(event.position().toPoint())
            return
        self._reset_places()
        event.ignore()

    def dragLeaveEvent(self, event: QDragLeaveEvent) -> None:  # noqa: N802
        self._reset_places()
        super().dragLeaveEvent(event)

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt API
        super().paintEvent(event)
        _paint_drop_rect(self)

    def _destination_for_item(self, item: QListWidgetItem | None) -> str:
        if item is None:
            return "local"
        section_value = item.data(PLACE_ROLE)
        section = str(section_value) if section_value else "local"
        folder_key_value = item.data(PLACE_FOLDER_KEY_ROLE)
        folder_key = str(folder_key_value) if folder_key_value else None
        return format_place_destination(section, folder_key)

    def _update_drop_target(self, position: QPoint) -> None:
        item = self.itemAt(position)
        if item is None:
            self._hover_place = None
            _set_drop_rect(self, self.viewport().rect().adjusted(2, 2, -3, -3))
            return
        section_value = item.data(PLACE_ROLE)
        section = str(section_value) if section_value else "local"
        self._hover_expand(item)
        current = self.itemAt(position)
        if current is None:
            _set_drop_rect(self, self.viewport().rect().adjusted(2, 2, -3, -3))
            return
        if section != self._hover_place:
            self._hover_place = section
            self.placeHovered.emit(section)
        _set_drop_rect(self, _row_rect(self, self.visualItemRect(current)))

    def dropEvent(self, event: QDropEvent) -> None:  # noqa: N802
        destination = self._destination_for_item(
            self.itemAt(event.position().toPoint())
        )
        self._reset_places()
        mime = event.mimeData()
        local_paths = parse_local_paths_mime(mime)
        if local_paths:
            self.localDropped.emit([str(path) for path in local_paths], destination)
            event.setDropAction(Qt.DropAction.MoveAction)
            event.accept()
            return
        drive_items = parse_drive_items_mime(mime)
        if drive_items:
            self.driveDropped.emit(drive_items, destination)
            event.setDropAction(Qt.DropAction.MoveAction)
            event.accept()
            return
        event.ignore()


class DropAwareTabBar(QTabBar):
    """Tab bar that switches tabs while dragging and accepts drops on tabs.

    Dragging a local item over the "Google Drive" tab (or a Drive item over
    the "Local sync" tab) switches the visible page so the user can drop onto
    any folder there. Dropping directly on a tab transfers to that section's
    root in either direction.
    """

    localDropped = Signal(list, int)  # local source paths, tab index
    driveDropped = Signal(list, int)  # Drive items, tab index

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._drag_tab_index: int | None = None
        self.setAcceptDrops(True)

    def _update_drag_target(self, position: QPoint) -> int:
        index = self.tabAt(position)
        if index < 0:
            index = self.currentIndex()
        if index != self._drag_tab_index:
            self._drag_tab_index = index
            self.update()
        if index >= 0 and index != self.currentIndex():
            self.setCurrentIndex(index)
        return index

    def _clear_drag_target(self) -> None:
        if self._drag_tab_index is not None:
            self._drag_tab_index = None
            self.update()

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:  # noqa: N802
        if _mime_accepted(event.mimeData()):
            event.setDropAction(Qt.DropAction.MoveAction)
            event.accept()
            self._update_drag_target(event.position().toPoint())
            return
        self._clear_drag_target()
        event.ignore()

    def dragMoveEvent(self, event: QDragMoveEvent) -> None:  # noqa: N802
        if _mime_accepted(event.mimeData()):
            event.setDropAction(Qt.DropAction.MoveAction)
            event.accept()
            self._update_drag_target(event.position().toPoint())
            return
        self._clear_drag_target()
        event.ignore()

    def dragLeaveEvent(self, event: QDragLeaveEvent) -> None:  # noqa: N802
        self._clear_drag_target()
        super().dragLeaveEvent(event)

    def dropEvent(self, event: QDropEvent) -> None:  # noqa: N802
        position = event.position().toPoint()
        index = self.tabAt(position)
        if index < 0:
            index = self._drag_tab_index
        if index is None or index < 0:
            index = self.currentIndex()
        self._clear_drag_target()
        mime = event.mimeData()
        local_paths = parse_local_paths_mime(mime)
        if local_paths and index >= 0:
            self.localDropped.emit([str(path) for path in local_paths], index)
            event.setDropAction(Qt.DropAction.MoveAction)
            event.accept()
            return
        drive_items = parse_drive_items_mime(mime)
        if drive_items and index >= 0:
            self.driveDropped.emit(drive_items, index)
            event.setDropAction(Qt.DropAction.MoveAction)
            event.accept()
            return
        event.ignore()

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt API
        super().paintEvent(event)
        index = self._drag_tab_index
        if index is None or index < 0 or index >= self.count():
            return
        rect = self.tabRect(index)
        if not rect.isValid():
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setPen(QPen(QColor(25, 118, 210), 2))
        painter.setBrush(QColor(25, 118, 210, 60))
        painter.drawRoundedRect(rect.adjusted(2, 2, -2, -2), 4, 4)
        painter.end()

