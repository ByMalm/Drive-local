import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QMimeData  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from wallpapers_drive.dnd import (  # noqa: E402
    DRIVE_ITEM_MIME,
    LOCAL_PATH_MIME,
    encode_drive_item_mime,
    encode_local_path_mime,
    parse_drive_item_mime,
    parse_local_path_mime,
)


def _app() -> QApplication:
    return QApplication.instance() or QApplication([])


def test_local_path_mime_roundtrip():
    _app()
    path = Path("/tmp/example folder/photo.png")
    mime = encode_local_path_mime(path)
    assert mime.hasFormat(LOCAL_PATH_MIME)
    assert parse_local_path_mime(mime) == path
    assert parse_drive_item_mime(mime) is None


def test_drive_item_mime_roundtrip_and_invalid_payloads():
    _app()
    mime = encode_drive_item_mime(
        "file-1",
        "Roadmap",
        False,
        "application/vnd.google-apps.document",
    )
    assert mime.hasFormat(DRIVE_ITEM_MIME)
    assert parse_drive_item_mime(mime) == {
        "file_id": "file-1",
        "name": "Roadmap",
        "is_folder": False,
        "mime_type": "application/vnd.google-apps.document",
    }
    assert parse_local_path_mime(mime) is None

    empty = QMimeData()
    assert parse_local_path_mime(empty) is None
    assert parse_drive_item_mime(empty) is None

    broken = QMimeData()
    broken.setData(DRIVE_ITEM_MIME, b"not-json")
    assert parse_drive_item_mime(broken) is None


def test_multi_item_mime_roundtrips_and_legacy_fallbacks():
    from wallpapers_drive.dnd import (
        DRIVE_ITEMS_MIME,
        LOCAL_PATHS_MIME,
        encode_drive_items_mime,
        encode_local_paths_mime,
        parse_drive_items_mime,
        parse_local_paths_mime,
    )

    _app()
    paths = [Path("/tmp/one.png"), Path("/tmp/two.png")]
    mime = encode_local_paths_mime(paths)
    assert mime.hasFormat(LOCAL_PATHS_MIME)
    assert parse_local_paths_mime(mime) == paths
    assert parse_drive_items_mime(mime) == []

    # Legacy single-item payloads are still accepted.
    legacy_local = encode_local_path_mime(Path("/tmp/legacy.png"))
    assert parse_local_paths_mime(legacy_local) == [Path("/tmp/legacy.png")]

    items = [
        {
            "file_id": "folder-1",
            "name": "Projects",
            "is_folder": True,
            "mime_type": "application/vnd.google-apps.folder",
        },
        {
            "file_id": "file-1",
            "name": "Roadmap",
            "is_folder": False,
            "mime_type": "application/vnd.google-apps.document",
        },
    ]
    drive_mime = encode_drive_items_mime(items)
    assert drive_mime.hasFormat(DRIVE_ITEMS_MIME)
    assert parse_drive_items_mime(drive_mime) == items
    assert parse_local_paths_mime(drive_mime) == []
    legacy_drive = encode_drive_item_mime("doc-1", "Notes", False, "text/plain")
    assert parse_drive_items_mime(legacy_drive) == [
        {
            "file_id": "doc-1",
            "name": "Notes",
            "is_folder": False,
            "mime_type": "text/plain",
        }
    ]

    broken = QMimeData()
    broken.setData(LOCAL_PATHS_MIME, b"not-json")
    broken.setData(DRIVE_ITEMS_MIME, b"not-json")
    assert parse_local_paths_mime(broken) == []
    assert parse_drive_items_mime(broken) == []


def test_tree_widgets_allow_multi_selection():
    from PySide6.QtWidgets import QAbstractItemView

    from wallpapers_drive.dnd import DriveTreeWidget, LocalTreeView, PlacesList

    _app()
    for widget in (LocalTreeView(), DriveTreeWidget(), PlacesList()):
        if isinstance(widget, PlacesList):
            assert (
                widget.selectionMode()
                == QAbstractItemView.SelectionMode.SingleSelection
            )
        else:
            assert (
                widget.selectionMode()
                == QAbstractItemView.SelectionMode.ExtendedSelection
            )


