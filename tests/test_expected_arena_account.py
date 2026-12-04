"""Tests for MTGACOACH_EXPECTED_ARENA_ACCOUNT / expected_arena_account enforcement."""

from __future__ import annotations

import threading
from unittest.mock import MagicMock

import pytest

from arenamcp import auto_queue, cloud_sync, log_utils, match_bundle
from arenamcp.autopilot import AutopilotEngine


@pytest.fixture(autouse=True)
def _reset_account_cache(monkeypatch):
    monkeypatch.setattr(log_utils, "_ACCOUNT_NAME_CACHE", None)
    monkeypatch.setattr(log_utils, "_SERVER_EXPECTED_ARENA_ACCOUNT", None)
    monkeypatch.setattr(log_utils, "_SUB_CACHE_EXPECTED", None)
    monkeypatch.delenv("MTGACOACH_EXPECTED_ARENA_ACCOUNT", raising=False)
    yield
    monkeypatch.setattr(log_utils, "_ACCOUNT_NAME_CACHE", None)
    monkeypatch.setattr(log_utils, "_SERVER_EXPECTED_ARENA_ACCOUNT", None)
    monkeypatch.setattr(log_utils, "_SUB_CACHE_EXPECTED", None)


def test_arena_account_matches_expected_positive_and_negative_controls():
    assert log_utils.arena_account_matches_expected("armour.tv", "armour.tv") is True
    assert log_utils.arena_account_matches_expected("ARMOUR.TV", "armour.tv") is True
    assert log_utils.arena_account_matches_expected("armour#12345", "armour") is True
    assert log_utils.arena_account_matches_expected("armour.tv#99999", "armour.tv") is True
    assert log_utils.arena_account_matches_expected("", "armour.tv") is True
    assert log_utils.arena_account_matches_expected("anything", "") is True

    # Strictly distinguish similar names like armour vs armour.tv
    assert log_utils.arena_account_matches_expected("armour", "armour.tv") is False
    assert log_utils.arena_account_matches_expected("armour.tv", "armour") is False
    assert log_utils.arena_account_matches_expected("armour.tv#12345", "armour") is False
    assert log_utils.arena_account_matches_expected("armour#99999", "armour#12345") is False


def test_get_local_account_name_tracks_login_switch_and_logout(tmp_path):
    log_file = tmp_path / "Player.log"
    log_file.write_text(
        "[Accounts - Login] Logged in successfully. Display Name: armour.tv\n",
        encoding="utf-8",
    )
    assert log_utils.get_local_account_name(str(log_file)) == "armour.tv"

    # Incremental append: switch account via authenticateResponse
    with open(log_file, "a", encoding="utf-8") as f:
        f.write('==> {"authenticateResponse": {"clientId": "CID2", "screenName": "armour#54321"}}\n')
    assert log_utils.get_local_account_name(str(log_file)) == "armour#54321"

    # Incremental append: logout clears cached account
    with open(log_file, "a", encoding="utf-8") as f:
        f.write("[Accounts - Logout] Signed out.\n")
    assert log_utils.get_local_account_name(str(log_file)) is None


