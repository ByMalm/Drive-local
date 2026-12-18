from pathlib import Path

from wallpapers_drive.files import compute_md5
from wallpapers_drive.naming import NamingScheme
from wallpapers_drive.uploader import (
    DriveUploader,
    RemoteIndex,
    UploadStatus,
)


class FakeDriveClient:
    def __init__(self, files=None, failures=0):
        self.files = list(files or [])
        self.failures = failures
        self.uploaded: list[dict] = []
        self.attempts = 0

    def list_folder_files(self, folder_id: str):
        return list(self.files)

    def upload_file(self, folder_id: str, path: Path, remote_name: str, mime_type: str):
        self.attempts += 1
        if self.failures > 0:
            self.failures -= 1
            raise OSError("temporary failure")
        record = {
            "id": f"id-{len(self.uploaded) + 1}",
            "name": remote_name,
            "path": path,
            "mime_type": mime_type,
            "folder_id": folder_id,
        }
        self.uploaded.append(record)
        self.files.append({"name": remote_name, "id": record["id"]})
        return {"id": record["id"], "name": remote_name}


def make_uploader(files=None, *, client=None, failures=0, max_retries=3, retry_backoff=2.0, slept=None):
    client = client or FakeDriveClient(files=files, failures=failures)
    naming = NamingScheme()
    index = RemoteIndex.load(client, "folder-id", naming)
    calls = slept if slept is not None else []

    def fake_sleep(seconds: float) -> None:
        calls.append(seconds)

    uploader = DriveUploader(
        client,
        "folder-id",
        index,
        max_retries=max_retries,
        retry_backoff=retry_backoff,
        sleep=fake_sleep,
    )
    return uploader, client, index, calls


def test_remote_index_continues_numbering_and_skips_used_names():
    naming = NamingScheme()
    index = RemoteIndex.load(
        FakeDriveClient(files=[{"name": "01-Wallpaper.png", "md5Checksum": "aaa"}]),
        "folder-id",
        naming,
    )
    assert index.allocate_name(".jpg") == "02-Wallpaper.jpg"
    assert index.duplicate_of("aaa") == "01-Wallpaper.png"

    fresh = RemoteIndex(naming)
    fresh.register("01-Wallpaper.png", None)
    assert fresh.allocate_name(".png") == "02-Wallpaper.png"
    assert fresh.allocate_name(".png") == "03-Wallpaper.png"


def test_upload_uses_next_number_and_guesses_mime_type(tmp_path: Path):
    uploader, client, _, _ = make_uploader(files=[{"name": "01-Wallpaper.png", "md5Checksum": "other"}])
    path = tmp_path / "sunset.jpg"
    path.write_bytes(b"jpg-bytes")

    result = uploader.upload(path)

    assert result.status is UploadStatus.UPLOADED
    assert result.remote_name == "02-Wallpaper.jpg"
    assert result.file_id == "id-1"
    assert client.uploaded[0]["mime_type"] == "image/jpeg"
    assert client.uploaded[0]["folder_id"] == "folder-id"


def test_duplicate_content_is_skipped(tmp_path: Path):
    path = tmp_path / "photo.png"
    path.write_bytes(b"same-content")
    md5 = compute_md5(path)
    uploader, client, _, _ = make_uploader(
        files=[{"name": "07-Wallpaper.png", "md5Checksum": md5}]
    )

    result = uploader.upload(path)

    assert result.status is UploadStatus.DUPLICATE
    assert result.duplicate_of == "07-Wallpaper.png"
    assert client.uploaded == []


def test_second_identical_local_file_is_skipped_in_same_run(tmp_path: Path):
    uploader, client, _, _ = make_uploader()
    first = tmp_path / "first.jpg"
    second = tmp_path / "second.jpg"
    first.write_bytes(b"duplicated-bytes")
    second.write_bytes(b"duplicated-bytes")

    first_result = uploader.upload(first)
    second_result = uploader.upload(second)

    assert first_result.status is UploadStatus.UPLOADED
    assert second_result.status is UploadStatus.DUPLICATE
    assert second_result.duplicate_of == first_result.remote_name
    assert len(client.uploaded) == 1


def test_retry_then_success(tmp_path: Path):
    uploader, client, _, slept = make_uploader(failures=1, retry_backoff=2.0)
    path = tmp_path / "photo.png"
    path.write_bytes(b"data")

    result = uploader.upload(path)

    assert result.status is UploadStatus.UPLOADED
    assert client.attempts == 2
    assert slept == [2.0]


def test_failure_after_max_retries(tmp_path: Path):
    uploader, client, index, slept = make_uploader(failures=5, max_retries=2, retry_backoff=2.0)
    path = tmp_path / "photo.png"
    path.write_bytes(b"data")

    result = uploader.upload(path)

    assert result.status is UploadStatus.FAILED
    assert client.attempts == 2
    assert slept == [2.0]
    assert index.duplicate_of(compute_md5(path)) is None


def test_dry_run_does_not_upload(tmp_path: Path):
    uploader, client, _, _ = make_uploader()
    path = tmp_path / "photo.png"
    path.write_bytes(b"data")

    result = uploader.upload(path, dry_run=True)

    assert result.status is UploadStatus.DRY_RUN
    assert result.remote_name == "01-Wallpaper.png"
    assert client.uploaded == []
