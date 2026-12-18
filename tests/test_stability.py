from pathlib import Path

from wallpapers_drive.stability import wait_until_stable


def test_returns_true_for_stable_non_empty_file(tmp_path: Path):
    path = tmp_path / "photo.png"
    path.write_bytes(b"content")
    assert wait_until_stable(path, checks=2, interval=0.001, timeout=1.0) is True


def test_returns_false_when_file_is_missing(tmp_path: Path):
    path = tmp_path / "missing.png"
    assert wait_until_stable(path, checks=2, interval=0.001, timeout=0.1) is False


def test_returns_false_for_empty_file_until_timeout(tmp_path: Path):
    path = tmp_path / "empty.png"
    path.touch()
    assert wait_until_stable(path, checks=2, interval=0.001, timeout=0.01) is False


def test_uses_injected_clock_and_sleep(tmp_path: Path):
    path = tmp_path / "photo.png"
    path.write_bytes(b"data")

    now = [0.0]
    slept: list[float] = []

    def fake_clock() -> float:
        return now[0]

    def fake_sleep(seconds: float) -> None:
        slept.append(seconds)
        now[0] += seconds

    assert (
        wait_until_stable(
            path,
            checks=2,
            interval=0.5,
            timeout=5.0,
            sleep=fake_sleep,
            clock=fake_clock,
        )
        is True
    )
    assert slept == [0.5, 0.5]