def test_drop_events_emit_all_dragged_items(tmp_path):
    from PySide6.QtCore import QPointF

    from wallpapers_drive.dnd import (
        DriveTreeWidget,
        LocalTreeView,
        PlacesList,
        encode_drive_items_mime,
        encode_local_paths_mime,
    )

    _app()

    class FakeEvent:
        def __init__(self, mime: QMimeData) -> None:
            self._mime = mime
            self.accepted = False
            self.ignored = False

        def mimeData(self) -> QMimeData:
            return self._mime

        def position(self) -> QPointF:
            return QPointF(-1, -1)

        def setDropAction(self, _action) -> None:
            pass

        def accept(self) -> None:
            self.accepted = True

        def ignore(self) -> None:
            self.ignored = True

    local_paths = [tmp_path / "one.png", tmp_path / "two.png"]
    drive_items = [
        {"file_id": "file-1", "name": "one.png", "is_folder": False, "mime_type": ""},
        {"file_id": "folder-1", "name": "Album", "is_folder": True, "mime_type": ""},
    ]

    local_tree = LocalTreeView()
    local_tree.root_path = tmp_path
    local_captured: list[tuple[list[str], str]] = []
    drive_captured: list[tuple[list[dict], str]] = []
    local_tree.localDropped.connect(
        lambda sources, destination: local_captured.append((list(sources), destination))
    )
    local_tree.driveDropped.connect(
        lambda items, destination: drive_captured.append((list(items), destination))
    )
    event = FakeEvent(encode_local_paths_mime(local_paths))
    local_tree.dropEvent(event)
    assert event.accepted
    assert local_captured == [([str(path) for path in local_paths], str(tmp_path))]
    event = FakeEvent(encode_drive_items_mime(drive_items))
    local_tree.dropEvent(event)
    assert drive_captured == [(drive_items, str(tmp_path))]

    drive_tree = DriveTreeWidget()
    drive_tree.root_folder_id = "root-id"
    local_on_drive: list[tuple[list[str], str]] = []
    drive_on_drive: list[tuple[list[dict], str]] = []
    drive_tree.localDroppedOnDrive.connect(
        lambda sources, destination: local_on_drive.append(
            (list(sources), destination)
        )
    )
    drive_tree.driveDroppedOnDrive.connect(
        lambda items, destination: drive_on_drive.append((list(items), destination))
    )
    event = FakeEvent(encode_local_paths_mime(local_paths))
    drive_tree.dropEvent(event)
    assert event.accepted
    assert local_on_drive == [([str(path) for path in local_paths], "root-id")]
    event = FakeEvent(encode_drive_items_mime(drive_items))
    drive_tree.dropEvent(event)
    assert drive_on_drive == [(drive_items, "root-id")]

    places = PlacesList()
    place_local: list[tuple[list[str], str]] = []
    place_drive: list[tuple[list[dict], str]] = []
    places.localDropped.connect(
        lambda sources, place: place_local.append((list(sources), place))
    )
    places.driveDropped.connect(
        lambda items, place: place_drive.append((list(items), place))
    )
    event = FakeEvent(encode_local_paths_mime(local_paths))
    places.dropEvent(event)
    assert event.accepted
    assert place_local == [([str(path) for path in local_paths], "local")]
    event = FakeEvent(encode_drive_items_mime(drive_items))
    places.dropEvent(event)
    assert place_drive == [(drive_items, "local")]


