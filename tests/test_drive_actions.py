from pathlib import Path

import pytest

from wallpapers_drive.config import load_config
from wallpapers_drive.drive import FOLDER_MIME_TYPE
from wallpapers_drive.drive_actions import DriveRemoteService, validate_item_name


class FakeRemoteClient:
    def __init__(self) -> None:
        self.created_folders: list[tuple[str, str]] = []
        self.created_files: list[tuple[str, str, str]] = []
        self.moves: list[dict] = []
        self.copies: list[tuple[str, str, str]] = []
        self.trashed: list[str] = []
        self.parents = {"file-1": ["folder-a"]}
        self.uploads: list[tuple[str, Path, str, str]] = []
        self.updated_content: list[tuple[str, Path, str]] = []
        self.remote_children: dict[str, list[dict]] = {}
        self.downloads: list[tuple[str, Path, str | None]] = []
        self.download_payloads: dict[str, bytes] = {}
        self._folder_count = 0
        self._upload_count = 0
        self._copy_count = 0

    def create_folder(self, name: str, parent_id: str | None = None) -> str:
        self.created_folders.append((name, parent_id or ""))
        self._folder_count += 1
        if self._folder_count == 1:
            return "new-folder"
        return f"new-folder-{self._folder_count}"

    def create_file(self, parent_id: str, name: str, mime_type: str) -> dict:
        self.created_files.append((parent_id, name, mime_type))
        return {"id": "new-file", "name": name, "mimeType": mime_type}

    def upload_file(
        self, folder_id: str, path: Path, remote_name: str, mime_type: str
    ) -> dict:
        self.uploads.append((folder_id, path, remote_name, mime_type))
        self._upload_count += 1
        uploaded_id = "uploaded-id" if self._upload_count == 1 else f"uploaded-id-{self._upload_count}"
        return {"id": uploaded_id, "name": remote_name}

    def list_folder_items(self, folder_id: str) -> list[dict]:
        return list(self.remote_children.get(folder_id, []))

    def download_file(
        self,
        file_id: str,
        destination: Path,
        *,
        export_mime_type: str | None = None,
    ) -> None:
        self.downloads.append((file_id, destination, export_mime_type))
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(self.download_payloads.get(file_id, b"data"))

    def update_file_content(self, file_id: str, path: Path, mime_type: str) -> dict:
        self.updated_content.append((file_id, path, mime_type))
        return {"id": file_id, "name": path.name}

    def get_file_parents(self, file_id: str) -> list[str]:
        return list(self.parents.get(file_id, []))

    def move_file(
        self,
        file_id: str,
        *,
        new_name: str | None = None,
        add_parent_id: str | None = None,
        remove_parent_id: str | None = None,
    ) -> dict:
        self.moves.append(
            {
                "file_id": file_id,
                "new_name": new_name,
                "add_parent_id": add_parent_id,
                "remove_parent_id": remove_parent_id,
            }
        )
        return {"id": file_id, "name": new_name or "item"}

    def copy_file(
        self, file_id: str, name: str | None = None, parent_id: str | None = None
    ) -> dict:
        self.copies.append((file_id, name or "", parent_id or ""))
        self._copy_count += 1
        copied_id = f"copied-{self._copy_count}"
        if parent_id and name:
            self.remote_children.setdefault(parent_id, []).append(
                {"id": copied_id, "name": name, "mimeType": "application/octet-stream"}
            )
        return {"id": copied_id, "name": name or ""}

    def trash_file(self, file_id: str) -> None:
        self.trashed.append(file_id)


def _make_service(tmp_path: Path):
    config = load_config(
        env={},
        overrides={
            "local_dir": tmp_path / "local",
            "credentials_file": tmp_path / "credentials.json",
            "token_file": tmp_path / "token.json",
            "state_file": tmp_path / "state.json",
            "database_file": tmp_path / "sync.db",
        },
    )
    fake = FakeRemoteClient()
    service = DriveRemoteService(
        config,
        credentials_loader=lambda _cfg: object(),
        client_factory=lambda _creds: fake,
    )
    return service, fake


def test_validate_item_name_rejects_invalid_names():
    assert validate_item_name("  docs  ") == "docs"
    for invalid in ("", "   ", ".", "..", "a/b", "a\\b"):
        with pytest.raises(ValueError):
            validate_item_name(invalid)


