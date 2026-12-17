"""Player identity during Arena startup, rotation and concurrent log reads."""

import json
import threading

import pytest

from arenamcp import log_utils


def login(name):
    return json.dumps({"authenticateResponse": {"clientId": name}}) + "\n"


@pytest.fixture
def logs(monkeypatch, tmp_path):
    current = tmp_path / "Player.log"
    previous = tmp_path / "Player-prev.log"
    monkeypatch.delenv("MTGA_PLAYER_ID", raising=False)
    monkeypatch.setattr("arenamcp.settings.get_settings", lambda: {})
    monkeypatch.setattr(log_utils, "PLAYER_LOG_PATH", str(current))
    monkeypatch.setattr(log_utils, "_PLAYER_ID_CACHE", None)
    monkeypatch.setattr(log_utils, "_PREV_PLAYER_ID_CACHE", None)
    monkeypatch.setattr(log_utils, "_PLAYER_ID_CACHE_LOCK", threading.Lock())
    return current, previous


def test_repeated_startup_lookup_does_not_block_match_reader(logs):
    current, previous = logs
    current.write_text("starting\n")
    previous.write_text("closed before login\n")
    assert log_utils.get_local_player_id() is None
    results = []
    reader = threading.Thread(target=lambda: results.append(log_utils.get_local_player_id()), daemon=True)
    reader.start()
    reader.join(timeout=2)
    assert not reader.is_alive(), "cached miss deadlocked on the previous log"
    assert results == [None]
    previous.write_text(login("prior"))
    assert log_utils.get_local_player_id() == "prior"
    previous.write_text(login("different"))
    assert log_utils.get_local_player_id() == "different"
    previous.unlink()
    with current.open("a") as stream:
        stream.write("room created\n")
    assert log_utils.get_local_player_id() is None


@pytest.mark.parametrize("initial", ["missing", "cached_miss", "current_login", "previous_login"])
def test_delayed_reader_cannot_restore_old_account(logs, monkeypatch, initial):
    current, previous = logs
    if initial != "missing":
        current.write_text(login("old") if initial == "current_login" else "starting\n")
    if initial == "cached_miss":
        assert log_utils.get_local_player_id() is None
    previous.write_text(login("old"))

    scanned = threading.Event()
    resume = threading.Event()
    scan = log_utils._scan_player_id_range

    def slow_scan(*args):
        result = scan(*args)
        if threading.current_thread() is reader and result[0] == "old":
            scanned.set()
            assert resume.wait(5)
        return result

    monkeypatch.setattr(log_utils, "_scan_player_id_range", slow_scan)
    results = []
    reader = threading.Thread(target=lambda: results.append(log_utils.get_local_player_id()), daemon=True)
    reader.start()
    try:
        assert scanned.wait(2)
        target = previous if initial == "previous_login" else current
        with target.open("a") as stream:
            stream.write(login("new"))
        assert log_utils.get_local_player_id() == "new"
    finally:
        resume.set()
        reader.join(timeout=2)
    assert results == ["new"]
    assert log_utils.get_local_player_id() == "new"


def test_rewrite_during_scan_cannot_publish_a_stale_append_checkpoint(logs, monkeypatch):
    current, _ = logs
    current.write_text(login("old") + "x" * 12000)
    scan = log_utils._scan_player_id_range

    def rewrite(*args):
        result = scan(*args)
        if result[0] == "old":
            current.write_text(login("new") + "y" * 15000)
        return result

    monkeypatch.setattr(log_utils, "_scan_player_id_range", rewrite)
    assert log_utils.get_local_player_id() == "new"
    assert log_utils.get_local_player_id() == "new"


def test_busy_rotation_drops_uncertain_checkpoint_across_calls(logs, monkeypatch):
    current, _ = logs
    current.write_text(login("old") + "x" * 14000)
    assert log_utils.get_local_player_id() == "old"
    with current.open("a") as stream:
        stream.write("starting\n")
    scan = log_utils._scan_player_id_range
    reads = []

    def busy_scan(*args):
        result = scan(*args)
        reads.append(args)
        if len(reads) == 1:
            current.write_text(login("new") + "y" * 18000)
        else:
            with current.open("a") as stream:
                stream.write("event\n")
        return result

    monkeypatch.setattr(log_utils, "_scan_player_id_range", busy_scan)
    assert log_utils.get_local_player_id() is None
    assert len(reads) == 3
    monkeypatch.setattr(log_utils, "_scan_player_id_range", scan)
    assert log_utils.get_local_player_id() == "new"