def test_drop_targets_use_hovered_folder_and_highlight_destination(tmp_path):
    from PySide6.QtCore import QPointF
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import (
        QFileSystemModel,
        QListWidgetItem,
        QTreeWidgetItem,
    )

    from wallpapers_drive.dnd import (
        DRIVE_ID_ROLE,
        DRIVE_IS_FOLDER_ROLE,
        PLACE_ROLE,
        DriveTreeWidget,
        LocalTreeView,
        PlacesList,
        encode_drive_items_mime,
        encode_local_paths_mime,
    )

    app = _app()

    class PositionedEvent:
        def __init__(self, mime: QMimeData, position: QPointF) -> None:
            self._mime = mime
            self._position = position
            self.accepted = False
            self.ignored = False

        def mimeData(self) -> QMimeData:
            return self._mime

        def position(self) -> QPointF:
            return self._position

        def setDropAction(self, _action) -> None:
            pass

        def accept(self) -> None:
            self.accepted = True

        def ignore(self) -> None:
            self.ignored = True

    folder = tmp_path / "Album"
    folder.mkdir()
    source = tmp_path / "photo.png"
    source.write_bytes(b"image")

    model = QFileSystemModel()
    model.setRootPath(str(tmp_path))
    local_tree = LocalTreeView()
    local_tree.root_path = tmp_path
    local_tree.setModel(model)
    local_tree.setRootIndex(model.index(str(tmp_path)))
    local_tree.resize(500, 300)
    local_tree.show()
    QTest.qWait(250)
    app.processEvents()
    folder_index = model.index(str(folder))
    folder_rect = local_tree.visualRect(folder_index)
    assert folder_rect.isValid()
    local_events: list[tuple[list[str], str]] = []
    local_tree.localDropped.connect(
        lambda sources, destination: local_events.append((list(sources), destination))
    )
    center = QPointF(folder_rect.center())
    mime = encode_local_paths_mime([source])
    move_event = PositionedEvent(mime, center)
    local_tree.dragMoveEvent(move_event)
    assert move_event.accepted
    assert local_tree._drop_rect.top() == folder_rect.top()
    drop_event = PositionedEvent(mime, center)
    local_tree.dropEvent(drop_event)
    assert drop_event.accepted
    assert local_events == [([str(source)], str(folder.resolve()))]
    assert not local_tree._drop_rect.isValid()
    local_tree.close()

    # Drive drops resolve the folder under the cursor (or the parent folder
    # when dropped onto a file) and highlight it.
    drive_tree = DriveTreeWidget()
    drive_tree.root_folder_id = "root-id"
    root = QTreeWidgetItem(["My Drive"])
    root.setData(0, DRIVE_ID_ROLE, "root-id")
    root.setData(0, DRIVE_IS_FOLDER_ROLE, True)
    album = QTreeWidgetItem(["Album"])
    album.setData(0, DRIVE_ID_ROLE, "folder-1")
    album.setData(0, DRIVE_IS_FOLDER_ROLE, True)
    file_item = QTreeWidgetItem(["a.png"])
    file_item.setData(0, DRIVE_ID_ROLE, "file-1")
    file_item.setData(0, DRIVE_IS_FOLDER_ROLE, False)
    root.addChild(album)
    root.addChild(file_item)
    drive_tree.addTopLevelItem(root)
    root.setExpanded(True)
    drive_tree.resize(500, 300)
    drive_tree.show()
    QTest.qWait(100)
    app.processEvents()
    album_rect = drive_tree.visualItemRect(album)
    assert album_rect.isValid()
    drive_events: list[tuple[list[dict], str]] = []
    drive_tree.driveDroppedOnDrive.connect(
        lambda items, destination: drive_events.append((list(items), destination))
    )
    drive_mime = encode_drive_items_mime(
        [{"file_id": "file-2", "name": "b.png", "is_folder": False}]
    )
    drive_event = PositionedEvent(drive_mime, QPointF(album_rect.center()))
    drive_tree.dragMoveEvent(drive_event)
    assert drive_event.accepted
    assert drive_tree._drop_rect.top() == album_rect.top()
    drive_event = PositionedEvent(drive_mime, QPointF(album_rect.center()))
    drive_tree.dragEnterEvent(drive_event)
    drop_event = PositionedEvent(drive_mime, QPointF(album_rect.center()))
    drive_tree.dropEvent(drop_event)
    assert drive_events == [
        (
            [
                {
                    "file_id": "file-2",
                    "name": "b.png",
                    "is_folder": False,
                    "mime_type": "",
                }
            ],
            "folder-1",
        )
    ]
    drive_tree.close()

    places = PlacesList()
    for label, key in (("Local sync", "local"), ("Google Drive", "drive")):
        item = QListWidgetItem(label)
        item.setData(PLACE_ROLE, key)
        places.addItem(item)
    places.resize(180, 200)
    places.show()
    QTest.qWait(100)
    app.processEvents()
    drive_place_rect = places.visualItemRect(places.item(1))
    place_events: list[tuple[list[str], str]] = []
    place_hovered: list[str] = []
    places.localDropped.connect(
        lambda sources, place: place_events.append((list(sources), place))
    )
    places.placeHovered.connect(place_hovered.append)
    place_event = PositionedEvent(mime, QPointF(drive_place_rect.center()))
    places.dragMoveEvent(place_event)
    assert place_hovered == ["drive"]
    assert places._drop_rect.top() == drive_place_rect.top()
    drop_event = PositionedEvent(mime, QPointF(drive_place_rect.center()))
    places.dropEvent(drop_event)
    assert place_events == [([str(source)], "drive")]
    places.close()


