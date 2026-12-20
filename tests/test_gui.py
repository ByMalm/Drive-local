import os
from pathlib import Path

from wallpapers_drive.database import DriveItemRecord


def test_main_window_smoke_offline(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication

    from wallpapers_drive.config import load_config
    from wallpapers_drive.gui import MainWindow

    local_dir = tmp_path / "local"
    local_dir.mkdir()
    config = load_config(
        env={},
        overrides={
            "local_dir": local_dir,
            "credentials_file": tmp_path / "credentials.json",
            "token_file": tmp_path / "token.json",
            "state_file": tmp_path / "state.json",
            "database_file": tmp_path / "sync.db",
            "connectivity_host": "127.0.0.1",
            "connectivity_port": 1,
            "connectivity_timeout": 0.05,
            "connectivity_interval": 0.05,
        },
    )
    app = QApplication.instance() or QApplication([])
    window = MainWindow(config)
    try:
        assert str(local_dir) in window._folder_label.text()
        assert window.windowTitle().startswith("Wallpapers Drive")

        # Cached metadata from the last online Drive scan is shown offline.
        window.engine.db.replace_drive_inventory(
            [
                DriveItemRecord(
                    "folder-1",
                    "Projects",
                    "application/vnd.google-apps.folder",
                    "root-real",
                ),
                DriveItemRecord(
                    "doc-1",
                    "Roadmap",
                    "application/vnd.google-apps.document",
                    "folder-1",
                    web_view_link="https://drive.google.com/file/d/doc-1/view",
                ),
                DriveItemRecord(
                    "file-1",
                    "photo.png",
                    "image/png",
                    "root-real",
                    size=2048,
                    modified_time="2026-12-19T05:00:00Z",
                ),
            ],
            "root-real",
            "token-1",
            "2026-12-19T05:00:00Z",
        )
        window._refresh_status()
        assert window._drive_tree.topLevelItemCount() == 1
        root = window._drive_tree.topLevelItem(0)
        assert root.childCount() == 2
        names = [root.child(i).text(0) for i in range(root.childCount())]
        assert names == ["Projects", "photo.png"]
        projects = root.child(0)
        assert projects.text(1) == "Folder"
        assert projects.childCount() == 1
        assert projects.child(0).text(0) == "Roadmap"
        assert projects.child(0).text(1) == "Google Docs"
        assert projects.child(0).data(0, 257) == "https://drive.google.com/file/d/doc-1/view"
        assert root.child(1).text(2) == "2.0 KB"
        assert "3 item(s)" in window._drive_status_label.text()

        # Filter keeps matching nodes and their ancestors visible.
        window._drive_filter.setText("photo")
        assert not root.isHidden()
        assert projects.isHidden()
        assert not root.child(1).isHidden()
        window._drive_filter.setText("")
        assert not projects.isHidden()

        # Both sections support drag-and-drop, with always-visible places.
        from wallpapers_drive.dnd import DriveTreeWidget, LocalTreeView, PlacesList

        assert isinstance(window._tree, LocalTreeView)
        assert isinstance(window._drive_tree, DriveTreeWidget)
        assert isinstance(window._places, PlacesList)
        assert window._places.count() == 2
        assert window._drive_tree.root_folder_id == "root-real"
        assert window._drive_tree.topLevelItem(0).data(0, 259) == (
            "application/vnd.google-apps.folder"
        )

        # Dropping a local file onto another local folder moves it on disk.
        source = local_dir / "photo.png"
        source.write_bytes(b"image")
        target_dir = local_dir / "Album"
        target_dir.mkdir()
        window._handle_local_drop_on_local([str(source)], str(target_dir))
        assert not source.exists()
        assert (target_dir / "photo.png").read_bytes() == b"image"

        # The Google Drive section has its own copy of the action toolbar.
        from PySide6.QtCore import Qt
        from PySide6.QtWidgets import QAbstractItemView, QPushButton

        button_texts = [button.text() for button in window.findChildren(QPushButton)]
        for label in ("New folder", "New file", "Rename", "Delete", "Move to..."):
            assert button_texts.count(label) >= 2

        # Both main trees use real move-based drag and drop without dialogs.
        for view in (window._tree, window._drive_tree):
            assert view.dragDropMode() == QAbstractItemView.DragDropMode.DragDrop
            assert view.defaultDropAction() == Qt.DropAction.MoveAction
            assert view.dragEnabled()
            assert view.acceptDrops()
        assert not window._tree.dragDropOverwriteMode()
        assert not window._drive_tree.dragDropOverwriteMode()
    finally:
        window._shutdown()
        app.processEvents()


def test_main_window_batch_actions(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtCore import QItemSelectionModel
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication, QInputDialog, QMessageBox

    from wallpapers_drive.config import load_config
    from wallpapers_drive.database import DriveItemRecord
    from wallpapers_drive.drive_actions import DriveTransferItem
    from wallpapers_drive.gui import MainWindow

    monkeypatch.setattr(
        QMessageBox,
        "question",
        lambda *args, **kwargs: QMessageBox.StandardButton.Yes,
    )
    local_dir = tmp_path / "local"
    local_dir.mkdir()
    config = load_config(
        env={},
        overrides={
            "local_dir": local_dir,
            "credentials_file": tmp_path / "credentials.json",
            "token_file": tmp_path / "token.json",
            "state_file": tmp_path / "state.json",
            "database_file": tmp_path / "sync.db",
            "connectivity_host": "127.0.0.1",
            "connectivity_port": 1,
            "connectivity_timeout": 0.05,
            "connectivity_interval": 0.05,
        },
    )
    app = QApplication.instance() or QApplication([])
    window = MainWindow(config)
    try:
        monkeypatch.setattr(window, "_require_drive_online", lambda: True)

        def run_immediately(action, success_message, failure_prefix):
            action()

        monkeypatch.setattr(window, "_run_remote_action", run_immediately)

        window.engine.db.replace_drive_inventory(
            [
                DriveItemRecord(
                    "folder-1",
                    "Projects",
                    "application/vnd.google-apps.folder",
                    "root-real",
                ),
                DriveItemRecord(
                    "file-1",
                    "a.png",
                    "image/png",
                    "root-real",
                ),
                DriveItemRecord(
                    "file-2",
                    "b.png",
                    "image/png",
                    "root-real",
                ),
                DriveItemRecord(
                    "file-3",
                    "inside.txt",
                    "text/plain",
                    "folder-1",
                ),
            ],
            "root-real",
            "token-1",
            "2026-12-19T05:00:00Z",
        )
        window._refresh_status()

        def select_local(*paths: Path) -> None:
            QTest.qWait(100)
            app.processEvents()
            selection = window._tree.selectionModel()
            selection.clearSelection()
            for path in paths:
                if path.parent != local_dir:
                    window._tree.expand(
                        window._model.index(str(path.parent))
                    )
                    QTest.qWait(50)
                index = window._model.index(str(path))
                assert index.isValid()
                selection.select(
                    index,
                    QItemSelectionModel.SelectionFlag.Select
                    | QItemSelectionModel.SelectionFlag.Rows,
                )
            QTest.qWait(20)
            app.processEvents()

        folder = local_dir / "Album"
        folder.mkdir()
        child = folder / "nested.txt"
        child.write_text("nested")
        one = local_dir / "one.txt"
        two = local_dir / "two.txt"
        one.write_text("one")
        two.write_text("two")

        # Selecting a folder and its child only operates on the parent.
        select_local(folder, child)
        assert window._selected_paths() == [folder]
        assert window._top_level_local_paths([folder, child]) == [folder]

        select_local(one, two)
        assert set(window._selected_paths()) == {one, two}

        # Rename applies only when exactly one local item is selected.
        information_messages: list[tuple[str, str]] = []
        monkeypatch.setattr(
            QMessageBox,
            "information",
            lambda _parent, title, message: information_messages.append(
                (title, message)
            ),
        )
        monkeypatch.setattr(
            QInputDialog,
            "getText",
            lambda *args, **kwargs: (_ for _ in ()).throw(
                AssertionError("rename dialog should not open for multi-selection")
            ),
        )
        window._rename_item()
        assert "one file or folder" in information_messages[-1][1]

        # Batch delete removes every selected local item.
        window._delete_item()
        assert not one.exists()
        assert not two.exists()

        # Batch local drag-and-drop moves all selected items at once.
        first = local_dir / "first.txt"
        second = local_dir / "second.txt"
        first.write_text("first")
        second.write_text("second")
        window._handle_local_drop_on_local(
            [str(first), str(second)], str(folder)
        )
        assert not first.exists()
        assert not second.exists()
        assert (folder / "first.txt").read_text() == "first"
        assert (folder / "second.txt").read_text() == "second"

        # Batch local Move to Drive sends each selected path and keeps copies.
        upload_a = local_dir / "upload-a.png"
        upload_b = local_dir / "upload-b.png"
        upload_a.write_bytes(b"a")
        upload_b.write_bytes(b"b")
        sent: list[tuple[Path, str]] = []

        class FakeDriveService:
            def __init__(self) -> None:
                self.moves: list[tuple[str, str]] = []
                self.deleted: list[str] = []

            def send_local_path_to_drive(
                self, path, destination_folder_id, *, existing_items=None
            ):
                sent.append((path, destination_folder_id))
                return [
                    DriveTransferItem(
                        relative_path="",
                        file_id=f"uploaded-{path.name}",
                        name=path.name,
                        is_folder=False,
                    )
                ]

            def move(self, file_id: str, destination_id: str) -> None:
                self.moves.append((file_id, destination_id))

            def delete(self, file_id: str) -> None:
                self.deleted.append(file_id)

        fake = FakeDriveService()
        window.drive_service = fake
        select_local(upload_a, upload_b)
        window._move_item()
        assert {path for path, _destination in sent} == {upload_a, upload_b}
        assert {destination for _path, destination in sent} == {"root-real"}
        assert upload_a.exists() and upload_b.exists()
        remote_paths = {
            item.relative_path: item.file_id
            for item in window.engine.db.list_remote_items()
        }
        assert remote_paths["upload-a.png"] == "uploaded-upload-a.png"
        assert remote_paths["upload-b.png"] == "uploaded-upload-b.png"

        # Batch drops onto Drive and onto the Places sidebar send all items.
        place_a = local_dir / "place-a.png"
        place_b = local_dir / "place-b.png"
        place_a.write_bytes(b"pa")
        place_b.write_bytes(b"pb")
        sent.clear()
        window._handle_place_local_drop([str(place_a), str(place_b)], "drive")
        assert {path for path, _destination in sent} == {place_a, place_b}
        assert {destination for _path, destination in sent} == {"root-real"}

        drop_a = local_dir / "drop-a.png"
        drop_b = local_dir / "drop-b.png"
        drop_a.write_bytes(b"da")
        drop_b.write_bytes(b"db")
        sent.clear()
        window._handle_local_drop_on_drive(
            [str(drop_a), str(drop_b)], "folder-1"
        )
        assert {path for path, _destination in sent} == {drop_a, drop_b}
        assert {destination for _path, destination in sent} == {"folder-1"}

        root = window._drive_tree.topLevelItem(0)
        by_name: dict[str, object] = {}

        def collect(item) -> None:
            by_name[item.text(0)] = item
            for index in range(item.childCount()):
                collect(item.child(index))

        collect(root)
        projects = by_name["Projects"]
        inside = by_name["inside.txt"]
        drive_a = by_name["a.png"]
        drive_b = by_name["b.png"]

        window._drive_tree.clearSelection()
        projects.setSelected(True)
        inside.setSelected(True)
        drive_b.setSelected(True)
        entries = window._selected_drive_entries()
        assert {entry["file_id"] for entry in entries} == {"folder-1", "file-2"}

        window._drive_tree.clearSelection()
        drive_a.setSelected(True)
        drive_b.setSelected(True)
        entries = window._selected_drive_entries()
        assert {entry["file_id"] for entry in entries} == {"file-1", "file-2"}

        # Rename only applies to a single Drive item.
        information_messages.clear()
        window._rename_drive_item()
        assert "Select only one item" in information_messages[-1][1]

        # Batch Drive delete trashes every selected item.
        window._delete_drive_item()
        assert fake.deleted == ["file-1", "file-2"]

        # Batch Drive Move to... sends selected items to My Drive root
        # directly (no destination list dialog). Dragging onto a folder
        # chooses that folder instead.
        monkeypatch.setattr(
            QInputDialog,
            "getItem",
            lambda *args, **kwargs: (_ for _ in ()).throw(
                AssertionError("destination list dialog should not open")
            ),
        )
        window._drive_tree.clearSelection()
        inside.setSelected(True)
        fake.moves.clear()
        window._move_drive_item()
        assert fake.moves == [("file-3", "root-real")]
        fake.moves.clear()
        window._handle_drive_drop_on_drive(
            [
                {"file_id": "file-1", "name": "a.png", "is_folder": False},
                {"file_id": "file-2", "name": "b.png", "is_folder": False},
            ],
            "folder-1",
        )
        assert set(fake.moves) == {("file-1", "folder-1"), ("file-2", "folder-1")}

        # Moving a folder into itself is rejected before any API call.
        warnings: list[tuple[str, str]] = []
        monkeypatch.setattr(
            QMessageBox,
            "warning",
            lambda _parent, title, message: warnings.append((title, message)),
        )
        fake.moves.clear()
        window._move_drive_items_to_folder(
            [{"file_id": "folder-1", "name": "Projects", "is_folder": True}],
            "folder-1",
        )
        assert fake.moves == []
        assert "folder into itself" in warnings[-1][1]
    finally:
        window._shutdown()
        app.processEvents()


def test_context_menus_and_clipboard_actions(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtCore import QItemSelectionModel, Qt
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication, QMessageBox

    from wallpapers_drive.config import load_config
    from wallpapers_drive.database import DriveItemRecord
    from wallpapers_drive.drive_actions import DriveTransferItem, ReceivedDriveItem
    from wallpapers_drive.gui import MainWindow

    monkeypatch.setattr(
        QMessageBox,
        "question",
        lambda *args, **kwargs: QMessageBox.StandardButton.Yes,
    )
    warnings: list[tuple[str, str]] = []
    monkeypatch.setattr(
        QMessageBox,
        "warning",
        lambda _parent, title, message: warnings.append((title, message)),
    )
    local_dir = tmp_path / "local"
    local_dir.mkdir()
    config = load_config(
        env={},
        overrides={
            "local_dir": local_dir,
            "credentials_file": tmp_path / "credentials.json",
            "token_file": tmp_path / "token.json",
            "state_file": tmp_path / "state.json",
            "database_file": tmp_path / "sync.db",
            "connectivity_host": "127.0.0.1",
            "connectivity_port": 1,
            "connectivity_timeout": 0.05,
            "connectivity_interval": 0.05,
        },
    )
    app = QApplication.instance() or QApplication([])
    window = MainWindow(config)
    try:
        monkeypatch.setattr(window, "_require_drive_online", lambda: True)

        def run_immediately(action, success_message, failure_prefix):
            action()

        monkeypatch.setattr(window, "_run_remote_action", run_immediately)
        window.engine.db.replace_drive_inventory(
            [
                DriveItemRecord(
                    "folder-1",
                    "Projects",
                    "application/vnd.google-apps.folder",
                    "root-real",
                ),
                DriveItemRecord("file-1", "a.png", "image/png", "root-real"),
                DriveItemRecord("file-2", "b.png", "image/png", "root-real"),
            ],
            "root-real",
            "token-1",
            "2026-12-19T05:00:00Z",
        )
        window._refresh_status()

        source = local_dir / "source.txt"
        source.write_text("source")
        folder = local_dir / "Folder"
        folder.mkdir()
        (folder / "inner.txt").write_text("inner")
        target = local_dir / "Target"
        target.mkdir()
        cutme = local_dir / "cutme.txt"
        cutme.write_text("cut")
        multi_a = local_dir / "multi-a.txt"
        multi_a.write_text("a")
        multi_b = local_dir / "multi-b.txt"
        multi_b.write_text("b")
        QTest.qWait(150)
        app.processEvents()

        assert (
            window._tree.contextMenuPolicy()
            == Qt.ContextMenuPolicy.CustomContextMenu
        )
        assert (
            window._drive_tree.contextMenuPolicy()
            == Qt.ContextMenuPolicy.CustomContextMenu
        )

        def select_local(*paths: Path) -> None:
            selection = window._tree.selectionModel()
            selection.clearSelection()
            for path in paths:
                index = window._model.index(str(path))
                assert index.isValid()
                selection.select(
                    index,
                    QItemSelectionModel.SelectionFlag.Select
                    | QItemSelectionModel.SelectionFlag.Rows,
                )
            app.processEvents()

        def labels(menu) -> list[str]:
            return [action.text() for action in menu.actions() if action.text()]

        def trigger(menu, label: str) -> None:
            for action in menu.actions():
                if action.text() == label:
                    action.trigger()
                    return
            raise AssertionError(f"menu action not found: {label}")

        # Right-click menu on a local file exposes the file-manager actions.
        select_local(source)
        source_index = window._model.index(str(source))
        window._select_local_index(source_index)
        menu = window._build_local_context_menu(source_index)
        assert labels(menu) == [
            "New folder",
            "New file",
            "Move to...",
            "Cut",
            "Copy",
            "Rename",
            "Delete",
        ]
        trigger(menu, "Copy")
        assert window._clipboard is not None
        assert window._clipboard.source == "local"
        assert window._clipboard.is_copy
        assert window._clipboard.paths == (source.resolve(),)

        # Right-clicking empty space offers Paste into the sync root.
        from PySide6.QtCore import QModelIndex

        blank_menu = window._build_local_context_menu(QModelIndex())
        assert labels(blank_menu) == ["New folder", "New file", "Paste"]
        trigger(blank_menu, "Paste")
        assert (local_dir / "source.txt").read_text() == "source"

        # Paste the copied file into the folder selected via context menu.
        select_local(target)
        target_index = window._model.index(str(target))
        menu = window._build_local_context_menu(target_index)
        assert labels(menu) == [
            "New folder",
            "New file",
            "Move to...",
            "Cut",
            "Copy",
            "Paste",
            "Rename",
            "Delete",
        ]
        trigger(menu, "Paste")
        assert source.exists()
        assert (target / "source.txt").read_text() == "source"
        # A second copy paste creates a unique name and keeps the clipboard.
        menu = window._build_local_context_menu(target_index)
        trigger(menu, "Paste")
        assert (target / "source (2).txt").read_text() == "source"
        assert window._clipboard is not None

        # Folders are copied recursively.
        select_local(folder)
        folder_index = window._model.index(str(folder))
        trigger(window._build_local_context_menu(folder_index), "Copy")
        select_local(target)
        trigger(
            window._build_local_context_menu(
                window._model.index(str(target))
            ),
            "Paste",
        )
        assert (target / "Folder" / "inner.txt").read_text() == "inner"
        assert (folder / "inner.txt").read_text() == "inner"

        # Cutting a local file and pasting it moves it and clears the clipboard.
        select_local(cutme)
        cut_index = window._model.index(str(cutme))
        menu = window._build_local_context_menu(cut_index)
        trigger(menu, "Cut")
        assert window._clipboard is not None and window._clipboard.is_cut
        select_local(target)
        trigger(
            window._build_local_context_menu(
                window._model.index(str(target))
            ),
            "Paste",
        )
        assert not cutme.exists()
        assert (target / "cutme.txt").read_text() == "cut"
        assert window._clipboard is None

        # Right-clicking one item of a multi-selection keeps the whole
        # selection (also when clicking another column) and copies every item.
        select_local(multi_a, multi_b)
        multi_a_index = window._model.index(str(multi_a))
        assert multi_a_index.isValid()
        window._select_local_index(multi_a_index.siblingAtColumn(1))
        assert {path.name for path in window._selected_paths()} == {
            "multi-a.txt",
            "multi-b.txt",
        }
        multi_menu = window._build_local_context_menu(multi_a_index)
        assert "Rename" not in labels(multi_menu)
        assert all(label in labels(multi_menu) for label in ("Cut", "Copy", "Delete"))
        trigger(multi_menu, "Copy")
        assert {path.name for path in window._clipboard.paths} == {
            "multi-a.txt",
            "multi-b.txt",
        }
        select_local(target)
        trigger(
            window._build_local_context_menu(
                window._model.index(str(target))
            ),
            "Paste",
        )
        assert (target / "multi-a.txt").read_text() == "a"
        assert (target / "multi-b.txt").read_text() == "b"

        # Right-clicking an unselected item collapses the selection to it.
        window._select_local_index(window._model.index(str(source)))
        assert [path.name for path in window._selected_paths()] == ["source.txt"]

        sent: list[tuple[Path, str]] = []

        class FakeDriveService:
            def __init__(self) -> None:
                self.moves: list[tuple[str, str]] = []
                self.deleted: list[str] = []
                self.copies: list[tuple[str, str, bool, str]] = []
                self.received: list[tuple[str, str, Path]] = []
                self.trashed: list[str] = []

            def send_local_path_to_drive(
                self, path, destination_folder_id, *, existing_items=None
            ):
                sent.append((path, destination_folder_id))
                return [
                    DriveTransferItem(
                        relative_path="",
                        file_id=f"uploaded-{path.name}",
                        name=path.name,
                        is_folder=path.is_dir(),
                    )
                ]

            def copy_item(
                self,
                file_id: str,
                name: str,
                is_folder: bool,
                destination_parent_id: str,
            ) -> str:
                self.copies.append(
                    (file_id, name, is_folder, destination_parent_id)
                )
                return "copied-id"

            def move(self, file_id: str, destination_id: str) -> None:
                self.moves.append((file_id, destination_id))

            def delete(self, file_id: str) -> None:
                self.trashed.append(file_id)

            def receive_from_drive(
                self, file_id, name, mime_type, destination_dir
            ):
                target_path = destination_dir / name
                target_path.write_bytes(b"downloaded")
                self.received.append((file_id, name, destination_dir))
                return [
                    ReceivedDriveItem(
                        file_id=file_id,
                        name=name,
                        mime_type=mime_type,
                        local_path=target_path,
                        is_folder=False,
                    )
                ]

        fake = FakeDriveService()
        window.drive_service = fake
        root = window._drive_tree.topLevelItem(0)
        by_name: dict[str, object] = {}

        def collect(item) -> None:
            by_name[item.text(0)] = item
            for index in range(item.childCount()):
                collect(item.child(index))

        collect(root)
        projects = by_name["Projects"]
        drive_a = by_name["a.png"]
        drive_b = by_name["b.png"]

        # Drive context menu: copy then paste into a Drive folder.
        window._clipboard = None
        window._select_drive_item(drive_a)
        drive_menu = window._build_drive_context_menu(drive_a)
        assert labels(drive_menu) == [
            "New folder",
            "New file",
            "Move to...",
            "Cut",
            "Copy",
            "Rename",
            "Delete",
        ]
        trigger(drive_menu, "Copy")
        assert window._clipboard is not None
        assert window._clipboard.source == "drive"
        assert window._clipboard.is_copy
        assert window._clipboard.items[0]["file_id"] == "file-1"
        assert labels(window._build_drive_context_menu(None)) == [
            "New folder",
            "New file",
            "Paste",
        ]

        window._select_drive_item(projects)
        drive_menu = window._build_drive_context_menu(projects)
        assert "Paste" in labels(drive_menu)
        trigger(drive_menu, "Paste")
        assert fake.copies == [("file-1", "a.png", False, "folder-1")]
        assert window._clipboard is not None

        # Drive cut/paste moves the item and clears the clipboard.
        window._clipboard = None
        window._select_drive_item(drive_b)
        trigger(window._build_drive_context_menu(drive_b), "Cut")
        assert window._clipboard is not None and window._clipboard.is_cut
        window._select_drive_item(projects)
        trigger(window._build_drive_context_menu(projects), "Paste")
        assert fake.moves == [("file-2", "folder-1")]
        assert window._clipboard is None

        # Right-clicking one item of a multi-selected Drive selection keeps
        # the selection, hides Rename and copies all selected items.
        window._drive_tree.clearSelection()
        window._select_drive_item(drive_a)
        drive_b.setSelected(True)
        window._select_drive_item(drive_a)
        assert {entry["name"] for entry in window._selected_drive_entries()} == {
            "a.png",
            "b.png",
        }
        multi_drive_menu = window._build_drive_context_menu(drive_a)
        assert "Rename" not in labels(multi_drive_menu)
        fake.copies.clear()
        trigger(multi_drive_menu, "Copy")
        window._select_drive_item(projects)
        trigger(window._build_drive_context_menu(projects), "Paste")
        assert set(fake.copies) == {
            ("file-1", "a.png", False, "folder-1"),
            ("file-2", "b.png", False, "folder-1"),
        }

        # Copying a folder into itself is rejected.
        fake.copies.clear()
        warnings.clear()
        assert not window._copy_drive_items_to_folder(
            [{"file_id": "folder-1", "name": "Projects", "is_folder": True}],
            "folder-1",
        )
        assert fake.copies == []
        assert "copy a folder into itself" in warnings[-1][1]

        # Cut a local file and paste it into Drive: it moves out of local sync.
        cross = local_dir / "cross.txt"
        cross.write_text("cross")
        QTest.qWait(100)
        select_local(cross)
        cross_index = window._model.index(str(cross))
        trigger(window._build_local_context_menu(cross_index), "Cut")
        sent.clear()
        window._paste_into_drive("folder-1")
        assert sent == [(cross.resolve(), "folder-1")]
        assert not cross.exists()
        assert window.engine.db.get_remote_item("cross.txt") is None
        assert window._clipboard is None

        # Cut a Drive item and paste it locally: download then trash the source.
        downloads = local_dir / "Downloads"
        downloads.mkdir()
        window._select_drive_item(drive_a)
        assert window._cut_drive_selection() is None
        assert window._clipboard is not None and window._clipboard.source == "drive"
        fake.trashed.clear()
        window._paste_into_local(downloads)
        assert (downloads / "a.png").read_bytes() == b"downloaded"
        assert fake.received == [("file-1", "a.png", downloads.resolve())]
        assert fake.trashed == ["file-1"]
        assert window._clipboard is None
        assert window.engine.db.get_remote_item("Downloads/a.png") is None
    finally:
        window._shutdown()
        app.processEvents()


def test_left_drag_between_local_and_drive_both_directions(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication

    from wallpapers_drive.config import load_config
    from wallpapers_drive.database import DriveItemRecord
    from wallpapers_drive.dnd import DropAwareTabBar
    from wallpapers_drive.drive_actions import DriveTransferItem, ReceivedDriveItem
    from wallpapers_drive.gui import MainWindow

    local_dir = tmp_path / "local"
    local_dir.mkdir()
    config = load_config(
        env={},
        overrides={
            "local_dir": local_dir,
            "credentials_file": tmp_path / "credentials.json",
            "token_file": tmp_path / "token.json",
            "state_file": tmp_path / "state.json",
            "database_file": tmp_path / "sync.db",
            "connectivity_host": "127.0.0.1",
            "connectivity_port": 1,
            "connectivity_timeout": 0.05,
            "connectivity_interval": 0.05,
        },
    )
    app = QApplication.instance() or QApplication([])
    window = MainWindow(config)
    try:
        assert isinstance(window._tabs.tabBar(), DropAwareTabBar)
        monkeypatch.setattr(window, "_require_drive_online", lambda: True)
        monkeypatch.setattr(
            window,
            "_run_remote_action",
            lambda action, success, failure: action(),
        )
        window.engine.db.replace_drive_inventory(
            [
                DriveItemRecord(
                    "folder-1",
                    "Projects",
                    "application/vnd.google-apps.folder",
                    "root-real",
                ),
                DriveItemRecord(
                    "file-2", "nested.png", "image/png", "folder-1"
                ),
            ],
            "root-real",
            "token-1",
            "2026-12-19T05:00:00Z",
        )
        sent: list[tuple[Path, str]] = []
        moves: list[tuple[str, str]] = []

        class FakeDriveService:
            def send_local_path_to_drive(
                self, path, destination_folder_id, *, existing_items=None
            ):
                sent.append((path, destination_folder_id))
                return [
                    DriveTransferItem(
                        relative_path="",
                        file_id=f"uploaded-{path.name}",
                        name=path.name,
                        is_folder=False,
                    )
                ]

            def move(self, file_id: str, destination_id: str) -> None:
                moves.append((file_id, destination_id))

            def receive_from_drive(
                self, file_id, name, mime_type, destination_dir
            ):
                target = destination_dir / name
                target.write_bytes(b"remote")
                return [
                    ReceivedDriveItem(
                        file_id=file_id,
                        name=name,
                        mime_type=mime_type,
                        local_path=target,
                        is_folder=False,
                    )
                ]

        window.drive_service = FakeDriveService()

        # Local -> Google Drive tab: sends to Drive root and keeps local copy.
        local_file = local_dir / "local.png"
        local_file.write_bytes(b"local")
        window._handle_tab_local_drop([str(local_file)], 1)
        assert sent == [(local_file.resolve(), "root-real")]
        assert local_file.exists()

        # Local -> Local tab: moves back to the local sync root.
        album = local_dir / "Album"
        album.mkdir()
        nested = album / "nested.txt"
        nested.write_text("nested")
        window._handle_tab_local_drop([str(nested)], 0)
        assert (local_dir / "nested.txt").read_text() == "nested"
        assert not nested.exists()

        # Drive -> Local tab: downloads into local sync root (Drive copy kept).
        window._handle_tab_drive_drop(
            [{"file_id": "file-2", "name": "remote.png", "is_folder": False}],
            0,
        )
        assert (local_dir / "remote.png").read_bytes() == b"remote"

        # Drive -> Google Drive tab: moves the item to My Drive root.
        window._handle_tab_drive_drop(
            [{"file_id": "file-2", "name": "nested.png", "is_folder": False}],
            1,
        )
        assert moves == [("file-2", "root-real")]
    finally:
        window._shutdown()
        app.processEvents()


def test_places_drag_hover_shows_only_main_folders_and_drops_on_exact_folder(
    tmp_path: Path, monkeypatch
):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtCore import QPointF
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication

    from wallpapers_drive.config import load_config
    from wallpapers_drive.database import DriveItemRecord
    from wallpapers_drive.dnd import (
        PLACE_NAME_ROLE,
        encode_drive_items_mime,
        encode_local_paths_mime,
    )
    from wallpapers_drive.drive_actions import (
        DriveTransferItem,
        ReceivedDriveItem,
    )
    from wallpapers_drive.gui import MainWindow

    local_dir = tmp_path / "local"
    local_dir.mkdir()
    album = local_dir / "Album"
    nested = album / "Nested"
    deep = nested / "Deep"
    deep.mkdir(parents=True)
    (local_dir / "Other").mkdir()
    config = load_config(
        env={},
        overrides={
            "local_dir": local_dir,
            "credentials_file": tmp_path / "credentials.json",
            "token_file": tmp_path / "token.json",
            "state_file": tmp_path / "state.json",
            "database_file": tmp_path / "sync.db",
            "connectivity_host": "127.0.0.1",
            "connectivity_port": 1,
            "connectivity_timeout": 0.05,
            "connectivity_interval": 0.05,
        },
    )
    app = QApplication.instance() or QApplication([])
    window = MainWindow(config)
    try:
        window.show()
        QTest.qWait(400)
        app.processEvents()
        window.engine.db.replace_drive_inventory(
            [
                DriveItemRecord(
                    "folder-1",
                    "Projects",
                    "application/vnd.google-apps.folder",
                    "root-real",
                ),
                DriveItemRecord(
                    "folder-2",
                    "Sub",
                    "application/vnd.google-apps.folder",
                    "folder-1",
                ),
                DriveItemRecord(
                    "file-1",
                    "remote.png",
                    "image/png",
                    "folder-2",
                ),
            ],
            "root-real",
            "token-1",
            "2026-12-19T05:00:00Z",
        )
        window._refresh_status()
        app.processEvents()
        places = window._places

        class DragEvent:
            def __init__(self, mime, position: QPointF) -> None:
                self._mime = mime
                self._position = position
                self.accepted = False

            def mimeData(self):
                return self._mime

            def position(self) -> QPointF:
                return self._position

            def setDropAction(self, _action) -> None:
                pass

            def accept(self) -> None:
                self.accepted = True

            def ignore(self) -> None:
                pass

        def place_item(name: str):
            for row in range(places.count()):
                item = places.item(row)
                label = item.data(PLACE_NAME_ROLE) or item.text()
                if label == name:
                    return item
            raise AssertionError(f"Places item not found: {name}")

        def place_names() -> list[str]:
            return [
                str(places.item(row).data(PLACE_NAME_ROLE) or places.item(row).text())
                for row in range(places.count())
            ]

        # Hovering a Places root unfolds only its main (direct) folders in
        # Places itself; it does not switch tabs and does not expand the tree.
        window._tabs.setCurrentIndex(1)
        local_mime = encode_local_paths_mime([local_dir / "photo.png"])
        local_root = place_item("Local sync")
        enter = DragEvent(local_mime, QPointF(places.visualItemRect(local_root).center()))
        places.dragEnterEvent(enter)
        app.processEvents()
        assert enter.accepted
        assert window._tabs.currentIndex() == 1
        assert place_names() == ["Local sync", "Album", "Other", "Google Drive"]
        assert "Nested" not in place_names()
        assert "Deep" not in place_names()

        # Hovering a child folder keeps Places at main-folder level only.
        album_item = place_item("Album")
        move = DragEvent(local_mime, QPointF(places.visualItemRect(album_item).center()))
        places.dragMoveEvent(move)
        app.processEvents()
        assert place_names() == ["Local sync", "Album", "Other", "Google Drive"]
        assert not window._tree.isExpanded(window._model.index(str(nested)))

        # Dropping on the Album row in Places moves the local file exactly there.
        source = local_dir / "photo.png"
        source.write_bytes(b"image")
        album_item = place_item("Album")
        drop = DragEvent(local_mime, QPointF(places.visualItemRect(album_item).center()))
        places.dropEvent(drop)
        app.processEvents()
        assert drop.accepted
        assert (album / "photo.png").read_bytes() == b"image"
        assert not source.exists()
        assert places.count() == 2

        # Drive roots also unfold only their main folders (Projects, not Sub).
        monkeypatch.setattr(window, "_require_drive_online", lambda: True)
        monkeypatch.setattr(
            window, "_run_remote_action", lambda action, success, failure: action()
        )
        sent: list[tuple[Path, str]] = []
        received: list[tuple[str, Path]] = []

        class FakeDriveService:
            def send_local_path_to_drive(
                self, path, destination_folder_id, *, existing_items=None
            ):
                sent.append((path, destination_folder_id))
                return [
                    DriveTransferItem(
                        relative_path="",
                        file_id=f"uploaded-{path.name}",
                        name=path.name,
                        is_folder=False,
                    )
                ]

            def receive_from_drive(
                self, file_id, name, mime_type, destination_dir
            ):
                received.append((file_id, destination_dir))
                target = destination_dir / name
                target.write_bytes(b"remote")
                return [
                    ReceivedDriveItem(
                        file_id=file_id,
                        name=name,
                        mime_type=mime_type,
                        local_path=target,
                        is_folder=False,
                    )
                ]

        window.drive_service = FakeDriveService()

        local_root = place_item("Local sync")
        enter = DragEvent(local_mime, QPointF(places.visualItemRect(local_root).center()))
        places.dragEnterEvent(enter)
        app.processEvents()
        drive_root = place_item("Google Drive")
        move = DragEvent(local_mime, QPointF(places.visualItemRect(drive_root).center()))
        places.dragMoveEvent(move)
        app.processEvents()
        assert place_names() == [
            "Local sync",
            "Album",
            "Other",
            "Google Drive",
            "Projects",
        ]
        assert "Sub" not in place_names()

        upload = local_dir / "drive-photo.png"
        upload.write_bytes(b"drive")
        upload_mime = encode_local_paths_mime([upload])
        projects_item = place_item("Projects")
        drop = DragEvent(
            upload_mime, QPointF(places.visualItemRect(projects_item).center())
        )
        places.dropEvent(drop)
        app.processEvents()
        assert drop.accepted
        assert sent == [(upload.resolve(), "folder-1")]
        assert upload.exists()

        # Dropping Drive items on a main local folder saves them exactly there.
        drive_mime = encode_drive_items_mime(
            [{"file_id": "file-1", "name": "remote.png", "is_folder": False}]
        )
        local_root = place_item("Local sync")
        enter = DragEvent(drive_mime, QPointF(places.visualItemRect(local_root).center()))
        places.dragEnterEvent(enter)
        app.processEvents()
        album_item = place_item("Album")
        drop = DragEvent(
            drive_mime, QPointF(places.visualItemRect(album_item).center())
        )
        places.dropEvent(drop)
        app.processEvents()
        assert drop.accepted
        assert received == [("file-1", album.resolve())]
        assert (album / "remote.png").read_bytes() == b"remote"
    finally:
        window._shutdown()
        app.processEvents()


def test_online_mode_toggle_queues_changes_and_persists(tmp_path: Path, monkeypatch):
    import time

    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication

    from wallpapers_drive.config import load_config
    from wallpapers_drive.gui import MainWindow

    local_dir = tmp_path / "local"
    local_dir.mkdir()
    config = load_config(
        env={},
        overrides={
            "local_dir": local_dir,
            "credentials_file": tmp_path / "credentials.json",
            "token_file": tmp_path / "token.json",
            "state_file": tmp_path / "state.json",
            "database_file": tmp_path / "sync.db",
            "connectivity_host": "127.0.0.1",
            "connectivity_port": 1,
            "connectivity_timeout": 0.05,
            "connectivity_interval": 0.05,
        },
    )
    app = QApplication.instance() or QApplication([])
    window = MainWindow(config)
    try:
        assert window._online_mode_check.isChecked()
        assert window.engine.online_mode is True
        assert window._online_mode_check.text() == "Online mode"

        window._online_mode_check.setChecked(False)
        assert window.engine.online_mode is False
        assert window.engine.status().online_mode is False
        assert window.engine.status().online is False
        assert window.engine.db.get_setting("online_mode") == "0"
        assert "Offline mode (manual)" in window._online_label.text()
        assert "Offline mode (manual)" in window._drive_status_label.text()

        # Local changes are queued while online mode is disabled.
        (local_dir / "queued.txt").write_text("saved for later")
        deadline = time.monotonic() + 4.0
        while time.monotonic() < deadline and window.engine.status().pending < 1:
            time.sleep(0.02)
        assert window.engine.status().pending >= 1

        window._refresh_status()
        assert window._last_queue_revision == window.engine.db.queue_revision()
        assert window._queue_list.count() == window.engine.status().pending
        queue_texts = [
            window._queue_list.item(i).text()
            for i in range(window._queue_list.count())
        ]
        assert any("queued.txt" in text for text in queue_texts)

        # Toggling back updates both controls and the persistent setting.
        window._online_mode_check.setChecked(True)
        assert window.engine.online_mode is True
        assert window.engine.db.get_setting("online_mode") == "1"
        if window._tray_online_action is not None:
            assert window._tray_online_action.isChecked()
    finally:
        window._shutdown()
        app.processEvents()


def test_context_menu_creates_drive_items_offline_and_replays_on_connect(
    tmp_path: Path, monkeypatch
):
    import time

    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtCore import QItemSelectionModel
    from PySide6.QtWidgets import QApplication, QInputDialog, QMessageBox

    from wallpapers_drive.config import load_config
    from wallpapers_drive.database import DriveItemRecord
    from wallpapers_drive.drive import FOLDER_MIME_TYPE
    from wallpapers_drive.dnd import DRIVE_ID_ROLE
    from wallpapers_drive.drive_queue import is_temp_drive_id
    from wallpapers_drive.gui import MainWindow

    monkeypatch.setattr(
        QMessageBox,
        "warning",
        lambda *args, **kwargs: None,
    )
    local_dir = tmp_path / "local"
    local_dir.mkdir()
    target_dir = local_dir / "Target"
    target_dir.mkdir()
    config = load_config(
        env={},
        overrides={
            "local_dir": local_dir,
            "credentials_file": tmp_path / "credentials.json",
            "token_file": tmp_path / "token.json",
            "state_file": tmp_path / "state.json",
            "database_file": tmp_path / "sync.db",
            "connectivity_host": "127.0.0.1",
            "connectivity_port": 1,
            "connectivity_timeout": 0.05,
            "connectivity_interval": 0.05,
        },
    )
    app = QApplication.instance() or QApplication([])
    window = MainWindow(config)
    try:
        window.engine.db.replace_drive_inventory(
            [
                DriveItemRecord(
                    "folder-1", "Projects", FOLDER_MIME_TYPE, "root-real"
                ),
                DriveItemRecord("file-1", "a.png", "image/png", "folder-1"),
            ],
            "root-real",
            "token-1",
            "2026-12-19T05:00:00Z",
        )
        window._refresh_status()

        class FakeDriveService:
            def __init__(self) -> None:
                self.folders: list[tuple[str, str, str]] = []
                self.files: list[tuple[str, str, str]] = []
                self.renames: list[tuple[str, str]] = []
                self._next = 0

            def _id(self) -> str:
                self._next += 1
                return f"real-{self._next}"

            def create_folder(self, name: str, parent_id: str) -> str:
                folder_id = self._id()
                self.folders.append((name, parent_id, folder_id))
                return folder_id

            def create_file(self, name: str, parent_id: str) -> str:
                file_id = self._id()
                self.files.append((name, parent_id, file_id))
                return file_id

            def rename(self, file_id: str, new_name: str) -> None:
                self.renames.append((file_id, new_name))

        fake = FakeDriveService()
        window.drive_service = fake
        window._online_mode_check.setChecked(False)

        answers = iter(
            [
                "LocalFolder",
                "LocalDoc.txt",
                "DriveFolder",
                "Inside.txt",
                "RootDoc.txt",
                "renamed.png",
            ]
        )
        monkeypatch.setattr(
            QInputDialog, "getText", lambda *args, **kwargs: (next(answers), True)
        )

        def labels(menu) -> list[str]:
            return [action.text() for action in menu.actions() if action.text()]

        def trigger(menu, label: str) -> None:
            for action in menu.actions():
                if action.text() == label:
                    action.trigger()
                    return
            raise AssertionError(f"menu action not found: {label}")

        def find_drive_node(name: str):
            root = window._drive_tree.topLevelItem(0)

            def visit(node):
                if node.text(0) == name:
                    return node
                for index in range(node.childCount()):
                    found = visit(node.child(index))
                    if found is not None:
                        return found
                return None

            return visit(root)

        # Right-click on a local folder creates a folder and a file inside it.
        window._tree.setCurrentIndex(window._model.index(str(target_dir)))
        selection = window._tree.selectionModel()
        selection.setCurrentIndex(
            window._model.index(str(target_dir)),
            QItemSelectionModel.SelectionFlag.ClearAndSelect
            | QItemSelectionModel.SelectionFlag.Rows,
        )
        local_menu = window._build_local_context_menu(
            window._model.index(str(target_dir))
        )
        assert labels(local_menu)[:2] == ["New folder", "New file"]
        trigger(local_menu, "New folder")
        trigger(local_menu, "New file")
        assert (target_dir / "LocalFolder").is_dir()
        assert (target_dir / "LocalDoc.txt").is_file()

        # Right-click on a Drive folder creates items offline optimistically.
        window._refresh_status()
        projects = find_drive_node("Projects")
        window._select_drive_item(projects)
        drive_menu = window._build_drive_context_menu(projects)
        assert labels(drive_menu)[:2] == ["New folder", "New file"]
        trigger(drive_menu, "New folder")
        window._refresh_status()
        created_folder = find_drive_node("DriveFolder")
        assert created_folder is not None
        temp_folder_id = created_folder.data(0, DRIVE_ID_ROLE)
        assert is_temp_drive_id(temp_folder_id)

        window._select_drive_item(created_folder)
        trigger(window._build_drive_context_menu(created_folder), "New file")
        window._refresh_status()
        inside = find_drive_node("Inside.txt")
        assert inside is not None
        temp_file_id = inside.data(0, DRIVE_ID_ROLE)
        assert is_temp_drive_id(temp_file_id)

        projects = find_drive_node("Projects")
        assert projects is not None
        window._select_drive_item(projects)
        trigger(window._build_drive_context_menu(projects), "New file")
        window._refresh_status()

        file_item = find_drive_node("a.png")
        window._select_drive_item(file_item)
        trigger(window._build_drive_context_menu(file_item), "Rename")
        window._refresh_status()

        assert fake.folders == [] and fake.files == [] and fake.renames == []
        assert window.engine.db.drive_pending_count() == 4
        cached = {item.file_id: item for item in window.engine.db.list_drive_items()}
        assert cached[temp_folder_id].name == "DriveFolder"
        assert cached[temp_file_id].name == "Inside.txt"
        assert cached[temp_file_id].parent_id == temp_folder_id
        assert cached["file-1"].name == "renamed.png"

        queue_texts = [
            window._queue_list.item(i).text()
            for i in range(window._queue_list.count())
        ]
        assert any("Drive: Create folder: DriveFolder" in text for text in queue_texts)
        assert any("Drive: Create file: Inside.txt" in text for text in queue_texts)
        assert any("Drive: Rename: a.png -> renamed.png" in text for text in queue_texts)

        # Simulated reconnect replays queued Drive actions in order.
        window.drive_queue.set_online(True)
        deadline = time.monotonic() + 4.0
        while (
            time.monotonic() < deadline
            and window.engine.db.drive_pending_count() > 0
        ):
            time.sleep(0.02)
        assert window.engine.db.drive_pending_count() == 0

        folder_id = fake.folders[0][2]
        inside_id = fake.files[0][2]
        root_doc_id = fake.files[1][2]
        assert fake.folders == [("DriveFolder", "folder-1", folder_id)]
        assert fake.files == [
            ("Inside.txt", folder_id, inside_id),
            ("RootDoc.txt", "folder-1", root_doc_id),
        ]
        assert fake.renames == [("file-1", "renamed.png")]

        cached = {item.file_id: item for item in window.engine.db.list_drive_items()}
        assert all(not is_temp_drive_id(item_id) for item_id in cached)
        assert cached[folder_id].name == "DriveFolder"
        assert cached[folder_id].parent_id == "folder-1"
        assert cached[inside_id].name == "Inside.txt"
        assert cached[inside_id].parent_id == folder_id
        assert cached[root_doc_id].name == "RootDoc.txt"
        assert cached[root_doc_id].parent_id == "folder-1"
        assert cached["file-1"].name == "renamed.png"

        window._refresh_status()
        assert find_drive_node("DriveFolder") is not None
        assert find_drive_node("Inside.txt") is not None
        assert find_drive_node("renamed.png") is not None
    finally:
        window._shutdown()
        app.processEvents()


def test_cross_section_moves_queue_offline_and_replay_on_connect(
    tmp_path: Path, monkeypatch
):
    import time

    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtCore import QItemSelectionModel
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication, QMessageBox

    from wallpapers_drive.config import load_config
    from wallpapers_drive.database import DriveItemRecord
    from wallpapers_drive.drive import FOLDER_MIME_TYPE
    from wallpapers_drive.drive_actions import (
        DriveTransferItem,
        ReceivedDriveItem,
    )
    from wallpapers_drive.gui import MainWindow

    monkeypatch.setattr(QMessageBox, "warning", lambda *args, **kwargs: None)
    local_dir = tmp_path / "local"
    local_dir.mkdir()
    downloads = local_dir / "Downloads"
    downloads.mkdir()
    config = load_config(
        env={},
        overrides={
            "local_dir": local_dir,
            "credentials_file": tmp_path / "credentials.json",
            "token_file": tmp_path / "token.json",
            "state_file": tmp_path / "state.json",
            "database_file": tmp_path / "sync.db",
            "connectivity_host": "127.0.0.1",
            "connectivity_port": 1,
            "connectivity_timeout": 0.05,
            "connectivity_interval": 0.05,
        },
    )
    app = QApplication.instance() or QApplication([])
    window = MainWindow(config)
    try:
        window.engine.db.replace_drive_inventory(
            [
                DriveItemRecord(
                    "folder-1", "Projects", FOLDER_MIME_TYPE, "root-real"
                ),
                DriveItemRecord(
                    "file-1", "existing.png", "image/png", "folder-1", size=10
                ),
                DriveItemRecord(
                    "file-2", "move-me.png", "image/png", "folder-1", size=20
                ),
            ],
            "root-real",
            "token-1",
            "2026-12-19T05:00:00Z",
        )

        class FakeDriveService:
            def __init__(self) -> None:
                self.sent: list[tuple[Path, str, dict]] = []
                self.received: list[tuple[str, str, Path]] = []
                self.deleted: list[str] = []
                self._next = 0

            def send_local_path_to_drive(
                self, path, destination_folder_id, *, existing_items=None
            ):
                source = Path(path)
                self.sent.append(
                    (
                        source,
                        destination_folder_id,
                        dict(existing_items or {}),
                    )
                )
                self._next += 1
                return [
                    DriveTransferItem(
                        relative_path="",
                        file_id=f"uploaded-{self._next}",
                        name=source.name,
                        is_folder=source.is_dir(),
                    )
                ]

            def receive_from_drive(
                self, file_id, name, mime_type, destination_dir
            ):
                destination = Path(destination_dir)
                self.received.append((file_id, name, destination))
                target = destination / name
                target.write_bytes(b"downloaded")
                return [
                    ReceivedDriveItem(
                        file_id=file_id,
                        name=name,
                        mime_type=mime_type,
                        local_path=target,
                        is_folder=False,
                    )
                ]

            def delete(self, file_id: str) -> None:
                self.deleted.append(file_id)

        fake = FakeDriveService()
        window.drive_service = fake
        window._online_mode_check.setChecked(False)
        window._refresh_status()

        def find_drive_node(name: str):
            root = window._drive_tree.topLevelItem(0)

            def visit(node):
                if node.text(0) == name:
                    return node
                for index in range(node.childCount()):
                    found = visit(node.child(index))
                    if found is not None:
                        return found
                return None

            return visit(root)

        # Cut a Drive item and paste it into a local folder while offline.
        existing_node = find_drive_node("existing.png")
        assert existing_node is not None
        window._select_drive_item(existing_node)
        window._cut_drive_selection()
        assert window._clipboard is not None
        window._paste_into_local(downloads)
        assert window._clipboard is None
        assert not (downloads / "existing.png").exists()

        # Drop another Drive item onto the local folder (copy semantics).
        window._handle_drive_drop_on_local(
            [
                {
                    "file_id": "file-2",
                    "name": "move-me.png",
                    "is_folder": False,
                    "mime_type": "image/png",
                }
            ],
            str(downloads),
        )

        # Cut a local file and paste it into a Drive folder (move).
        song = local_dir / "song.txt"
        song.write_text("song")
        QTest.qWait(120)
        song_index = window._model.index(str(song))
        assert song_index.isValid()
        window._select_local_index(song_index)
        window._cut_local_selection()
        assert window._clipboard is not None
        window._paste_into_drive("folder-1")
        assert window._clipboard is None
        assert song.exists()  # removed only once the transfer really runs

        # Drop another local file onto the Drive folder (send, keep local).
        photo = local_dir / "photo.png"
        photo.write_bytes(b"photo")
        QTest.qWait(120)
        window._handle_local_drop_on_drive([str(photo)], "folder-1")

        window._refresh_status()
        assert window.engine.db.drive_pending_count() == 4
        assert window.engine.transfer_barrier is True
        assert fake.sent == [] and fake.received == [] and fake.deleted == []
        assert song.exists() and photo.exists()
        assert list(downloads.iterdir()) == []

        ops = window.engine.db.drive_pending_operations()
        assert [op.operation for op in ops] == [
            "drive_drive_to_local",
            "drive_drive_to_local",
            "drive_local_to_drive",
            "drive_local_to_drive",
        ]
        assert ops[0].payload["item"]["file_id"] == "file-1"
        assert ops[0].payload["item"]["parent_id"] == "folder-1"
        assert ops[0].payload["destination_relative"] == "Downloads"
        assert ops[0].payload["remove_drive_sources"] is True
        assert ops[1].payload["item"]["file_id"] == "file-2"
        assert ops[1].payload["remove_drive_sources"] is False
        assert ops[2].payload["relative_path"] == "song.txt"
        assert ops[2].payload["destination_folder_id"] == "folder-1"
        assert ops[2].payload["remove_local_sources"] is True
        assert ops[3].payload["relative_path"] == "photo.png"
        assert ops[3].payload["remove_local_sources"] is False

        queue_texts = [
            window._queue_list.item(i).text()
            for i in range(window._queue_list.count())
        ]
        assert any(
            "Move Drive -> local: existing.png -> Downloads" in text
            for text in queue_texts
        )
        assert any(
            "Copy Drive -> local: move-me.png -> Downloads" in text
            for text in queue_texts
        )
        assert any(
            "Move local -> Drive: song.txt -> folder folder-1" in text
            for text in queue_texts
        )
        assert any(
            "Send local -> Drive: photo.png -> folder folder-1" in text
            for text in queue_texts
        )

        # Simulated reconnect replays all four transfers and removes the
        # cut sources from their original sections.
        window.drive_queue.set_online(True)
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and (
            window.engine.db.drive_pending_count() > 0
            or window.engine.transfer_barrier
        ):
            time.sleep(0.02)
        assert window.engine.db.drive_pending_count() == 0
        assert window.engine.transfer_barrier is False

        assert [(path, destination) for path, destination, _ in fake.sent] == [
            (song.resolve(), "folder-1"),
            (photo.resolve(), "folder-1"),
        ]
        assert [(file_id, name, destination) for file_id, name, destination in fake.received] == [
            ("file-1", "existing.png", downloads.resolve()),
            ("file-2", "move-me.png", downloads.resolve()),
        ]
        assert fake.deleted == ["file-1"]
        assert not song.exists()
        assert photo.exists()
        assert (downloads / "existing.png").read_bytes() == b"downloaded"
        assert (downloads / "move-me.png").read_bytes() == b"downloaded"

        assert window.engine.db.get_drive_item("file-1") is None
        assert window.engine.db.get_drive_item("file-2") is not None
        assert window.engine.db.get_remote_item("song.txt") is None
        assert window.engine.db.get_remote_item("photo.png") is not None
        assert window.engine.db.get_remote_item("Downloads/existing.png") is None
        assert (
            window.engine.db.get_remote_item("Downloads/move-me.png") is not None
        )
    finally:
        window._shutdown()
        app.processEvents()