def test_drive_remote_service_crud_operations(tmp_path: Path):
    service, fake = _make_service(tmp_path)

    assert service.create_folder("Projects", "root-id") == "new-folder"
    assert fake.created_folders == [("Projects", "root-id")]

    assert service.create_file("notes.txt", "new-folder") == "new-file"
    assert fake.created_files == [("new-folder", "notes.txt", "text/plain")]

    service.rename("file-1", "renamed.png")
    assert fake.moves[-1] == {
        "file_id": "file-1",
        "new_name": "renamed.png",
        "add_parent_id": None,
        "remove_parent_id": None,
    }

    service.move("file-1", "folder-b")
    assert fake.moves[-1] == {
        "file_id": "file-1",
        "new_name": None,
        "add_parent_id": "folder-b",
        "remove_parent_id": "folder-a",
    }

    # Already inside the destination: no API call is needed.
    calls = len(fake.moves)
    service.move("file-1", "folder-a")
    assert len(fake.moves) == calls

    service.delete("file-1")
    assert fake.trashed == ["file-1"]


def test_send_local_file_to_drive_uploads_new_file(tmp_path: Path):
    service, fake = _make_service(tmp_path)
    local_file = tmp_path / "photo.png"
    local_file.write_bytes(b"png-data")

    file_id = service.send_local_file_to_drive(local_file, "folder-target")

    assert file_id == "uploaded-id"
    assert len(fake.uploads) == 1
    folder_id, path, remote_name, mime_type = fake.uploads[0]
    assert folder_id == "folder-target"
    assert path == local_file
    assert remote_name == "photo.png"
    assert mime_type == "image/png"
    assert fake.updated_content == []


def test_send_local_file_to_drive_moves_mapped_file_and_updates_content(tmp_path: Path):
    from wallpapers_drive.files import compute_md5

    service, fake = _make_service(tmp_path)
    local_file = tmp_path / "photo.png"
    local_file.write_bytes(b"new-content")
    fake.parents["mapped-id"] = ["wallpapers-folder"]

    # Content changed since the last sync: update the existing Drive item first.
    file_id = service.send_local_file_to_drive(
        local_file,
        "folder-target",
        existing_file_id="mapped-id",
        existing_md5="old-md5",
    )
    assert file_id == "mapped-id"
    assert fake.updated_content == [("mapped-id", local_file, "image/png")]
    assert fake.moves[-1] == {
        "file_id": "mapped-id",
        "new_name": "photo.png",
        "add_parent_id": "folder-target",
        "remove_parent_id": "wallpapers-folder",
    }
    assert fake.uploads == []

    # Content already matches: only move/rename, no re-upload.
    fake.updated_content.clear()
    digest = compute_md5(local_file)
    file_id = service.send_local_file_to_drive(
        local_file,
        "folder-target",
        existing_file_id="mapped-id",
        existing_md5=digest,
    )
    assert file_id == "mapped-id"
    assert fake.updated_content == []


def test_send_local_folder_to_drive_recursively_reuses_mapped_items(tmp_path: Path):
    service, fake = _make_service(tmp_path)
    folder = tmp_path / "Album"
    (folder / "Sub").mkdir(parents=True)
    (folder / "photo.png").write_bytes(b"new-photo")
    (folder / "Sub" / "notes.txt").write_text("hello")
    (folder / ".hidden").write_text("skip me")
    fake.parents["existing-folder"] = ["old-parent"]
    fake.parents["existing-photo"] = ["old-parent"]

    results = service.send_local_path_to_drive(
        folder,
        "target-root",
        existing_items={
            "": ("existing-folder", None, True),
            "photo.png": ("existing-photo", "old-md5", False),
        },
    )

    by_path = {item.relative_path: item for item in results}
    assert set(by_path) == {"", "photo.png", "Sub", "Sub/notes.txt"}
    assert by_path[""].file_id == "existing-folder"
    assert by_path[""].is_folder is True
    assert by_path["photo.png"].file_id == "existing-photo"
    assert by_path["Sub"].is_folder is True
    assert by_path["Sub/notes.txt"].file_id == "uploaded-id"

    # Existing folder was moved rather than recreated.
    assert fake.created_folders == [("Sub", "existing-folder")]
    # Existing file content updated and moved into the reused parent folder.
    assert fake.updated_content == [
        ("existing-photo", folder / "photo.png", "image/png")
    ]
    assert fake.uploads == [
        (
            "new-folder",
            folder / "Sub" / "notes.txt",
            "notes.txt",
            "text/plain",
        )
    ]
    moved = {call["file_id"]: call for call in fake.moves}
    assert moved["existing-folder"]["add_parent_id"] == "target-root"
    assert moved["existing-folder"]["remove_parent_id"] == "old-parent"
    assert moved["existing-photo"]["add_parent_id"] == "existing-folder"
    assert moved["existing-photo"]["remove_parent_id"] == "old-parent"
    # Local files/folders are kept in place.
    assert (folder / "photo.png").is_file()