def test_tab_bar_switches_pages_and_accepts_cross_section_drops():
    from PySide6.QtCore import QPointF
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QTabWidget, QWidget

    from wallpapers_drive.dnd import (
        DropAwareTabBar,
        encode_drive_items_mime,
        encode_local_paths_mime,
    )

    app = _app()

    class PositionedEvent:
        def __init__(self, mime: QMimeData, position: QPointF) -> None:
            self._mime = mime
            self._position = position
            self.accepted = False
            self.ignored = False

        def mimeData(self) -> QMimeData:
            return self._mime

        def position(self) -> QPointF:
            return self._position

        def setDropAction(self, _action) -> None:
            pass

        def accept(self) -> None:
            self.accepted = True

        def ignore(self) -> None:
            self.ignored = True

    tabs = QTabWidget()
    tab_bar = DropAwareTabBar(tabs)
    tabs.setTabBar(tab_bar)
    tabs.addTab(QWidget(), "Local sync")
    tabs.addTab(QWidget(), "Google Drive")
    tabs.resize(420, 240)
    tabs.show()
    QTest.qWait(100)
    app.processEvents()
    assert tabs.currentIndex() == 0

    local_events: list[tuple[list[str], int]] = []
    drive_events: list[tuple[list[dict], int]] = []
    tab_bar.localDropped.connect(
        lambda sources, index: local_events.append((list(sources), index))
    )
    tab_bar.driveDropped.connect(
        lambda items, index: drive_events.append((list(items), index))
    )

    drive_tab_pos = QPointF(tab_bar.tabRect(1).center())
    local_mime = encode_local_paths_mime([Path("/tmp/photo.png")])
    enter = PositionedEvent(local_mime, drive_tab_pos)
    tab_bar.dragEnterEvent(enter)
    assert enter.accepted
    assert tabs.currentIndex() == 1
    assert tab_bar._drag_tab_index == 1
    move = PositionedEvent(local_mime, drive_tab_pos)
    tab_bar.dragMoveEvent(move)
    assert tabs.currentIndex() == 1
    drop = PositionedEvent(local_mime, drive_tab_pos)
    tab_bar.dropEvent(drop)
    assert drop.accepted
    assert local_events == [(["/tmp/photo.png"], 1)]
    assert tab_bar._drag_tab_index is None

    local_tab_pos = QPointF(tab_bar.tabRect(0).center())
    drive_mime = encode_drive_items_mime(
        [{"file_id": "file-1", "name": "a.png", "is_folder": False}]
    )
    enter = PositionedEvent(drive_mime, local_tab_pos)
    tab_bar.dragEnterEvent(enter)
    assert enter.accepted
    assert tabs.currentIndex() == 0
    drop = PositionedEvent(drive_mime, local_tab_pos)
    tab_bar.dropEvent(drop)
    assert drive_events == [
        (
            [
                {
                    "file_id": "file-1",
                    "name": "a.png",
                    "is_folder": False,
                    "mime_type": "",
                }
            ],
            0,
        )
    ]
    tabs.close()


