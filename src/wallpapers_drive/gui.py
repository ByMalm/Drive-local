"""PySide6 desktop interface: tray icon + window for offline-first Drive sync."""

from __future__ import annotations

import argparse
import logging
import shutil
import sys
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Sequence

from PySide6.QtCore import (
    QDir,
    QItemSelectionModel,
    QModelIndex,
    QPoint,
    Qt,
    QTimer,
    QUrl,
    Signal,
)
from PySide6.QtGui import QAction, QDesktopServices
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QFileDialog,
    QFileSystemModel,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPushButton,
    QSplitter,
    QStyle,
    QSystemTrayIcon,
    QTabWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from .clipboard import TransferClipboard
from .config import Config, load_config
from .database import ITEM_FILE, ITEM_FOLDER, PendingOperation, RemoteItem
from .dnd import (
    DRIVE_ID_ROLE,
    DRIVE_IS_FOLDER_ROLE,
    DRIVE_MIME_ROLE,
    DRIVE_URL_ROLE,
    PLACE_ROLE,
    DriveTreeWidget,
    DropAwareTabBar,
    LocalTreeView,
    PlacesList,
    parse_place_destination,
)
from .drive import FOLDER_MIME_TYPE
from .drive_actions import DriveRemoteService, validate_item_name
from .drive_monitor import DriveMonitor
from .drive_queue import DriveMutationQueue
from .errors import ConfigError
from .files import compute_md5, copy_local_entry
from .sync_engine import SyncEngine

logger = logging.getLogger(__name__)

_DRIVE_ID_ROLE = DRIVE_ID_ROLE
_DRIVE_URL_ROLE = DRIVE_URL_ROLE
_DRIVE_IS_FOLDER_ROLE = DRIVE_IS_FOLDER_ROLE
_DRIVE_MIME_ROLE = DRIVE_MIME_ROLE

_MIME_LABELS = {
    FOLDER_MIME_TYPE: "Folder",
    "application/vnd.google-apps.document": "Google Docs",
    "application/vnd.google-apps.spreadsheet": "Google Sheets",
    "application/vnd.google-apps.presentation": "Google Slides",
    "application/vnd.google-apps.drawing": "Google Drawing",
    "application/vnd.google-apps.form": "Google Forms",
    "application/vnd.google-apps.script": "Apps Script",
    "application/vnd.google-apps.shortcut": "Shortcut",
    "application/pdf": "PDF",
    "image/jpeg": "JPEG image",
    "image/png": "PNG image",
    "image/gif": "GIF image",
    "image/webp": "WebP image",
    "text/plain": "Text document",
    "application/zip": "ZIP archive",
}


def _describe_drive_type(mime_type: str) -> str:
    if mime_type in _MIME_LABELS:
        return _MIME_LABELS[mime_type]
    if mime_type.startswith("image/"):
        return f"{mime_type.split('/', 1)[1].upper()} image"
    if mime_type.startswith("video/"):
        return f"{mime_type.split('/', 1)[1].upper()} video"
    if mime_type.startswith("audio/"):
        return f"{mime_type.split('/', 1)[1].upper()} audio"
    return mime_type


def _format_size(size: int | None) -> str:
    if size is None:
        return "-"
    value = float(size)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            if unit == "B":
                return f"{int(value)} {unit}"
            return f"{value:.1f} {unit}"
        value /= 1024
    return f"{size} B"


def _format_timestamp(value: str | None) -> str:
    if not value:
        return "-"
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is not None:
            parsed = parsed.astimezone()
        return parsed.strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return value


def _describe_operation(operation: PendingOperation) -> str:
    payload = operation.payload
    if operation.operation == "create_folder":
        return f"Create folder: {payload.get('path', '?')}"
    if operation.operation == "upload_file":
        return f"Upload / update file: {payload.get('path', '?')}"
    if operation.operation == "move_item":
        return f"Move / rename: {payload.get('source', '?')} -> {payload.get('target', '?')}"
    if operation.operation == "delete_item":
        return f"Delete (Drive trash): {payload.get('path', '?')}"
    return f"{operation.operation}: {payload}"


def _describe_drive_operation(operation: PendingOperation) -> str:
    payload = operation.payload
    if operation.operation == "drive_create_folder":
        return f"Drive: Create folder: {payload.get('name', '?')}"
    if operation.operation == "drive_create_file":
        return f"Drive: Create file: {payload.get('name', '?')}"
    if operation.operation == "drive_rename_item":
        return f"Drive: Rename: {payload.get('old_name') or payload.get('file_id', '?')} -> {payload.get('new_name', '?')}"
    if operation.operation == "drive_local_to_drive":
        action = "Move local -> Drive" if payload.get("remove_local_sources") else "Send local -> Drive"
        return (
            f"Drive: {action}: {payload.get('relative_path', '?')} -> "
            f"folder {payload.get('destination_folder_id', '?')}"
        )
    if operation.operation == "drive_drive_to_local":
        item = payload.get("item") or {}
        action = "Move Drive -> local" if payload.get("remove_drive_sources") else "Copy Drive -> local"
        destination = payload.get("destination_relative") or "(sync root)"
        return (
            f"Drive: {action}: {item.get('name', '?')} -> {destination}"
        )
    return f"Drive {operation.operation}: {payload}"


