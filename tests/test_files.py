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


def test_unique_path_and_copy_local_entry(tmp_path: Path):
    from wallpapers_drive.files import copy_local_entry, unique_path

    source = tmp_path / "photo.png"
    source.write_bytes(b"one")
    destination = tmp_path / "Album"
    destination.mkdir()

    first = copy_local_entry(source, destination)
    assert first == destination / "photo.png"
    assert first.read_bytes() == b"one"
    assert source.read_bytes() == b"one"

    second = copy_local_entry(source, destination)
    assert second == destination / "photo (2).png"
    assert second.read_bytes() == b"one"
    assert unique_path(destination / "photo.png") == destination / "photo (3).png"

    folder = tmp_path / "Folder"
    folder.mkdir()
    (folder / "child.txt").write_text("child")
    copied_folder = copy_local_entry(folder, destination)
    assert copied_folder == destination / "Folder"
    assert (copied_folder / "child.txt").read_text() == "child"
    assert (folder / "child.txt").read_text() == "child"

    copied_again = copy_local_entry(folder, destination)
    assert copied_again == destination / "Folder (2)"
    assert (copied_again / "child.txt").read_text() == "child"