def test_receive_drive_folder_downloads_files_and_exports_google_docs(tmp_path: Path):
    service, fake = _make_service(tmp_path)
    destination = tmp_path / "local"
    destination.mkdir()
    fake.remote_children["folder-1"] = [
        {"id": "file-1", "name": "photo.png", "mimeType": "image/png"},
        {"id": "doc-1", "name": "Roadmap", "mimeType": "application/vnd.google-apps.document"},
        {"id": "sub-1", "name": "Sub", "mimeType": FOLDER_MIME_TYPE},
    ]
    fake.remote_children["sub-1"] = [
        {"id": "note-1", "name": "notes.txt", "mimeType": "text/plain"}
    ]
    fake.download_payloads["doc-1"] = b"docx-bytes"

    received = service.receive_from_drive(
        "folder-1", "Album", FOLDER_MIME_TYPE, destination
    )

    by_name = {entry.local_path.name: entry for entry in received}
    assert set(by_name) == {"Album", "Sub", "photo.png", "Roadmap.docx", "notes.txt"}
    assert (destination / "Album").is_dir()
    assert (destination / "Album" / "Sub").is_dir()
    assert (destination / "Album" / "Sub" / "notes.txt").read_bytes() == b"data"
    assert (destination / "Album" / "Roadmap.docx").read_bytes() == b"docx-bytes"

    downloads = {file_id: (path.name, export) for file_id, path, export in fake.downloads}
    assert downloads["file-1"] == ("photo.png", None)
    assert downloads["doc-1"][0] == "Roadmap.docx"
    assert downloads["doc-1"][1] == (
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    )
    assert downloads["note-1"] == ("notes.txt", None)


def test_receive_existing_drive_file_uses_unique_local_name(tmp_path: Path):
    service, fake = _make_service(tmp_path)
    destination = tmp_path / "local"
    destination.mkdir()
    (destination / "photo.png").write_bytes(b"keep")
    fake.download_payloads["file-1"] = b"new"

    received = service.receive_from_drive(
        "file-1", "photo.png", "image/png", destination
    )

    assert received[0].local_path.name == "photo (2).png"
    assert (destination / "photo.png").read_bytes() == b"keep"
    assert (destination / "photo (2).png").read_bytes() == b"new"


def test_copy_drive_item_copies_files_and_folders_recursively(tmp_path: Path):
    service, fake = _make_service(tmp_path)
    fake.remote_children["folder-1"] = [
        {"id": "file-1", "name": "photo.png", "mimeType": "image/png"},
        {"id": "sub-1", "name": "Sub", "mimeType": FOLDER_MIME_TYPE},
    ]
    fake.remote_children["sub-1"] = [
        {"id": "note-1", "name": "notes.txt", "mimeType": "text/plain"}
    ]

    new_folder_id = service.copy_item(
        "folder-1", "Album", True, "target-root"
    )

    assert new_folder_id == "new-folder"
    assert fake.created_folders == [
        ("Album", "target-root"),
        ("Sub", "new-folder"),
    ]
    assert set(fake.copies) == {
        ("file-1", "photo.png", "new-folder"),
        ("note-1", "notes.txt", "new-folder-2"),
    }

    fake.copies.clear()
    copied_file_id = service.copy_item(
        "file-1", "photo.png", False, "folder-a"
    )
    assert copied_file_id.startswith("copied-")
    assert fake.copies == [("file-1", "photo.png", "folder-a")]