class MainWindow(QMainWindow):
    """Main application window with local file tree and pending operations queue."""

    remoteActionFinished = Signal(bool, str)

    def __init__(self, config: Config) -> None:
        super().__init__()
        self.config = config
        self.engine = SyncEngine(config)
        self.drive_monitor = DriveMonitor(config, database=self.engine.db)
        self.drive_service = DriveRemoteService(config)
        self.drive_queue = DriveMutationQueue(
            config,
            database=self.engine.db,
            service_provider=lambda: self.drive_service,
            on_flush=self.drive_monitor.request_sync,
            engine=self.engine,
        )
        self.engine.add_connectivity_listener(self.drive_monitor.set_online)
        self.engine.add_connectivity_listener(self.drive_queue.set_online)
        self.remoteActionFinished.connect(self._on_remote_action_finished)
        self._tray: QSystemTrayIcon | None = None
        self._tray_menu: QMenu | None = None
        self._tray_online_action: QAction | None = None
        self._tray_hint_shown = False
        self._quitting = False
        self._stopped = False
        self._last_queue_revision = -1
        self._last_drive_revision = -1
        self._drive_tree_root: QTreeWidgetItem | None = None
        self._clipboard: TransferClipboard | None = None

        self.setWindowTitle("Wallpapers Drive - Local <-> Google Drive")
        self.resize(1100, 680)
        self._build_ui()
        self._setup_tray()
        self._set_tree_root(self.engine.local_dir)
        self.drive_monitor.start()
        self.drive_queue.start()
        self.engine.start()

        self._timer = QTimer(self)
        self._timer.timeout.connect(self._refresh_status)
        self._timer.start(400)
        self._refresh_status()

    # ------------------------------ UI setup ------------------------------

    def _build_ui(self) -> None:
        central = QWidget(self)
        central_layout = QVBoxLayout(central)
        tabs = QTabWidget(self)
        tab_bar = DropAwareTabBar(tabs)
        tabs.setTabBar(tab_bar)
        tab_bar.localDropped.connect(self._handle_tab_local_drop)
        tab_bar.driveDropped.connect(self._handle_tab_drive_drop)
        self._tabs = tabs

        local_tab = QWidget(self)
        root_layout = QVBoxLayout(local_tab)

        folder_row = QHBoxLayout()
        folder_row.addWidget(QLabel("Sync folder:"))
        self._folder_label = QLabel(str(self.engine.local_dir))
        self._folder_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        folder_row.addWidget(self._folder_label, 1)
        select_button = QPushButton("Select folder...")
        select_button.clicked.connect(self._select_folder)
        folder_row.addWidget(select_button)
        sync_button = QPushButton("Sync now")
        sync_button.clicked.connect(self._sync_now)
        folder_row.addWidget(sync_button)
        self._online_mode_check = QCheckBox("Online mode")
        self._online_mode_check.setChecked(self.engine.online_mode)
        self._online_mode_check.setToolTip(
            "Uncheck to work offline: no network requests are made and local "
            "changes are queued until online mode is enabled again."
        )
        self._online_mode_check.toggled.connect(self._set_online_mode)
        folder_row.addWidget(self._online_mode_check)
        root_layout.addLayout(folder_row)

        actions_row = QHBoxLayout()
        for label, slot in (
            ("New folder", self._new_folder),
            ("New file", self._new_file),
            ("Rename", self._rename_item),
            ("Delete", self._delete_item),
            ("Move to...", self._move_item),
        ):
            button = QPushButton(label)
            button.clicked.connect(slot)
            if label == "Move to...":
                button.setToolTip(
                    "Send selected local items to the Google Drive root. "
                    "You can also drag items onto folders or places."
                )
            actions_row.addWidget(button)
        actions_row.addStretch(1)
        root_layout.addLayout(actions_row)
        local_dnd_hint = QLabel(
            "Drag items onto a folder to move them, or drop on empty space "
            "to move them to the sync folder root. Drag over a tab to switch "
            "sections, or hover over a Places entry to unfold its main "
            "folders there and pick the exact destination folder."
        )
        local_dnd_hint.setWordWrap(True)
        local_dnd_hint.setStyleSheet("color: #666;")
        root_layout.addWidget(local_dnd_hint)

        splitter = QSplitter(Qt.Orientation.Horizontal, self)

        self._model = QFileSystemModel(self)
        self._model.setFilter(
            QDir.Filter.Files | QDir.Filter.Dirs | QDir.Filter.NoDotAndDotDot
        )
        self._tree = LocalTreeView(self)
        self._tree.setModel(self._model)
        self._tree.setColumnWidth(0, 320)
        for column in (2, 3):
            self._tree.hideColumn(column)
        self._tree.doubleClicked.connect(self._handle_double_click)
        self._tree.localDropped.connect(self._handle_local_drop_on_local)
        self._tree.driveDropped.connect(self._handle_drive_drop_on_local)
        self._tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self._tree.customContextMenuRequested.connect(
            self._show_local_context_menu
        )
        splitter.addWidget(self._tree)

        pending_panel = QWidget(self)
        pending_layout = QVBoxLayout(pending_panel)
        pending_layout.setContentsMargins(0, 0, 0, 0)
        self._queue_title = QLabel("Pending changes (offline queue): 0")
        pending_layout.addWidget(self._queue_title)
        self._queue_list = QListWidget(self)
        pending_layout.addWidget(self._queue_list, 1)
        splitter.addWidget(pending_panel)
        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 1)
        root_layout.addWidget(splitter, 1)
        tabs.addTab(local_tab, "Local sync")

        drive_tab = QWidget(self)
        drive_layout = QVBoxLayout(drive_tab)
        drive_header = QHBoxLayout()
        self._drive_status_label = QLabel("Loading Google Drive snapshot...")
        self._drive_status_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        drive_header.addWidget(self._drive_status_label, 1)
        refresh_drive_button = QPushButton("Refresh Drive")
        refresh_drive_button.clicked.connect(self._refresh_drive_now)
        drive_header.addWidget(refresh_drive_button)
        drive_layout.addLayout(drive_header)

        drive_actions_row = QHBoxLayout()
        for label, slot in (
            ("New folder", self._new_drive_folder),
            ("New file", self._new_drive_file),
            ("Rename", self._rename_drive_item),
            ("Delete", self._delete_drive_item),
            ("Move to...", self._move_drive_item),
        ):
            button = QPushButton(label)
            button.clicked.connect(slot)
            if label == "Move to...":
                button.setToolTip(
                    "Move selected Drive items to the My Drive root. "
                    "Drag them onto a folder to choose another destination."
                )
            drive_actions_row.addWidget(button)
        drive_actions_row.addStretch(1)
        drive_layout.addLayout(drive_actions_row)
        drive_dnd_hint = QLabel(
            "Drag items onto a Drive folder to move them, or drop on empty "
            "space to move them to My Drive. Hover over a Places entry to "
            "unfold its main folders in Places for an exact destination; no "
            "destination dialog is needed."
        )
        drive_dnd_hint.setWordWrap(True)
        drive_dnd_hint.setStyleSheet("color: #666;")
        drive_layout.addWidget(drive_dnd_hint)

        filter_row = QHBoxLayout()
        filter_row.addWidget(QLabel("Filter:"))
        self._drive_filter = QLineEdit(self)
        self._drive_filter.setPlaceholderText("Filter by name or type...")
        self._drive_filter.textChanged.connect(self._apply_drive_filter)
        filter_row.addWidget(self._drive_filter, 1)
        drive_layout.addLayout(filter_row)

        self._drive_tree = DriveTreeWidget(self)
        self._drive_tree.setColumnCount(4)
        self._drive_tree.setHeaderLabels(["Name", "Type", "Size", "Modified"])
        self._drive_tree.setAlternatingRowColors(True)
        self._drive_tree.setUniformRowHeights(True)
        self._drive_tree.setColumnWidth(0, 400)
        self._drive_tree.setColumnWidth(1, 160)
        self._drive_tree.setColumnWidth(2, 100)
        self._drive_tree.itemDoubleClicked.connect(self._handle_drive_double_click)
        self._drive_tree.localDroppedOnDrive.connect(self._handle_local_drop_on_drive)
        self._drive_tree.driveDroppedOnDrive.connect(self._handle_drive_drop_on_drive)
        self._drive_tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self._drive_tree.customContextMenuRequested.connect(
            self._show_drive_context_menu
        )
        drive_layout.addWidget(self._drive_tree, 1)
        tabs.addTab(drive_tab, "Google Drive")

        content_row = QHBoxLayout()
        places_panel = QWidget(self)
        places_layout = QVBoxLayout(places_panel)
        places_layout.setContentsMargins(0, 0, 0, 0)
        places_layout.addWidget(QLabel("Places"))
        self._places = PlacesList(self)
        for label, key in (("Local sync", "local"), ("Google Drive", "drive")):
            item = QListWidgetItem(label)
            item.setData(PLACE_ROLE, key)
            item.setIcon(self.style().standardIcon(QStyle.StandardPixmap.SP_DirIcon))
            self._places.addItem(item)
        self._places.set_folder_provider("local", self._local_place_children)
        self._places.set_folder_provider("drive", self._drive_place_children)
        self._places.localDropped.connect(self._handle_place_local_drop)
        self._places.driveDropped.connect(self._handle_place_drive_drop)
        self._places.placeHovered.connect(self._handle_place_hover)
        places_layout.addWidget(self._places, 1)
        places_panel.setFixedWidth(230)
        content_row.addWidget(places_panel)
        content_row.addWidget(tabs, 1)
        central_layout.addLayout(content_row, 1)
        self.setCentralWidget(central)

        self._online_label = QLabel("Checking connection...")
        self._pending_label = QLabel("Pending: 0")
        self._message_label = QLabel("")
        self.statusBar().addPermanentWidget(self._message_label, 1)
        self.statusBar().addPermanentWidget(self._pending_label)
        self.statusBar().addPermanentWidget(self._online_label)

    def _setup_tray(self) -> None:
        if not QSystemTrayIcon.isSystemTrayAvailable():
            return
        tray = QSystemTrayIcon(self)
        tray.setIcon(self.style().standardIcon(QStyle.StandardPixmap.SP_DirIcon))
        tray.setToolTip("Wallpapers Drive")
        menu = QMenu(self)
        open_action = QAction("Open window", self)
        open_action.triggered.connect(self._show_window)
        menu.addAction(open_action)
        sync_action = QAction("Sync now", self)
        sync_action.triggered.connect(self._sync_now)
        menu.addAction(sync_action)
        online_action = QAction("Online mode", self)
        online_action.setCheckable(True)
        online_action.setChecked(self.engine.online_mode)
        online_action.toggled.connect(self._set_online_mode)
        menu.addAction(online_action)
        self._tray_online_action = online_action
        menu.addSeparator()
        quit_action = QAction("Quit", self)
        quit_action.triggered.connect(self._quit)
        menu.addAction(quit_action)
        tray.setContextMenu(menu)
        tray.activated.connect(self._on_tray_activated)
        tray.show()
        self._tray = tray
        self._tray_menu = menu

    def _set_tree_root(self, path: Path) -> None:
        resolved = path.expanduser().resolve()
        self._tree.root_path = resolved
        index = self._model.setRootPath(str(resolved))
        self._tree.setRootIndex(index)

    def _handle_place_hover(self, place: str) -> None:
        """Unfold a Places section in place while dragging over it."""
        self._places.expand_place(place)

    def _local_place_children(
        self, parent_key: str | None
    ) -> list[tuple[str, str]]:
        root = self.engine.local_dir.resolve()
        parent = Path(parent_key) if parent_key else root
        try:
            resolved_parent = parent.resolve()
            resolved_parent.relative_to(root)
        except (OSError, ValueError):
            return []
        if not resolved_parent.is_dir():
            return []
        try:
            entries = sorted(
                (
                    entry
                    for entry in resolved_parent.iterdir()
                    if entry.is_dir() and not entry.name.startswith(".")
                ),
                key=lambda entry: entry.name.casefold(),
            )
        except OSError:
            return []
        return [(entry.name, str(entry)) for entry in entries]

    def _drive_place_children(
        self, parent_key: str | None
    ) -> list[tuple[str, str]]:
        root_id = self._drive_root_id()
        items = self.engine.db.list_drive_items()
        items_by_id = {item.file_id: item for item in items}
        children: list[tuple[str, str]] = []
        for item in items:
            if item.mime_type != FOLDER_MIME_TYPE:
                continue
            if item.parent_id is None or item.parent_id == root_id:
                parent: str | None = None
            elif item.parent_id in items_by_id and item.parent_id != item.file_id:
                parent = item.parent_id
            else:
                parent = None
            if parent_key is None:
                if parent is not None:
                    continue
            elif parent != str(parent_key):
                continue
            children.append((item.name, item.file_id))
        children.sort(key=lambda entry: entry[0].casefold())
        return children

    # -------------------------- context menus --------------------------

    def _select_local_index(self, index: QModelIndex) -> None:
        if not index.isValid():
            return
        selection = self._tree.selectionModel()
        if selection is None:
            self._tree.setCurrentIndex(index)
            return
        row_index = index.siblingAtColumn(0)
        if selection.isSelected(row_index):
            # Keep an existing multi-selection intact when right-clicking one
            # of its items. ``setCurrentIndex`` would reset it to a single row.
            selection.setCurrentIndex(
                row_index, QItemSelectionModel.SelectionFlag.NoUpdate
            )
            return
        selection.setCurrentIndex(
            row_index,
            QItemSelectionModel.SelectionFlag.ClearAndSelect
            | QItemSelectionModel.SelectionFlag.Rows,
        )

    def _local_context_destination(self, index: QModelIndex) -> Path:
        if index.isValid():
            path = Path(self._model.filePath(index))
            if path.is_dir():
                return path
            return path.parent
        return self.engine.local_dir

    def _build_local_context_menu(self, index: QModelIndex) -> QMenu:
        paths = self._selected_paths() if index.isValid() else []
        destination = self._local_context_destination(index)
        menu = QMenu(self)
        new_folder_action = menu.addAction("New folder")
        new_folder_action.triggered.connect(self._new_folder)
        new_file_action = menu.addAction("New file")
        new_file_action.triggered.connect(self._new_file)
        if paths or self._clipboard is not None:
            menu.addSeparator()
        if paths:
            move_action = menu.addAction("Move to...")
            move_action.triggered.connect(self._move_item)
            cut_action = menu.addAction("Cut")
            cut_action.triggered.connect(self._cut_local_selection)
            copy_action = menu.addAction("Copy")
            copy_action.triggered.connect(self._copy_local_selection)
        if self._clipboard is not None:
            if paths:
                menu.addSeparator()
            paste_action = menu.addAction("Paste")
            paste_action.triggered.connect(
                lambda _checked=False, target=destination: self._paste_into_local(
                    target
                )
            )
        if paths:
            menu.addSeparator()
            if len(paths) == 1:
                rename_action = menu.addAction("Rename")
                rename_action.triggered.connect(self._rename_item)
            delete_action = menu.addAction("Delete")
            delete_action.triggered.connect(self._delete_item)
        return menu

    def _show_local_context_menu(self, position: QPoint) -> None:
        index = self._tree.indexAt(position)
        if index.isValid():
            self._select_local_index(index)
        else:
            self._tree.clearSelection()
            self._tree.setCurrentIndex(QModelIndex())
        menu = self._build_local_context_menu(index)
        if menu.actions():
            menu.exec(self._tree.viewport().mapToGlobal(position))

    def _select_drive_item(self, item: QTreeWidgetItem | None) -> None:
        selection = self._drive_tree.selectionModel()
        if item is None:
            self._drive_tree.clearSelection()
            self._drive_tree.setCurrentItem(None)
            return
        item_index = self._drive_tree.indexFromItem(item, 0)
        if selection is None:
            if not item.isSelected():
                self._drive_tree.clearSelection()
                item.setSelected(True)
            self._drive_tree.setCurrentItem(item)
            return
        if item.isSelected():
            # Keep an existing multi-selection intact when right-clicking one
            # of its items. ``setCurrentItem`` would reset it to a single row.
            selection.setCurrentIndex(
                item_index, QItemSelectionModel.SelectionFlag.NoUpdate
            )
            return
        selection.setCurrentIndex(
            item_index,
            QItemSelectionModel.SelectionFlag.ClearAndSelect
            | QItemSelectionModel.SelectionFlag.Rows,
        )

    def _drive_context_destination(self, item: QTreeWidgetItem | None) -> str:
        root_id = self._drive_root_id()
        if item is None:
            return root_id
        if bool(item.data(0, _DRIVE_IS_FOLDER_ROLE)):
            return str(item.data(0, _DRIVE_ID_ROLE) or root_id)
        parent = item.parent()
        if parent is not None and parent.data(0, _DRIVE_ID_ROLE):
            return str(parent.data(0, _DRIVE_ID_ROLE))
        return root_id

    def _build_drive_context_menu(self, item: QTreeWidgetItem | None) -> QMenu:
        entries = self._selected_drive_entries() if item is not None else []
        destination = self._drive_context_destination(item)
        menu = QMenu(self)
        new_folder_action = menu.addAction("New folder")
        new_folder_action.triggered.connect(self._new_drive_folder)
        new_file_action = menu.addAction("New file")
        new_file_action.triggered.connect(self._new_drive_file)
        if entries or self._clipboard is not None:
            menu.addSeparator()
        if entries:
            move_action = menu.addAction("Move to...")
            move_action.triggered.connect(self._move_drive_item)
            cut_action = menu.addAction("Cut")
            cut_action.triggered.connect(self._cut_drive_selection)
            copy_action = menu.addAction("Copy")
            copy_action.triggered.connect(self._copy_drive_selection)
        if self._clipboard is not None:
            if entries:
                menu.addSeparator()
            paste_action = menu.addAction("Paste")
            paste_action.triggered.connect(
                lambda _checked=False, target=destination: self._paste_into_drive(
                    target
                )
            )
        if entries:
            menu.addSeparator()
            if len(entries) == 1:
                rename_action = menu.addAction("Rename")
                rename_action.triggered.connect(self._rename_drive_item)
            delete_action = menu.addAction("Delete")
            delete_action.triggered.connect(self._delete_drive_item)
        return menu

    def _show_drive_context_menu(self, position: QPoint) -> None:
        item = self._drive_tree.itemAt(position)
        self._select_drive_item(item)
        menu = self._build_drive_context_menu(item)
        if menu.actions():
            menu.exec(self._drive_tree.viewport().mapToGlobal(position))

    # -------------------------- clipboard --------------------------

    def _cut_local_selection(self) -> None:
        paths = self._selected_paths()
        if not paths:
            return
        self._clipboard = TransferClipboard.for_local("cut", paths)
        self.statusBar().showMessage(f"Cut {len(paths)} local item(s)", 3000)

    def _copy_local_selection(self) -> None:
        paths = self._selected_paths()
        if not paths:
            return
        self._clipboard = TransferClipboard.for_local("copy", paths)
        self.statusBar().showMessage(f"Copied {len(paths)} local item(s)", 3000)

    def _cut_drive_selection(self) -> None:
        entries = self._selected_drive_entries()
        if not entries:
            return
        self._clipboard = TransferClipboard.for_drive("cut", entries)
        self.statusBar().showMessage(f"Cut {len(entries)} Drive item(s)", 3000)

    def _copy_drive_selection(self) -> None:
        entries = self._selected_drive_entries()
        if not entries:
            return
        self._clipboard = TransferClipboard.for_drive("copy", entries)
        self.statusBar().showMessage(f"Copied {len(entries)} Drive item(s)", 3000)

    def _paste_into_local(self, destination_dir: Path) -> None:
        clipboard = self._clipboard
        if clipboard is None:
            return
        if clipboard.source == "local":
            if clipboard.is_cut:
                if self._move_local_paths(clipboard.paths, destination_dir):
                    self._clipboard = None
            else:
                self._copy_local_paths(clipboard.paths, destination_dir)
            return
        remove_sources = clipboard.is_cut
        if self._receive_drive_items_to_local(
            clipboard.items,
            destination_dir,
            remove_drive_sources=remove_sources,
        ) and remove_sources:
            self._clipboard = None

    def _paste_into_drive(self, destination_folder_id: str) -> None:
        clipboard = self._clipboard
        if clipboard is None:
            return
        if clipboard.source == "drive":
            if clipboard.is_cut:
                if self._move_drive_items_to_folder(
                    clipboard.items, destination_folder_id
                ):
                    self._clipboard = None
            else:
                self._copy_drive_items_to_folder(
                    clipboard.items, destination_folder_id
                )
            return
        remove_sources = clipboard.is_cut
        if self._send_local_paths_to_drive(
            clipboard.paths,
            destination_folder_id,
            remove_local_sources=remove_sources,
        ) and remove_sources:
            self._clipboard = None

    # ------------------------------ actions ------------------------------

    def _selected_paths(self) -> list[Path]:
        selection = self._tree.selectionModel()
        indexes = selection.selectedRows(0) if selection is not None else []
        if not indexes:
            current = self._tree.currentIndex()
            indexes = [current] if current.isValid() else []
        root = self.engine.local_dir.resolve()
        paths: list[Path] = []
        seen: set[str] = set()
        for index in indexes:
            if not index.isValid():
                continue
            path = Path(self._model.filePath(index))
            try:
                resolved = path.resolve()
            except OSError:
                continue
            if resolved == root:
                continue
            key = str(resolved)
            if key in seen:
                continue
            seen.add(key)
            paths.append(path)
        return self._top_level_local_paths(paths)

    @staticmethod
    def _top_level_local_paths(paths: Sequence[Path]) -> list[Path]:
        """Drop descendants when their parent is also selected."""
        resolved = {path.resolve() for path in paths}
        top: list[Path] = []
        for path in paths:
            try:
                parents = set(path.resolve().parents)
            except OSError:
                continue
            if not (parents & resolved):
                top.append(path)
        return top

    def _selected_path(self) -> Path | None:
        paths = self._selected_paths()
        if not paths:
            return None
        current = self._tree.currentIndex()
        if current.isValid():
            current_path = Path(self._model.filePath(current))
            try:
                current_resolved = current_path.resolve()
            except OSError:
                current_resolved = None
            for path in paths:
                try:
                    if current_resolved is not None and path.resolve() == current_resolved:
                        return path
                except OSError:
                    continue
        return paths[0]

    def _target_directory(self) -> Path:
        selected = self._selected_path()
        if selected is None:
            return self.engine.local_dir
        return selected if selected.is_dir() else selected.parent

    def _select_folder(self) -> None:
        start = self.engine.local_dir if self.engine.local_dir.is_dir() else Path.home()
        chosen = QFileDialog.getExistingDirectory(self, "Select folder to sync", str(start))
        if not chosen:
            return
        new_path = Path(chosen).resolve()
        if new_path == self.engine.local_dir:
            return
        pending = self.engine.db.pending_count()
        if pending and (
            QMessageBox.question(
                self,
                "Change sync folder",
                f"There are {pending} pending change(s) for the current folder.\n"
                "Changing the folder discards them. Continue?",
            )
            != QMessageBox.StandardButton.Yes
        ):
            return
        self.engine.set_local_dir(new_path)
        self._folder_label.setText(str(new_path))
        self._set_tree_root(new_path)
        self._refresh_status()

    def _sync_now(self) -> None:
        if not self.engine.online_mode:
            self.statusBar().showMessage(
                "Offline mode is on - enable Online mode to sync", 4000
            )
            return
        self.engine.trigger_sync_now()
        self.drive_monitor.request_sync(min_interval=2.0)
        self._refresh_status()

    def _refresh_drive_now(self) -> None:
        if not self.engine.online_mode:
            self.statusBar().showMessage(
                "Offline mode is on - enable Online mode to refresh Drive", 4000
            )
            return
        self.drive_monitor.request_sync()
        self._refresh_status()

    def _set_online_mode(self, enabled: bool) -> None:
        self.engine.set_online_mode(enabled)
        if enabled:
            self.statusBar().showMessage(
                "Online mode enabled - queued changes will sync automatically", 4000
            )
        else:
            self.statusBar().showMessage(
                "Offline mode enabled - local changes are queued", 4000
            )
        self._refresh_status()

    def _sync_online_mode_controls(self, enabled: bool) -> None:
        self._online_mode_check.blockSignals(True)
        self._online_mode_check.setChecked(enabled)
        self._online_mode_check.blockSignals(False)
        action = self._tray_online_action
        if action is not None:
            action.blockSignals(True)
            action.setChecked(enabled)
            action.blockSignals(False)

    def _drive_online_available(self) -> bool:
        return (
            self.drive_monitor.status().online is True
            and self.engine.online_mode
        )

    def _drive_transfer_online(self) -> bool:
        """Return whether cross-section transfers can run directly now.

        When offline they are queued instead of showing the online-required
        warning. Honor an explicitly overridden ``_require_drive_online`` hook
        so tests/embedders can still force the direct path.
        """
        if self._drive_online_available():
            return True
        override = self.__dict__.get("_require_drive_online")
        if override is not None:
            return bool(override())
        return False

    def _require_drive_online(self) -> bool:
        if self._drive_online_available():
            return True
        if not self.engine.online_mode:
            detail = (
                "Offline mode is on. Enable Online mode to use Google Drive "
                "actions. Local changes are still queued."
            )
        else:
            detail = (
                "Google Drive actions need an internet connection. "
                "The cached Drive snapshot remains browsable offline."
            )
        QMessageBox.warning(self, "Google Drive unavailable", detail)
        return False

    def _run_remote_action(
        self,
        action: Callable[[], object],
        success_message: str,
        failure_prefix: str,
    ) -> None:
        def worker() -> None:
            try:
                action()
            except Exception as exc:
                logger.warning("%s: %s", failure_prefix, exc)
                self.remoteActionFinished.emit(
                    False, f"{failure_prefix}: {exc}"
                )
                return
            self.remoteActionFinished.emit(True, success_message)

        threading.Thread(
            target=worker, name="drive-remote-action", daemon=True
        ).start()

    def _on_remote_action_finished(self, ok: bool, message: str) -> None:
        if self._stopped:
            return
        if ok:
            self.statusBar().showMessage(message, 5000)
            self.drive_monitor.request_sync()
            self._refresh_status()
            return
        QMessageBox.warning(self, "Google Drive action failed", message)

    def _selected_drive_folder_id(self) -> str:
        meta = self.engine.db.drive_inventory_meta()
        root_id = meta.root_id or "root"
        item = self._drive_tree.currentItem()
        if item is None:
            selected = self._drive_tree.selectedItems()
            item = selected[0] if selected else None
        if item is None:
            return root_id
        if bool(item.data(0, _DRIVE_IS_FOLDER_ROLE)):
            return str(item.data(0, _DRIVE_ID_ROLE))
        parent = item.parent()
        if parent is not None:
            return str(parent.data(0, _DRIVE_ID_ROLE))
        return root_id

    def _selected_drive_entries(self) -> list[dict[str, Any]]:
        items = self._drive_tree.selectedItems()
        if not items:
            current = self._drive_tree.currentItem()
            items = [current] if current is not None else []
        entries: list[dict[str, Any]] = []
        seen: set[str] = set()
        for item in items:
            if item is None or item.parent() is None:
                continue
            file_id = item.data(0, _DRIVE_ID_ROLE)
            if not file_id:
                continue
            key = str(file_id)
            if key in seen:
                continue
            seen.add(key)
            entries.append(
                {
                    "file_id": key,
                    "name": item.text(0),
                    "is_folder": bool(item.data(0, _DRIVE_IS_FOLDER_ROLE)),
                    "mime_type": str(item.data(0, _DRIVE_MIME_ROLE) or ""),
                }
            )
        return self._top_level_drive_items(entries)

    def _selected_drive_entry(self) -> dict[str, Any] | None:
        entries = self._selected_drive_entries()
        return entries[0] if entries else None

    def _top_level_drive_items(
        self, items: Sequence[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """Drop selected Drive descendants when an ancestor is also selected."""
        selected_ids = {str(item["file_id"]) for item in items}
        by_id = {
            cached.file_id: cached
            for cached in self.engine.db.list_drive_items()
        }
        top: list[dict[str, Any]] = []
        for item in items:
            current = by_id.get(str(item["file_id"]))
            seen: set[str] = set()
            skip = False
            while current is not None and current.parent_id:
                parent_id = current.parent_id
                if parent_id in selected_ids:
                    skip = True
                    break
                if parent_id in seen:
                    break
                seen.add(parent_id)
                current = by_id.get(parent_id)
            if not skip:
                top.append(item)
        return top

    def _new_drive_folder(self) -> None:
        parent_id = self._selected_drive_folder_id()
        name, ok = QInputDialog.getText(
            self, "New folder in Google Drive", "Folder name:"
        )
        if not ok:
            return
        try:
            folder_name = validate_item_name(name)
        except ValueError as exc:
            QMessageBox.warning(self, "Invalid name", str(exc))
            return
        if not self._drive_online_available():
            self.drive_queue.queue_create_folder(folder_name, parent_id)
            self.statusBar().showMessage(
                f"Drive folder '{folder_name}' queued until online", 5000
            )
            self._refresh_status()
            return
        self._run_remote_action(
            lambda: self.drive_service.create_folder(folder_name, parent_id),
            f"Drive folder '{folder_name}' created",
            f"Could not create folder '{folder_name}'",
        )

    def _new_drive_file(self) -> None:
        parent_id = self._selected_drive_folder_id()
        name, ok = QInputDialog.getText(
            self, "New file in Google Drive", "File name (with extension):"
        )
        if not ok:
            return
        try:
            file_name = validate_item_name(name)
        except ValueError as exc:
            QMessageBox.warning(self, "Invalid name", str(exc))
            return
        if not self._drive_online_available():
            self.drive_queue.queue_create_file(file_name, parent_id)
            self.statusBar().showMessage(
                f"Drive file '{file_name}' queued until online", 5000
            )
            self._refresh_status()
            return
        self._run_remote_action(
            lambda: self.drive_service.create_file(file_name, parent_id),
            f"Drive file '{file_name}' created",
            f"Could not create file '{file_name}'",
        )

    def _rename_drive_item(self) -> None:
        selected = self._selected_drive_entry()
        if selected is None:
            QMessageBox.information(
                self, "Rename", "Select a file or folder in Google Drive first."
            )
            return
        entries = self._selected_drive_entries()
        if len(entries) != 1:
            QMessageBox.information(
                self, "Rename", "Select only one item to rename."
            )
            return
        file_id = selected["file_id"]
        current_name = selected["name"]
        new_name, ok = QInputDialog.getText(
            self, "Rename in Google Drive", "New name:", text=current_name
        )
        if not ok:
            return
        try:
            cleaned = validate_item_name(new_name)
        except ValueError as exc:
            QMessageBox.warning(self, "Invalid name", str(exc))
            return
        if cleaned == current_name:
            return
        if not self._drive_online_available():
            self.drive_queue.queue_rename(file_id, cleaned)
            self.statusBar().showMessage(
                f"Drive rename to '{cleaned}' queued until online", 5000
            )
            self._refresh_status()
            return
        self._run_remote_action(
            lambda: self.drive_service.rename(file_id, cleaned),
            f"Drive item renamed to '{cleaned}'",
            f"Could not rename '{current_name}'",
        )

    def _delete_drive_item(self) -> None:
        if not self._require_drive_online():
            return
        entries = self._selected_drive_entries()
        if not entries:
            QMessageBox.information(
                self, "Delete", "Select one or more Google Drive items first."
            )
            return
        if len(entries) == 1:
            entry = entries[0]
            kind = "folder and its contents" if entry["is_folder"] else "file"
            prompt = (
                f"Move {kind} '{entry['name']}' to the Google Drive trash?"
            )
        else:
            preview = "\n".join(f"- {entry['name']}" for entry in entries[:10])
            if len(entries) > 10:
                preview += f"\n... and {len(entries) - 10} more"
            prompt = (
                f"Move {len(entries)} selected items to the Google Drive trash?\n\n"
                f"{preview}"
            )
        answer = QMessageBox.question(self, "Delete from Google Drive", prompt)
        if answer != QMessageBox.StandardButton.Yes:
            return
        ids = [str(entry["file_id"]) for entry in entries]

        def action() -> None:
            for file_id in ids:
                self.drive_service.delete(file_id)

        message = (
            f"'{entries[0]['name']}' moved to Google Drive trash"
            if len(entries) == 1
            else f"{len(entries)} Drive items moved to trash"
        )
        self._run_remote_action(
            action,
            message,
            "Could not delete selected Google Drive items",
        )

    def _move_drive_item(self) -> None:
        """Move selected Drive items to the My Drive root without a dialog."""
        if not self._require_drive_online():
            return
        entries = self._selected_drive_entries()
        if not entries:
            QMessageBox.information(
                self, "Move", "Select one or more Google Drive items first."
            )
            return
        self._move_drive_items_to_folder(
            entries, self._drive_root_id(), destination_label="My Drive"
        )

    def _new_folder(self) -> None:
        parent = self._target_directory()
        name, ok = QInputDialog.getText(self, "New folder", "Folder name:")
        if not ok:
            return
        name = name.strip()
        if not self._valid_name(name):
            QMessageBox.warning(self, "Invalid name", "Enter a valid single folder name.")
            return
        destination = parent / name
        if destination.exists():
            QMessageBox.warning(self, "Already exists", f"{destination.name} already exists.")
            return
        try:
            destination.mkdir()
        except OSError as exc:
            QMessageBox.critical(self, "Error", f"Could not create folder:\n{exc}")
            return
        self.engine.request_rescan()

    def _new_file(self) -> None:
        parent = self._target_directory()
        name, ok = QInputDialog.getText(self, "New file", "File name (with extension):")
        if not ok:
            return
        name = name.strip()
        if not self._valid_name(name):
            QMessageBox.warning(self, "Invalid name", "Enter a valid single file name.")
            return
        destination = parent / name
        if destination.exists():
            QMessageBox.warning(self, "Already exists", f"{destination.name} already exists.")
            return
        try:
            destination.touch()
        except OSError as exc:
            QMessageBox.critical(self, "Error", f"Could not create file:\n{exc}")
            return
        self.engine.request_rescan()

    def _rename_item(self) -> None:
        paths = self._selected_paths()
        if not paths:
            QMessageBox.information(self, "Rename", "Select a file or folder first.")
            return
        if len(paths) != 1:
            QMessageBox.information(
                self, "Rename", "Select only one file or folder to rename."
            )
            return
        source = paths[0]
        new_name, ok = QInputDialog.getText(self, "Rename", "New name:", text=source.name)
        if not ok:
            return
        new_name = new_name.strip()
        if not self._valid_name(new_name) or new_name == source.name:
            if new_name != source.name:
                QMessageBox.warning(self, "Invalid name", "Enter a valid single name.")
            return
        destination = source.with_name(new_name)
        if destination.exists():
            QMessageBox.warning(self, "Already exists", f"{new_name} already exists.")
            return
        try:
            source.rename(destination)
        except OSError as exc:
            QMessageBox.critical(self, "Error", f"Could not rename:\n{exc}")
            return
        self.engine.request_rescan()

    def _delete_item(self) -> None:
        paths = self._selected_paths()
        if not paths:
            QMessageBox.information(
                self, "Delete", "Select one or more files or folders first."
            )
            return
        if len(paths) == 1:
            prompt = (
                f"Delete '{paths[0].name}'?\n\n"
                "It will be removed locally and moved to the Google Drive trash."
            )
        else:
            preview = "\n".join(f"- {path.name}" for path in paths[:10])
            if len(paths) > 10:
                preview += f"\n... and {len(paths) - 10} more"
            prompt = (
                f"Delete {len(paths)} selected items?\n\n{preview}\n\n"
                "They will be removed locally and moved to the Google Drive trash."
            )
        answer = QMessageBox.question(self, "Delete", prompt)
        if answer != QMessageBox.StandardButton.Yes:
            return
        errors: list[str] = []
        deleted = 0
        for source in paths:
            try:
                if source.is_dir():
                    shutil.rmtree(source)
                else:
                    source.unlink()
                deleted += 1
            except OSError as exc:
                errors.append(f"{source.name}: {exc}")
        if deleted:
            self.engine.request_rescan()
        if errors:
            QMessageBox.critical(
                self, "Error", "Could not delete:\n" + "\n".join(errors)
            )

    def _move_item(self) -> None:
        """Send the selected local files/folders to the root of Google Drive."""
        paths = self._selected_paths()
        if not paths:
            QMessageBox.information(self, "Move", "Select a file or folder first.")
            return
        self._send_local_paths_to_drive(paths, self._drive_root_id())

    def _move_local_item_to_drive(self, source: Path) -> None:
        self._send_local_paths_to_drive([source], self._drive_root_id())

    def _drive_root_id(self) -> str:
        meta = self.engine.db.drive_inventory_meta()
        return meta.root_id or "root"

    # ------------------------- drag & drop transfers -------------------------

    def _handle_local_drop_on_local(self, sources: list[str], destination: str) -> None:
        self._move_local_paths([Path(source) for source in sources], Path(destination))

    def _handle_drive_drop_on_local(
        self, items: list[dict[str, Any]], destination: str
    ) -> None:
        self._receive_drive_items_to_local(items, Path(destination))

    def _handle_local_drop_on_drive(
        self, sources: list[str], destination_folder_id: str
    ) -> None:
        self._send_local_paths_to_drive(
            [Path(source) for source in sources], destination_folder_id
        )

    def _handle_drive_drop_on_drive(
        self, items: list[dict[str, Any]], destination_folder_id: str
    ) -> None:
        self._move_drive_items_to_folder(items, destination_folder_id)

    def _handle_place_local_drop(self, sources: list[str], place: str) -> None:
        paths = [Path(source) for source in sources]
        section, folder_key = parse_place_destination(place)
        if section == "drive":
            destination = folder_key or self._drive_root_id()
            self._send_local_paths_to_drive(paths, destination)
            return
        destination_dir = (
            Path(folder_key) if folder_key else self.engine.local_dir
        )
        self._move_local_paths(paths, destination_dir)

    def _handle_place_drive_drop(
        self, items: list[dict[str, Any]], place: str
    ) -> None:
        section, folder_key = parse_place_destination(place)
        if section == "drive":
            destination = folder_key or self._drive_root_id()
            self._move_drive_items_to_folder(items, destination)
            return
        destination_dir = (
            Path(folder_key) if folder_key else self.engine.local_dir
        )
        self._receive_drive_items_to_local(items, destination_dir)

    def _handle_tab_local_drop(self, sources: list[str], tab_index: int) -> None:
        paths = [Path(source) for source in sources]
        if tab_index == 1:
            self._send_local_paths_to_drive(paths, self._drive_root_id())
            return
        self._move_local_paths(paths, self.engine.local_dir)

    def _handle_tab_drive_drop(
        self, items: list[dict[str, Any]], tab_index: int
    ) -> None:
        if tab_index == 1:
            self._move_drive_items_to_folder(items, self._drive_root_id())
            return
        self._receive_drive_items_to_local(items, self.engine.local_dir)

    def _move_local_paths(
        self, sources: Sequence[Path], destination_dir: Path
    ) -> bool:
        root = self.engine.local_dir.resolve()
        try:
            resolved_destination = destination_dir.resolve()
            resolved_destination.relative_to(root)
        except (OSError, ValueError):
            QMessageBox.warning(
                self,
                "Invalid move",
                "Both items must be inside the local sync folder.",
            )
            return False
        if not resolved_destination.is_dir():
            QMessageBox.warning(
                self, "Invalid destination", "The destination is not a folder."
            )
            return False
        resolved_sources: list[Path] = []
        seen: set[str] = set()
        for source in sources:
            try:
                resolved_source = source.resolve()
                resolved_source.relative_to(root)
            except (OSError, ValueError):
                QMessageBox.warning(
                    self,
                    "Invalid move",
                    "Both items must be inside the local sync folder.",
                )
                return False
            if resolved_source == root or not resolved_source.exists():
                continue
            if resolved_source.is_dir() and (
                resolved_destination == resolved_source
                or resolved_source in resolved_destination.parents
            ):
                QMessageBox.warning(
                    self, "Invalid destination", "Cannot move a folder into itself."
                )
                return False
            key = str(resolved_source)
            if key not in seen:
                seen.add(key)
                resolved_sources.append(resolved_source)
        # If a folder and its contents are both selected, moving the folder is enough.
        resolved_set = set(resolved_sources)
        resolved_sources = [
            source
            for source in resolved_sources
            if not (set(source.parents) & resolved_set)
        ]

        movable = [
            source
            for source in resolved_sources
            if source.parent != resolved_destination
        ]
        for source in movable:
            target = resolved_destination / source.name
            if target.exists():
                QMessageBox.warning(
                    self, "Already exists", f"{target.name} already exists there."
                )
                return False
        moved = 0
        errors: list[str] = []
        for source in movable:
            target = resolved_destination / source.name
            try:
                shutil.move(str(source), str(target))
                moved += 1
            except OSError as exc:
                errors.append(f"{source.name}: {exc}")
        if moved:
            self.engine.request_rescan()
            self.statusBar().showMessage(
                f"Moved {moved} item(s) to '{resolved_destination.name or resolved_destination}'",
                3000,
            )
        if errors:
            QMessageBox.critical(
                self, "Error", "Could not move:\n" + "\n".join(errors)
            )
            return False
        return True

    def _copy_local_paths(
        self, sources: Sequence[Path], destination_dir: Path
    ) -> bool:
        root = self.engine.local_dir.resolve()
        try:
            resolved_destination = destination_dir.resolve()
            resolved_destination.relative_to(root)
        except (OSError, ValueError):
            QMessageBox.warning(
                self,
                "Invalid copy",
                "Both items must be inside the local sync folder.",
            )
            return False
        if not resolved_destination.is_dir():
            QMessageBox.warning(
                self, "Invalid destination", "The destination is not a folder."
            )
            return False
        resolved_sources: list[Path] = []
        seen: set[str] = set()
        for source in sources:
            try:
                resolved_source = source.resolve()
                resolved_source.relative_to(root)
            except (OSError, ValueError):
                QMessageBox.warning(
                    self,
                    "Invalid copy",
                    "Both items must be inside the local sync folder.",
                )
                return False
            if resolved_source == root or not resolved_source.exists():
                continue
            if resolved_source.is_dir() and (
                resolved_destination == resolved_source
                or resolved_source in resolved_destination.parents
            ):
                QMessageBox.warning(
                    self, "Invalid destination", "Cannot copy a folder into itself."
                )
                return False
            key = str(resolved_source)
            if key not in seen:
                seen.add(key)
                resolved_sources.append(resolved_source)
        resolved_set = set(resolved_sources)
        resolved_sources = [
            source
            for source in resolved_sources
            if not (set(source.parents) & resolved_set)
        ]
        copied = 0
        errors: list[str] = []
        for source in resolved_sources:
            try:
                copy_local_entry(source, resolved_destination)
                copied += 1
            except OSError as exc:
                errors.append(f"{source.name}: {exc}")
        if copied:
            self.engine.request_rescan()
            self.statusBar().showMessage(
                f"Copied {copied} item(s) to '{resolved_destination}'", 3000
            )
        if errors:
            QMessageBox.critical(
                self, "Error", "Could not copy:\n" + "\n".join(errors)
            )
            return False
        return True

    def _move_local_path(self, source: Path, destination_dir: Path) -> None:
        self._move_local_paths([source], destination_dir)

    def _send_local_paths_to_drive(
        self,
        sources: Sequence[Path],
        destination_folder_id: str,
        *,
        success_message: str | None = None,
        remove_local_sources: bool = False,
    ) -> bool:
        root = self.engine.local_dir.resolve()
        resolved_sources: list[Path] = []
        seen: set[str] = set()
        for source in sources:
            try:
                resolved = source.resolve()
                resolved.relative_to(root)
            except (OSError, ValueError):
                QMessageBox.warning(
                    self,
                    "Invalid source",
                    "The selected item is not inside the local sync folder.",
                )
                return False
            if not resolved.exists():
                continue
            key = str(resolved)
            if key in seen:
                continue
            seen.add(key)
            resolved_sources.append(resolved)
        if not resolved_sources:
            return False
        selected_set = set(resolved_sources)
        resolved_sources = [
            source
            for source in resolved_sources
            if not (set(source.parents) & selected_set)
        ]
        if not self._drive_transfer_online():
            queued = self.drive_queue.queue_local_to_drive(
                resolved_sources,
                destination_folder_id,
                remove_local_sources=remove_local_sources,
            )
            if queued:
                if remove_local_sources:
                    message = (
                        f"'{resolved_sources[0].name}' move to Google Drive queued until online"
                        if queued == 1
                        else f"{queued} moves to Google Drive queued until online"
                    )
                else:
                    message = (
                        f"'{resolved_sources[0].name}' send to Google Drive queued until online"
                        if queued == 1
                        else f"{queued} items queued to send to Google Drive until online"
                    )
                self.statusBar().showMessage(message, 5000)
                self._refresh_status()
            return bool(queued)
        remote_items = self.engine.db.list_remote_items()
        plans: list[
            tuple[
                Path,
                str,
                dict[str, tuple[str, str | None, bool]],
            ]
        ] = []
        for resolved in resolved_sources:
            relative = resolved.relative_to(root).as_posix()
            prefix = relative + "/"
            existing_items: dict[str, tuple[str, str | None, bool]] = {}
            for item in remote_items:
                if item.relative_path == relative:
                    suffix = ""
                elif item.relative_path.startswith(prefix):
                    suffix = item.relative_path[len(prefix):]
                else:
                    continue
                existing_items[suffix] = (
                    item.file_id,
                    item.md5,
                    item.item_type == ITEM_FOLDER,
                )
            plans.append((resolved, relative, existing_items))

        def action() -> None:
            for resolved, relative, existing_items in plans:
                transferred = self.drive_service.send_local_path_to_drive(
                    resolved,
                    destination_folder_id,
                    existing_items=existing_items,
                )
                self.engine.cancel_pending_for_prefix(relative)
                for entry in transferred:
                    if entry.relative_path:
                        rel_path = f"{relative}/{entry.relative_path}"
                        local_child = resolved / Path(*entry.relative_path.split("/"))
                    else:
                        rel_path = relative
                        local_child = resolved
                    digest = None
                    if not entry.is_folder and local_child.is_file():
                        digest = compute_md5(local_child)
                    self.engine.db.upsert_remote_item(
                        RemoteItem(
                            relative_path=rel_path,
                            file_id=entry.file_id,
                            item_type=ITEM_FOLDER if entry.is_folder else ITEM_FILE,
                            name=entry.name,
                            md5=digest,
                            local_present=True,
                        )
                    )
            local_delete_errors: list[str] = []
            if remove_local_sources:
                for resolved, relative, _existing in plans:
                    # Forget the mapping before deleting so the watcher treats
                    # the cut as a move out instead of trashing the remote copy.
                    self.engine.forget_local_path(relative)
                    try:
                        if resolved.is_dir():
                            shutil.rmtree(resolved)
                        else:
                            resolved.unlink()
                    except OSError as exc:
                        local_delete_errors.append(f"{resolved.name}: {exc}")
            # Keep the local copy for regular transfers; mappings now point to
            # the moved Drive items so the engine does not upload duplicates.
            self.engine.request_rescan()
            if local_delete_errors:
                raise OSError(
                    "Could not remove local source(s): "
                    + "; ".join(local_delete_errors)
                )

        if success_message:
            message = success_message
        elif remove_local_sources:
            if len(plans) == 1:
                message = f"'{plans[0][0].name}' moved to Google Drive"
            else:
                message = f"{len(plans)} items moved to Google Drive"
        elif len(plans) == 1:
            message = (
                f"'{plans[0][0].name}' sent to Google Drive (local copy kept)"
            )
        else:
            message = (
                f"{len(plans)} items sent to Google Drive (local copies kept)"
            )
        self._run_remote_action(
            action,
            message,
            "Could not send selected item(s) to Google Drive",
        )
        return True

    def _send_local_path_to_drive(
        self,
        source: Path,
        destination_folder_id: str,
        *,
        success_message: str | None = None,
    ) -> None:
        self._send_local_paths_to_drive(
            [source], destination_folder_id, success_message=success_message
        )

    def _receive_drive_items_to_local(
        self,
        items: Sequence[dict[str, Any]],
        destination_dir: Path,
        *,
        remove_drive_sources: bool = False,
    ) -> bool:
        root = self.engine.local_dir.resolve()
        try:
            destination = destination_dir.resolve()
            destination.relative_to(root)
        except (OSError, ValueError):
            QMessageBox.warning(
                self,
                "Invalid destination",
                "Drive items can only be saved inside the local sync folder.",
            )
            return False
        if not destination.is_dir():
            QMessageBox.warning(
                self, "Invalid destination", "The destination is not a folder."
            )
            return False
        normalized: list[dict[str, Any]] = []
        seen: set[str] = set()
        for item in items:
            file_id = str(item.get("file_id") or "")
            name = str(item.get("name") or "")
            if not file_id or not name or file_id in seen:
                continue
            seen.add(file_id)
            is_folder = bool(item.get("is_folder"))
            mime_type = str(item.get("mime_type") or "") or self._drive_mime_for(
                file_id, is_folder
            )
            normalized.append(
                {
                    "file_id": file_id,
                    "name": name,
                    "is_folder": is_folder,
                    "mime_type": mime_type,
                }
            )
        normalized = self._top_level_drive_items(normalized)
        if not normalized:
            return False
        if not self._drive_transfer_online():
            queued = self.drive_queue.queue_drive_to_local(
                normalized,
                destination,
                remove_drive_sources=remove_drive_sources,
            )
            if queued:
                if remove_drive_sources:
                    message = (
                        f"'{normalized[0]['name']}' move to local folder "
                        f"'{destination.name}' queued until online"
                        if queued == 1
                        else f"{queued} Drive moves to local folder "
                        f"'{destination.name}' queued until online"
                    )
                else:
                    message = (
                        f"'{normalized[0]['name']}' copy to local folder "
                        f"'{destination.name}' queued until online"
                        if queued == 1
                        else f"{queued} Drive copies to local folder "
                        f"'{destination.name}' queued until online"
                    )
                self.statusBar().showMessage(message, 5000)
                self._refresh_status()
            return bool(queued)

        def action() -> None:
            source_file_ids: set[str] = set()
            received_paths: list[str] = []
            for item in normalized:
                received = self.drive_service.receive_from_drive(
                    item["file_id"],
                    item["name"],
                    item["mime_type"],
                    destination,
                )
                for entry in received:
                    source_file_ids.add(entry.file_id)
                    try:
                        rel_path = (
                            entry.local_path.resolve().relative_to(root).as_posix()
                        )
                    except ValueError:
                        continue
                    received_paths.append(rel_path)
                    if remove_drive_sources:
                        continue
                    if entry.is_folder:
                        self.engine.cancel_pending_for_prefix(rel_path)
                        item_type = ITEM_FOLDER
                        digest = None
                    else:
                        item_type = ITEM_FILE
                        digest = (
                            compute_md5(entry.local_path)
                            if entry.local_path.is_file()
                            else None
                        )
                    self.engine.db.upsert_remote_item(
                        RemoteItem(
                            relative_path=rel_path,
                            file_id=entry.file_id,
                            item_type=item_type,
                            name=entry.name,
                            md5=digest,
                            local_present=True,
                        )
                    )
            if remove_drive_sources:
                for item in normalized:
                    self.drive_service.delete(item["file_id"])
                for rel_path in received_paths:
                    self.engine.db.delete_remote_prefix(rel_path)
                for mapping in self.engine.db.list_remote_items():
                    if mapping.file_id in source_file_ids:
                        self.engine.db.delete_remote_item(mapping.relative_path)
            self.engine.request_rescan()

        if remove_drive_sources:
            if len(normalized) == 1:
                message = (
                    f"'{normalized[0]['name']}' moved to local folder "
                    f"'{destination.name}'"
                )
            else:
                message = (
                    f"{len(normalized)} Drive items moved to local folder "
                    f"'{destination.name}'"
                )
            failure = "Could not move selected Drive item(s) to local folder"
        elif len(normalized) == 1:
            message = (
                f"'{normalized[0]['name']}' copied to local folder "
                f"'{destination.name}' (Drive copy kept)"
            )
            failure = "Could not copy selected Drive item(s) to local folder"
        else:
            message = (
                f"{len(normalized)} Drive items copied to local folder "
                f"'{destination.name}' (Drive copies kept)"
            )
            failure = "Could not copy selected Drive item(s) to local folder"
        self._run_remote_action(action, message, failure)
        return True

    def _receive_drive_item_to_local(
        self,
        file_id: str,
        name: str,
        destination_dir: Path,
        *,
        is_folder: bool = False,
        mime_type: str | None = None,
    ) -> None:
        self._receive_drive_items_to_local(
            [
                {
                    "file_id": file_id,
                    "name": name,
                    "is_folder": is_folder,
                    "mime_type": mime_type or "",
                }
            ],
            destination_dir,
        )

    def _drive_mime_for(self, file_id: str, is_folder: bool) -> str:
        if is_folder:
            return FOLDER_MIME_TYPE
        for item in self.engine.db.list_drive_items():
            if item.file_id == file_id:
                return item.mime_type
        return "application/octet-stream"

    def _is_drive_descendant(self, item_id: str, ancestor_id: str) -> bool:
        if item_id == ancestor_id:
            return True
        by_id = {item.file_id: item for item in self.engine.db.list_drive_items()}
        current = by_id.get(item_id)
        seen: set[str] = set()
        while current is not None and current.parent_id and current.parent_id not in seen:
            if current.parent_id == ancestor_id:
                return True
            seen.add(current.parent_id)
            current = by_id.get(current.parent_id)
        return False

    def _normalize_drive_transfer_items(
        self, items: Sequence[dict[str, Any]]
    ) -> tuple[str, dict[str, Any], list[dict[str, Any]]]:
        meta = self.engine.db.drive_inventory_meta()
        root_id = meta.root_id or "root"
        by_id = {
            cached.file_id: cached
            for cached in self.engine.db.list_drive_items()
        }
        normalized: list[dict[str, Any]] = []
        seen: set[str] = set()
        for item in items:
            file_id = str(item.get("file_id") or "")
            name = str(item.get("name") or "")
            if not file_id or not name or file_id in seen or file_id == root_id:
                continue
            seen.add(file_id)
            is_folder = bool(item.get("is_folder")) or (
                by_id[file_id].mime_type == FOLDER_MIME_TYPE
                if file_id in by_id
                else False
            )
            normalized.append(
                {
                    "file_id": file_id,
                    "name": name,
                    "is_folder": is_folder,
                }
            )
        return root_id, by_id, self._top_level_drive_items(normalized)

    def _move_drive_items_to_folder(
        self,
        items: Sequence[dict[str, Any]],
        destination_folder_id: str,
        *,
        destination_label: str | None = None,
    ) -> bool:
        if not self._require_drive_online():
            return False
        root_id, by_id, normalized = self._normalize_drive_transfer_items(items)
        destination = str(destination_folder_id or root_id)
        if not normalized:
            return False
        for item in normalized:
            if item["is_folder"] and self._is_drive_descendant(
                destination, item["file_id"]
            ):
                QMessageBox.warning(
                    self, "Invalid destination", "Cannot move a folder into itself."
                )
                return False
        movable = [
            item
            for item in normalized
            if not (
                str(item["file_id"]) in by_id
                and by_id[str(item["file_id"])].parent_id == destination
            )
        ]
        if not movable:
            return True

        def action() -> None:
            for item in movable:
                self.drive_service.move(item["file_id"], destination)

        if len(movable) == 1:
            message = f"'{movable[0]['name']}' moved in Google Drive"
            if destination_label:
                message = f"'{movable[0]['name']}' moved to '{destination_label}'"
        else:
            message = f"{len(movable)} items moved in Google Drive"
            if destination_label:
                message = f"{len(movable)} items moved to '{destination_label}'"
        self._run_remote_action(
            action,
            message,
            "Could not move selected Google Drive items",
        )
        return True

    def _copy_drive_items_to_folder(
        self,
        items: Sequence[dict[str, Any]],
        destination_folder_id: str,
        *,
        destination_label: str | None = None,
    ) -> bool:
        if not self._require_drive_online():
            return False
        root_id, _by_id, normalized = self._normalize_drive_transfer_items(items)
        destination = str(destination_folder_id or root_id)
        if not normalized:
            return False
        for item in normalized:
            if item["is_folder"] and self._is_drive_descendant(
                destination, item["file_id"]
            ):
                QMessageBox.warning(
                    self, "Invalid destination", "Cannot copy a folder into itself."
                )
                return False

        def action() -> None:
            for item in normalized:
                self.drive_service.copy_item(
                    item["file_id"],
                    item["name"],
                    item["is_folder"],
                    destination,
                )

        if len(normalized) == 1:
            message = f"'{normalized[0]['name']}' copied in Google Drive"
            if destination_label:
                message = (
                    f"'{normalized[0]['name']}' copied to '{destination_label}'"
                )
        else:
            message = f"{len(normalized)} items copied in Google Drive"
            if destination_label:
                message = f"{len(normalized)} items copied to '{destination_label}'"
        self._run_remote_action(
            action,
            message,
            "Could not copy selected Google Drive items",
        )
        return True

    def _move_drive_item_to_folder(
        self,
        file_id: str,
        name: str,
        is_folder: bool,
        destination_folder_id: str,
    ) -> None:
        self._move_drive_items_to_folder(
            [
                {
                    "file_id": file_id,
                    "name": name,
                    "is_folder": is_folder,
                }
            ],
            destination_folder_id,
        )

    @staticmethod
    def _valid_name(name: str) -> bool:
        return bool(name) and name not in (".", "..") and "/" not in name and "\\" not in name

    def _handle_double_click(self, index: QModelIndex) -> None:
        if not index.isValid():
            return
        path = Path(self._model.filePath(index))
        if path.is_dir():
            return
        self._rename_item()

    # ------------------------------ status ------------------------------

    def _refresh_status(self) -> None:
        status = self.engine.status()
        if hasattr(self, "_online_mode_check"):
            self._sync_online_mode_controls(status.online_mode)
        if not status.online_mode:
            self._online_label.setText("Offline mode (manual) - changes are queued")
            self._online_label.setStyleSheet("color: #ef6c00; font-weight: bold;")
        elif status.online is True:
            self._online_label.setText("Online")
            self._online_label.setStyleSheet("color: #2e7d32; font-weight: bold;")
        elif status.online is False:
            self._online_label.setText("Offline - changes are queued")
            self._online_label.setStyleSheet("color: #c62828; font-weight: bold;")
        else:
            self._online_label.setText("Checking connection...")
            self._online_label.setStyleSheet("color: #757575; font-weight: bold;")

        drive_pending = self.engine.db.drive_pending_count()
        total_pending = status.pending + drive_pending
        syncing = " (syncing...)" if status.syncing else ""
        self._pending_label.setText(f"Pending: {total_pending}{syncing}")
        self._message_label.setText(status.message)
        self._folder_label.setText(str(self.engine.local_dir))

        self._queue_title.setText(
            f"Pending changes (offline queue): {total_pending}"
        )
        revision = self.engine.db.queue_revision()
        if revision != self._last_queue_revision:
            self._last_queue_revision = revision
            operations = self.engine.pending_operations()
            drive_operations = self.engine.db.drive_pending_operations()
            self._queue_list.clear()
            for op, describer in [
                *((op, _describe_operation) for op in operations),
                *((op, _describe_drive_operation) for op in drive_operations),
            ]:
                text = describer(op)
                if op.attempts:
                    text += f"  [attempts: {op.attempts}]"
                self._queue_list.addItem(text)
        self._refresh_drive_inventory()

    # --------------------------- Google Drive view ---------------------------

    def _refresh_drive_inventory(self) -> None:
        meta = self.engine.db.drive_inventory_meta()
        if meta.revision != self._last_drive_revision:
            self._last_drive_revision = meta.revision
            self._rebuild_drive_tree(self.engine.db.list_drive_items(), meta.root_id)

        monitor_status = self.drive_monitor.status()
        parts: list[str] = []
        if monitor_status.syncing:
            parts.append("Updating Google Drive inventory...")
        else:
            if meta.initialized:
                parts.append(f"Cached Drive snapshot: {meta.count} item(s)")
                parts.append(f"Last sync: {_format_timestamp(meta.synced_at)}")
            else:
                parts.append("No Google Drive snapshot cached yet")
            if not self.engine.online_mode:
                parts.append("Offline mode (manual) - showing cached snapshot")
            elif monitor_status.online is False:
                parts.append("Offline - showing last saved snapshot")
            elif "error" in monitor_status.message.lower():
                parts.append(monitor_status.message)
            drive_pending = self.engine.db.drive_pending_count()
            if drive_pending:
                parts.append(f"{drive_pending} Drive change(s) queued")
        self._drive_status_label.setText(" | ".join(parts))

    def _rebuild_drive_tree(self, items: list, root_id: str | None) -> None:
        self._drive_tree.clear()
        self._drive_tree.root_folder_id = root_id or "root"
        root_node = QTreeWidgetItem(["My Drive", "Folder", "", ""])
        root_node.setData(0, _DRIVE_ID_ROLE, root_id or "root")
        folder_icon = self.style().standardIcon(QStyle.StandardPixmap.SP_DirIcon)
        file_icon = self.style().standardIcon(QStyle.StandardPixmap.SP_FileIcon)
        root_node.setIcon(0, folder_icon)
        root_node.setData(0, _DRIVE_IS_FOLDER_ROLE, True)
        root_node.setData(0, _DRIVE_MIME_ROLE, FOLDER_MIME_TYPE)
        self._drive_tree.addTopLevelItem(root_node)
        self._drive_tree_root = root_node

        items_by_id = {item.file_id: item for item in items}
        children: dict[str | None, list] = {}
        for item in items:
            parent = item.parent_id if item.parent_id in items_by_id else None
            if parent == item.file_id:
                parent = None
            children.setdefault(parent, []).append(item)

        def add_children(
            parent_node: QTreeWidgetItem,
            parent_id: str | None,
            current_path: str,
            seen: set[str],
        ) -> None:
            entries = sorted(
                children.get(parent_id, []),
                key=lambda entry: (
                    entry.mime_type != FOLDER_MIME_TYPE,
                    entry.name.lower(),
                ),
            )
            for entry in entries:
                is_folder = entry.mime_type == FOLDER_MIME_TYPE
                path = f"{current_path}/{entry.name}" if current_path else entry.name
                node = QTreeWidgetItem(
                    [
                        entry.name,
                        _describe_drive_type(entry.mime_type),
                        "-" if is_folder else _format_size(entry.size),
                        _format_timestamp(entry.modified_time),
                    ]
                )
                node.setToolTip(0, path)
                node.setData(0, _DRIVE_ID_ROLE, entry.file_id)
                node.setData(0, _DRIVE_IS_FOLDER_ROLE, is_folder)
                node.setData(0, _DRIVE_MIME_ROLE, entry.mime_type)
                if entry.web_view_link:
                    node.setData(0, _DRIVE_URL_ROLE, entry.web_view_link)
                node.setIcon(0, folder_icon if is_folder else file_icon)
                parent_node.addChild(node)
                if is_folder and entry.file_id not in seen:
                    seen.add(entry.file_id)
                    add_children(node, entry.file_id, path, seen)

        add_children(root_node, None, "", set())
        root_node.setExpanded(True)
        if self._drive_filter.text().strip():
            self._apply_drive_filter(self._drive_filter.text())

    def _apply_drive_filter(self, text: str) -> None:
        needle = (text or "").strip().lower()
        root = self._drive_tree_root
        if root is None:
            return

        def visit(item: QTreeWidgetItem) -> bool:
            haystack = " ".join(
                item.text(column)
                for column in range(self._drive_tree.columnCount())
            ).lower()
            own_match = not needle or needle in haystack
            child_match = False
            for index in range(item.childCount()):
                if visit(item.child(index)):
                    child_match = True
            visible = own_match or child_match
            item.setHidden(not visible)
            if needle and visible and child_match:
                item.setExpanded(True)
            return visible

        visit(root)

    def _handle_drive_double_click(self, item: QTreeWidgetItem, _column: int) -> None:
        url = item.data(0, _DRIVE_URL_ROLE)
        if url:
            QDesktopServices.openUrl(QUrl(str(url)))
            return
        if item.childCount():
            item.setExpanded(not item.isExpanded())

    # ------------------------------ tray/window ------------------------------

    def _show_window(self) -> None:
        self.showNormal()
        self.raise_()
        self.activateWindow()
        self.drive_monitor.request_sync(min_interval=5.0)
        self._refresh_status()

    def _on_tray_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason in (
            QSystemTrayIcon.ActivationReason.Trigger,
            QSystemTrayIcon.ActivationReason.DoubleClick,
        ):
            self._show_window()

    @property
    def has_tray(self) -> bool:
        return self._tray is not None

    def _shutdown(self) -> None:
        if self._stopped:
            return
        self._stopped = True
        self._timer.stop()
        self.drive_queue.stop()
        self.drive_monitor.close()
        self.engine.stop()
        self.engine.db.close()
        if self._tray is not None:
            self._tray.hide()

    def _quit(self) -> None:
        self._quitting = True
        self._shutdown()
        QApplication.quit()

    def closeEvent(self, event) -> None:  # noqa: N802 - Qt API
        if self._tray is not None and not self._quitting:
            event.ignore()
            self.hide()
            if not self._tray_hint_shown:
                self._tray_hint_shown = True
                self._tray.showMessage(
                    "Wallpapers Drive",
                    "Still running in the system tray. Use the tray icon to open or quit.",
                    QSystemTrayIcon.MessageIcon.Information,
                    4000,
                )
            return
        self._shutdown()
        super().closeEvent(event)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="wallpapers-tray",
        description="Graphical offline-first Google Drive sync (tray + window).",
    )
    parser.add_argument("--config", type=Path, help="Path to a TOML configuration file")
    parser.add_argument("--verbose", action="store_true", help="Enable verbose logging")
    args, qt_args = parser.parse_known_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%H:%M:%S",
    )
    try:
        config = load_config(config_file=args.config)
    except ConfigError as exc:
        logging.getLogger(__name__).error("Configuration error: %s", exc)
        return 2

    app = QApplication([sys.argv[0], *qt_args])
    app.setApplicationName("Wallpapers Drive")
    window = MainWindow(config)
    app.setQuitOnLastWindowClosed(not window.has_tray)
    app.aboutToQuit.connect(window._shutdown)
    window.show()
    return app.exec()
