import json

import pytest

from arenamcp.desktop.release_updates import pending_update
from arenamcp.standalone_auto_reload import auto_reload_default, compute_fingerprint


@pytest.mark.parametrize("automatic", [True, False])
def test_only_runtime_compatible_staged_updates_request_a_between_match_restart(
    monkeypatch, tmp_path, automatic
):
    marker = tmp_path / "pending.json"
    monkeypatch.setenv("MTGACOACH_VELOPACK_PENDING", str(marker))
    monkeypatch.delenv("ARENAMCP_AUTO_RELOAD", raising=False)
    assert auto_reload_default()[0]
    baseline = compute_fingerprint()
    marker.write_text(json.dumps({"version": "1.0.12", "automatic": automatic}))
    assert pending_update() == ("1.0.12", automatic)
    assert (compute_fingerprint(kind="release") != baseline) == automatic


@pytest.mark.parametrize("payload", ["", "[]", "{}", '{"version":"2","automatic":"false"}'])
def test_invalid_update_marker_cannot_request_a_restart(monkeypatch, tmp_path, payload):
    marker = tmp_path / "pending.json"
    marker.write_text(payload)
    monkeypatch.setenv("MTGACOACH_VELOPACK_PENDING", str(marker))
    assert pending_update() is None


def test_managed_unix_engine_uses_the_bundled_interpreter(monkeypatch, tmp_path):
    from arenamcp.desktop import runtime

    monkeypatch.setattr(runtime.sys, "platform", "linux")
    exe = tmp_path / "runtime/bin/python3"
    exe.parent.mkdir(parents=True)
    exe.touch()
    (tmp_path / "coach-release.json").write_text("{}")
    assert runtime._is_app_root(tmp_path)
    assert runtime.is_packaged_runtime(str(exe), tmp_path)
    assert not runtime.is_packaged_runtime("/usr/bin/python3", tmp_path)


def test_managed_bridge_leaves_a_running_arena_alone(monkeypatch):
    from arenamcp.desktop import runtime
    from arenamcp.repair_engine import RepairEngine

    monkeypatch.setattr(runtime, "is_mtga_running", lambda: True)
    repair = RepairEngine()
    monkeypatch.setattr(repair, "_check_mtga_install", lambda: pytest.fail("unexpected bridge deployment"))
    assert repair.managed_windows_bridge() == []


def test_update_reminder_policy_versions_snooze_and_controls():
    from arenamcp.desktop.release_updates import (
        SNOOZE_MATCHES,
        SNOOZE_SECONDS,
        build_update_reminder,
        format_reminder_copy,
        should_prompt_reminder,
    )

    # Reported case: 4.0.206 with staged manual bridge update 4.0.253 (47 builds behind).
    rem = build_update_reminder(
        "4.0.206",
        staged_update=("4.0.253", False),
        remote_version=None,
    )
    assert rem is not None
    assert rem.staged is True
    assert rem.behind == 47
    assert rem.urgent is True
    title, main, info = format_reminder_copy(rem, managed_host=True, paused_auto_queue=True)
    assert "4.0.253" in title
    assert "47 builds behind" in main
    assert "Auto-queue was paused" in info

    # Opposite control: never interrupt an active match.
    assert (
        should_prompt_reminder(
            rem,
            in_match=True,
            snoozed_version=None,
            snoozed_until=0.0,
            matches_since_snooze=0,
            now=1000.0,
        )
        is False
    )

    # Between matches: prompts immediately when unsnoozed, stays quiet while snoozed,
    # and re-prompts after 6h, 5 matches, or a newer version.
    assert should_prompt_reminder(
        rem,
        in_match=False,
        snoozed_version=None,
        snoozed_until=0.0,
        matches_since_snooze=0,
        now=1000.0,
    )
    assert not should_prompt_reminder(
        rem,
        in_match=False,
        snoozed_version="4.0.253",
        snoozed_until=1000.0 + SNOOZE_SECONDS,
        matches_since_snooze=2,
        now=1005.0,
    )
    assert should_prompt_reminder(
        rem,
        in_match=False,
        snoozed_version="4.0.253",
        snoozed_until=1000.0 + SNOOZE_SECONDS,
        matches_since_snooze=SNOOZE_MATCHES,
        now=1005.0,
    )
    assert should_prompt_reminder(
        rem,
        in_match=False,
        snoozed_version="4.0.253",
        snoozed_until=1000.0 + SNOOZE_SECONDS,
        matches_since_snooze=0,
        now=1000.0 + SNOOZE_SECONDS + 1.0,
    )

    # Opposite control: already up-to-date remote check produces no reminder.
    assert build_update_reminder("4.0.253", staged_update=None, remote_version="4.0.253") is None
    remote_rem = build_update_reminder("4.0.206", staged_update=None, remote_version="4.0.253")
    assert remote_rem is not None and remote_rem.staged is False and remote_rem.behind == 47

    # Compatible automatic staged updates do not compete with _safe_engine_reload.
    auto_rem = build_update_reminder("4.0.206", staged_update=("4.0.253", True), remote_version=None)
    assert auto_rem is not None and auto_rem.automatic is True
    assert not should_prompt_reminder(
        auto_rem,
        in_match=False,
        snoozed_version=None,
        snoozed_until=0.0,
        matches_since_snooze=0,
        now=1000.0,
    )

    # Downloading suppresses reminder creation; stale non-newer staged marker is ignored.
    assert (
        build_update_reminder("4.0.206", staged_update=None, remote_version="4.0.253", downloading=True)
        is None
    )
    assert build_update_reminder("4.0.253", staged_update=("4.0.253", False), remote_version=None) is None