def test_places_unfold_only_main_folders_and_drop_on_exact_destination(tmp_path):
    from PySide6.QtCore import QPointF
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QListWidgetItem

    from wallpapers_drive.dnd import (
        PLACE_NAME_ROLE,
        PLACE_ROLE,
        PlacesList,
        encode_drive_items_mime,
        encode_local_paths_mime,
        format_place_destination,
        parse_place_destination,
    )

    app = _app()

    class PositionedEvent:
        def __init__(self, mime: QMimeData, position: QPointF) -> None:
            self._mime = mime
            self._position = position
            self.accepted = False

        def mimeData(self) -> QMimeData:
            return self._mime

        def position(self) -> QPointF:
            return self._position

        def setDropAction(self, _action) -> None:
            pass

        def accept(self) -> None:
            self.accepted = True

        def ignore(self) -> None:
            pass

    album = tmp_path / "Album"
    nested = album / "Nested"
    nested.mkdir(parents=True)
    other = tmp_path / "Other"
    other.mkdir()
    local_children = {
        None: [("Other", str(other)), ("Album", str(album))],
        str(album): [("Nested", str(nested))],
    }
    drive_children = {
        None: [("Projects", "folder-1"), ("Archive", "folder-2")],
        "folder-1": [("Sub", "folder-3")],
    }

    places = PlacesList()
    for label, key in (("Local sync", "local"), ("Google Drive", "drive")):
        item = QListWidgetItem(label)
        item.setData(PLACE_ROLE, key)
        places.addItem(item)
    places.set_folder_provider("local", lambda key: local_children.get(key, []))
    places.set_folder_provider("drive", lambda key: drive_children.get(key, []))
    places.resize(240, 320)
    places.show()
    QTest.qWait(100)
    app.processEvents()

    def item_named(name: str):
        for row in range(places.count()):
            item = places.item(row)
            label = item.data(PLACE_NAME_ROLE) or item.text()
            if label == name:
                return item
        raise AssertionError(f"missing Places row: {name}")

    def labels() -> list[str]:
        return [
            str(places.item(row).data(PLACE_NAME_ROLE) or places.item(row).text())
            for row in range(places.count())
        ]

    mime = encode_local_paths_mime([tmp_path / "photo.png"])
    local_root = item_named("Local sync")
    enter = PositionedEvent(mime, QPointF(places.visualItemRect(local_root).center()))
    places.dragEnterEvent(enter)
    app.processEvents()
    assert enter.accepted
    assert labels() == ["Local sync", "Album", "Other", "Google Drive"]
    assert "Nested" not in labels()

    # Hovering a main folder does not unfold its nested children.
    album_item = item_named("Album")
    places.dragMoveEvent(
        PositionedEvent(mime, QPointF(places.visualItemRect(album_item).center()))
    )
    app.processEvents()
    assert labels() == ["Local sync", "Album", "Other", "Google Drive"]
    assert "Nested" not in labels()

    # Drive root likewise shows only its main folders.
    drive_root = item_named("Google Drive")
    places.dragMoveEvent(
        PositionedEvent(mime, QPointF(places.visualItemRect(drive_root).center()))
    )
    app.processEvents()
    assert labels() == [
        "Local sync",
        "Album",
        "Other",
        "Google Drive",
        "Archive",
        "Projects",
    ]
    projects = item_named("Projects")
    places.dragMoveEvent(
        PositionedEvent(mime, QPointF(places.visualItemRect(projects).center()))
    )
    app.processEvents()
    assert "Sub" not in labels()

    # Dropping on a main Drive folder emits that exact folder id.
    local_dropped: list[tuple[list[str], str]] = []
    places.localDropped.connect(
        lambda sources, destination: local_dropped.append(
            (list(sources), destination)
        )
    )
    drop = PositionedEvent(mime, QPointF(places.visualItemRect(projects).center()))
    places.dropEvent(drop)
    app.processEvents()
    assert drop.accepted
    assert local_dropped == [
        ([str(tmp_path / "photo.png")], "drive-folder:folder-1")
    ]
    assert labels() == ["Local sync", "Google Drive"]

    # Dropping on a main local folder emits its exact path.
    local_root = item_named("Local sync")
    places.dragEnterEvent(
        PositionedEvent(mime, QPointF(places.visualItemRect(local_root).center()))
    )
    app.processEvents()
    album_item = item_named("Album")
    local_dropped.clear()
    drop = PositionedEvent(mime, QPointF(places.visualItemRect(album_item).center()))
    places.dropEvent(drop)
    app.processEvents()
    assert local_dropped == [([str(tmp_path / "photo.png")], f"local-folder:{album}")]
    assert labels() == ["Local sync", "Google Drive"]

    # Drive items use the same destination keys in the opposite direction.
    drive_dropped: list[tuple[list[dict], str]] = []
    places.driveDropped.connect(
        lambda items, destination: drive_dropped.append((list(items), destination))
    )
    drive_mime = encode_drive_items_mime(
        [{"file_id": "file-1", "name": "remote.png", "is_folder": False}]
    )
    local_root = item_named("Local sync")
    places.dragEnterEvent(
        PositionedEvent(drive_mime, QPointF(places.visualItemRect(local_root).center()))
    )
    app.processEvents()
    album_item = item_named("Album")
    drop = PositionedEvent(
        drive_mime, QPointF(places.visualItemRect(album_item).center())
    )
    places.dropEvent(drop)
    app.processEvents()
    assert drive_dropped == [
        (
            [
                {
                    "file_id": "file-1",
                    "name": "remote.png",
                    "is_folder": False,
                    "mime_type": "",
                }
            ],
            f"local-folder:{album}",
        )
    ]
    places.close()

    assert format_place_destination("local", str(album)) == f"local-folder:{album}"
    assert format_place_destination("drive", "folder-1") == "drive-folder:folder-1"
    assert format_place_destination("local") == "local"
    assert format_place_destination("drive") == "drive"
    assert parse_place_destination("local") == ("local", None)
    assert parse_place_destination("drive") == ("drive", None)
    assert parse_place_destination(f"local-folder:{album}") == ("local", str(album))
    assert parse_place_destination("drive-folder:folder-1") == (
        "drive",
        "folder-1",
    )
    assert parse_place_destination(str(album)) == ("local", str(album))
