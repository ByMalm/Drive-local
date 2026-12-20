import time

from wallpapers_drive.connectivity import ConnectivityMonitor


def _wait_for(predicate, timeout=2.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.005)
    raise AssertionError("condition not met before timeout")


def test_monitor_notifies_listeners_only_on_state_changes():
    state = {"online": False}
    events: list[bool] = []
    monitor = ConnectivityMonitor(checker=lambda: state["online"], interval=0.01)
    monitor.add_listener(events.append)

    monitor.start()
    try:
        _wait_for(lambda: events == [False])
        monitor.check_now()  # No change -> no extra notification.
        assert events == [False]

        state["online"] = True
        _wait_for(lambda: True in events)

        state["online"] = False
        _wait_for(lambda: events.count(False) >= 2)
        assert monitor.online is False
    finally:
        monitor.stop()


def test_listener_exception_does_not_break_monitor():
    state = {"online": False}
    calls: list[bool] = []

    def broken(_online: bool) -> None:
        calls.append(True)
        raise RuntimeError("listener failure")

    monitor = ConnectivityMonitor(checker=lambda: state["online"], interval=0.01)
    monitor.add_listener(broken)
    monitor.start()
    try:
        _wait_for(lambda: bool(calls))
        state["online"] = True
        _wait_for(lambda: len(calls) >= 2)
    finally:
        monitor.stop()


def test_monitor_set_enabled_pauses_polling_and_reports_offline():
    calls = {"count": 0}

    def checker() -> bool:
        calls["count"] += 1
        return True

    events: list[bool] = []
    monitor = ConnectivityMonitor(checker=checker, interval=0.01)
    monitor.add_listener(events.append)
    monitor.start()
    try:
        _wait_for(lambda: events == [True])
        monitor.set_enabled(False)
        assert monitor.online is False
        assert events[-1] is False
        count = calls["count"]
        time.sleep(0.05)
        assert calls["count"] == count
        assert monitor.check_now() is False
        assert calls["count"] == count

        monitor.set_enabled(True)
        _wait_for(lambda: monitor.online is True)
        assert calls["count"] > count
    finally:
        monitor.stop()