def test_cloud_sync_blocks_writes_on_account_mismatch_and_allows_match(tmp_path, monkeypatch):
    log_file = tmp_path / "Player.log"
    log_file.write_text(
        "[Accounts - Login] Logged in successfully. Display Name: armour\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(log_utils, "PLAYER_LOG_PATH", str(log_file))
    monkeypatch.setenv("MTGACOACH_EXPECTED_ARENA_ACCOUNT", "armour.tv")

    called = []

    def fake_opener(method, url, body, headers):
        called.append((method, url))
        return 200, '{"ok": true}'

    status, data = cloud_sync._api_call(
        "POST",
        "/v1/sync/push",
        payload={"matches": []},
        license_key="sk-test-key",
        opener=fake_opener,
    )
    assert status == 403
    assert data["account_mismatch"] is True
    assert "armour.tv" in data["error"]
    assert called == []

    # Control: non-sync profile routes like Open Web Profile (login-token) still work on mismatch
    status_login, data_login = cloud_sync._api_call(
        "POST",
        "/v1/profile/login-token",
        payload={},
        license_key="sk-test-key",
        opener=fake_opener,
    )
    assert status_login == 200
    assert data_login["ok"] is True
    assert len(called) == 1

    # Control: when expected account matches, sync write goes through normally
    monkeypatch.setenv("MTGACOACH_EXPECTED_ARENA_ACCOUNT", "armour")
    status, data = cloud_sync._api_call(
        "POST",
        "/v1/sync/push",
        payload={"matches": []},
        license_key="sk-test-key",
        opener=fake_opener,
    )
    assert status == 200
    assert data["ok"] is True
    assert len(called) == 2


def test_match_bundle_upload_blocks_on_mismatch_and_allows_match(tmp_path, monkeypatch):
    log_file = tmp_path / "Player.log"
    log_file.write_text(
        "[Accounts - Login] Logged in successfully. Display Name: armour\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(log_utils, "PLAYER_LOG_PATH", str(log_file))
    monkeypatch.setenv("MTGACOACH_EXPECTED_ARENA_ACCOUNT", "armour.tv")

    calls = []

    def fake_opener(url, data, headers, timeout):
        calls.append(url)
        return 200, '{"ok": true}'

    assert (
        match_bundle.upload_bundle(
            b"gz",
            match_id="m-1",
            license_key="sk-test",
            install_id="inst-1",
            opener=fake_opener,
            retry_delays=(),
        )
        is False
    )
    assert calls == []

    # Control: matching account uploads normally
    monkeypatch.setenv("MTGACOACH_EXPECTED_ARENA_ACCOUNT", "armour")
    assert (
        match_bundle.upload_bundle(
            b"gz",
            match_id="m-1",
            license_key="sk-test",
            install_id="inst-1",
            opener=fake_opener,
            retry_delays=(),
        )
        is True
    )
    assert len(calls) == 1


def test_autopilot_process_trigger_blocks_on_account_mismatch(tmp_path, monkeypatch):
    log_file = tmp_path / "Player.log"
    log_file.write_text(
        "[Accounts - Login] Logged in successfully. Display Name: armour\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(log_utils, "PLAYER_LOG_PATH", str(log_file))
    monkeypatch.setenv("MTGACOACH_EXPECTED_ARENA_ACCOUNT", "armour.tv")

    notified = []
    engine = AutopilotEngine.__new__(AutopilotEngine)
    engine._lock = threading.Lock()
    engine._lock_owner_thread_id = None
    engine._acquire_lock = lambda blocking=False: True
    engine._release_lock = MagicMock()
    engine._abort_event = threading.Event()
    engine._ui_advice_fn = lambda text, label: notified.append((label, text))

    handled = engine.process_trigger({"match_id": "m-1"}, "new_turn")
    assert handled is True
    engine._release_lock.assert_called_once()
    assert len(notified) == 1
    assert "armour.tv" in notified[0][1]
    assert "armour" in notified[0][1]


def test_auto_queue_pauses_on_account_mismatch(tmp_path, monkeypatch):
    log_file = tmp_path / "Player.log"
    log_file.write_text(
        "[Accounts - Login] Logged in successfully. Display Name: armour\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(log_utils, "PLAYER_LOG_PATH", str(log_file))
    monkeypatch.setenv("MTGACOACH_EXPECTED_ARENA_ACCOUNT", "armour.tv")

    ctrl = auto_queue.AutoQueueNavigator.__new__(auto_queue.AutoQueueNavigator)
    ctrl._lock = threading.RLock()
    ctrl.enabled = True
    ctrl.active = True
    ctrl.paused_reason = ""
    ctrl._stage = "running"
    ctrl._retry_at = 0.0
    ctrl._retry_count = 0
    ctrl._status_cb = None
    ctrl._pause = MagicMock(side_effect=lambda reason, retry=False: setattr(ctrl, "paused_reason", reason))

    assert ctrl.process_tick({"match_id": ""}) is True
    ctrl._pause.assert_called_once()
    assert "armour.tv" in ctrl.paused_reason

    # Control: when expected account matches, _pause is NOT called
    monkeypatch.setenv("MTGACOACH_EXPECTED_ARENA_ACCOUNT", "armour")
    ctrl.paused_reason = ""
    ctrl._pause.reset_mock()
    ctrl._new_match = lambda state: False
    ctrl._watchdog = lambda now: None
    ctrl._heartbeat = lambda now: None
    ctrl._next_poll = float("inf")
    assert ctrl.process_tick({"match_id": ""}) is True
    ctrl._pause.assert_not_called()


def test_subscription_check_pushes_expected_arena_account_and_heartbeat_handles_409(tmp_path, monkeypatch):
    import io
    import json
    import urllib.error

    from arenamcp import settings as settings_mod
    from arenamcp import subscription

    cache_file = tmp_path / "subscription_cache.json"
    monkeypatch.setattr(subscription, "_SETTINGS_DIR", tmp_path)
    monkeypatch.setattr(subscription, "_SUB_CACHE_FILE", cache_file)

    fake_cfg = {"license_key": "sk-seat2-test", "expected_arena_account": ""}

    class _FakeSettings:
        def get(self, k, default=""):
            return fake_cfg.get(k, default)

    monkeypatch.setattr(settings_mod, "get_settings", lambda: _FakeSettings())

    class _FakeResp:
        def __init__(self, body: dict):
            self._data = json.dumps(body).encode("utf-8")

        def read(self):
            return self._data

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(
        subscription.urllib.request,
        "urlopen",
        lambda req, timeout=10: _FakeResp(
            {
                "status": "active",
                "kind": "subscriber",
                "name": "Seat 2",
                "tier_slug": "multi_account",
                "max_seats": 3,
                "seat_number": 2,
                "expected_arena_account": "armour.tv",
            }
        ),
    )

    st = subscription.check_subscription("sk-seat2-test", force=True)
    assert st.status == subscription.SubscriptionStatus.ACTIVE
    assert st.expected_arena_account == "armour.tv"
    assert log_utils.get_expected_arena_account() == "armour.tv"

    # Key-switch isolation: switching to an unlocked Seat 1 key must NOT inherit Seat 2's cached lock!
    fake_cfg["license_key"] = "sk-seat1-unlocked"
    assert log_utils.get_expected_arena_account() == ""

    # Switching back to Seat 2 restores the lock from disk cache even if in-memory cache is cleared
    fake_cfg["license_key"] = "sk-seat2-test"
    monkeypatch.setattr(log_utils, "_SERVER_EXPECTED_ARENA_ACCOUNT", None)
    assert log_utils.get_expected_arena_account() == "armour.tv"

    # Simulate 409 concurrent_use_blocked on session heartbeat
    def _raise_409(req, timeout=8):
        raise urllib.error.HTTPError(
            req.full_url,
            409,
            "Conflict",
            hdrs={},
            fp=io.BytesIO(b'{"message": "Active from another location."}'),
        )

    monkeypatch.setattr(subscription.urllib.request, "urlopen", _raise_409)
    hb = subscription.send_session_heartbeat("sk-seat2-test")
    assert hb["ok"] is False
    assert hb["status"] == subscription.SubscriptionStatus.CONCURRENT_USE
    assert "another location" in hb["message"]


def test_expected_account_mismatch_no_false_positive_before_login_or_after_logout(tmp_path, monkeypatch):
    log_file = tmp_path / "Player.log"
    log_file.write_text("Unity startup line without any login\n", encoding="utf-8")
    monkeypatch.setattr(log_utils, "PLAYER_LOG_PATH", str(log_file))
    monkeypatch.setenv("MTGACOACH_EXPECTED_ARENA_ACCOUNT", "armour.tv")

    # Pre-login: no false positive
    assert log_utils.expected_arena_account_mismatch() is None

    # Wrong account logs in -> mismatch detected
    with open(log_file, "a", encoding="utf-8") as f:
        f.write("[Accounts - Login] Logged in successfully. Display Name: armour\n")
    assert log_utils.expected_arena_account_mismatch() is not None

    # Logout clears active account -> no false positive
    with open(log_file, "a", encoding="utf-8") as f:
        f.write("[Accounts - Logout] Signed out.\n")
    assert log_utils.expected_arena_account_mismatch() is None


def test_describe_access_concurrent_use_beats_past_trial_expiry():
    from arenamcp import subscription

    status = subscription.SubscriptionStatus(
        status=subscription.SubscriptionStatus.CONCURRENT_USE,
        message="Active on another device.",
        kind="",  # even with empty kind from older server / heartbeat
    )
    text, tone, tip, needs = subscription.describe_access(
        "sk-converted-patron",
        status,
        trial_expires_at="2020-01-01T00:00:00Z",
        now=1_800_000_000.0,
    )
    assert text == "Active elsewhere"
    assert tone == "bad"
    assert "another device" in tip
    assert needs is False
