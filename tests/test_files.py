from pathlib import Path

from wallpapers_drive.files import compute_md5, is_ignored, iter_local_files


def test_compute_md5_matches_known_value(tmp_path: Path):
    path = tmp_path / "sample.bin"
    path.write_bytes(b"hello world")
    assert compute_md5(path) == "5eb63bbbe01eeed093cb22bb8f5acdc3"


def test_is_ignored_checks_hidden_files_and_suffixes():
    suffixes = [".part", ".TMP"]
    assert is_ignored(Path(".hidden.png"), suffixes) is True
    assert is_ignored(Path("photo.part"), suffixes) is True
    assert is_ignored(Path("photo.tmp"), suffixes) is True
    assert is_ignored(Path("photo.png"), suffixes) is False


def test_iter_local_files_sorts_and_filters(tmp_path: Path):
    (tmp_path / "b.png").write_bytes(b"b")
    (tmp_path / "a.jpg").write_bytes(b"a")
    (tmp_path / ".hidden.jpg").write_bytes(b"h")
    (tmp_path / "download.part").write_bytes(b"p")
    (tmp_path / "subdir").mkdir()

    result = iter_local_files(tmp_path, [".part"])

    assert [path.name for path in result] == ["a.jpg", "b.png"]