def test_release_update_helpers_versions_match_state_and_manifest(monkeypatch, tmp_path):
    import io
    import json

    from arenamcp.desktop import release_updates as ru

    # Version tuple padding and edge cases
    assert ru.version_tuple("4.0") == (4, 0, 0)
    assert ru.version_tuple("v4.0.253") == (4, 0, 253)
    assert not ru.is_outdated("4.0", "4.0.0")
    assert not ru.is_outdated("0.0.0", "4.0.253")
    assert ru.is_outdated("4.0.253", "4.1.0")
    assert ru.builds_behind("4.0.253", "4.1.0") is None
    major_rem = ru.build_update_reminder("4.0.253", staged_update=("4.1.0", False), remote_version=None)
    assert major_rem is not None and major_rem.urgent is True

    # Realistic server.get_game_state() snapshots:
    # Home screen / post-match reset ALWAYS includes a non-empty "turn" dict with turn_number=0.
    idle_snapshot = {
        "turn": {
            "turn_number": 0,
            "active_player": 0,
            "priority_player": 0,
            "phase": "",
            "step": "",
            "decision_player": 0,
            "pending_combat_steps": [],
        },
        "pending_decision": "",
    }
    assert ru.state_is_in_match(idle_snapshot) is False
    assert ru.state_is_in_match({**idle_snapshot, "pending_decision": "Mulligan"}) is True
    assert ru.state_is_in_match({"turn": {**idle_snapshot["turn"], "turn_number": 2}}) is True
    assert (
        ru.state_is_in_match({"turn": {**idle_snapshot["turn"], "turn_number": 4}, "game_over": True})
        is False
    )

    # Channel detection including coach-release.json fallback and feed URLs
    monkeypatch.delenv("MTGACOACH_BUILD_LABEL", raising=False)
    (tmp_path / "coach-release.json").write_text(json.dumps({"channel": "stable-win-x64"}), encoding="utf-8")
    monkeypatch.setenv("MTGACOACH_APP_ROOT", str(tmp_path))
    assert ru.current_channel() == "stable"
    assert ru.feed_manifest_url(platform="win32").endswith("/coach-stable-feed/published.stable-win-x64.json")
    assert ru.feed_manifest_url(channel="master", platform="darwin").endswith(
        "/coach-master-feed/published.master-osx-arm64.json"
    )
    assert ru.feed_manifest_url(channel="master", platform="linux").endswith(
        "/coach-master-feed/published.master-linux-x64.json"
    )
    assert ru.download_url("stable") == ru.STABLE_DOWNLOAD_URL
    assert ru.download_url("master") == ru.DOWNLOAD_URL

    # Snapshot / source checkout suppression
    monkeypatch.setenv("MTGACOACH_SNAPSHOT_SHA", "deadbeef")
    assert ru.is_dev_checkout() is True
    monkeypatch.delenv("MTGACOACH_SNAPSHOT_SHA", raising=False)

    # Manifest fetch (success + malformed/network error swallowing)
    class _FakeResp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(
        ru,
        "_default_opener",
        lambda req, timeout=5.0: _FakeResp(json.dumps({"version": "v4.0.254"}).encode("utf-8")),
    )
    assert ru.fetch_latest_published_version(channel="master", platform="win32") == "4.0.254"

    def _boom(req, timeout=5.0):
        raise OSError("offline")

    monkeypatch.setattr(ru, "_default_opener", _boom)
    assert ru.fetch_latest_published_version(channel="master", platform="win32") is None
