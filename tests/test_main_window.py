from __future__ import annotations

import pytest

pytest.importorskip("PySide6")

from arenamcp.desktop.main_window import MainWindow


def test_main_window_init(qapp, monkeypatch):
    from unittest.mock import Mock

    from arenamcp.desktop.repair_tab import RepairTab

    # Showing Setup & Repair auto-runs the real RepairEngine on a thread,
    # which repairs the real install (BepInEx into the MTGA folder).
    run_checks = Mock()
    monkeypatch.setattr(RepairTab, "run_checks", run_checks)
    win = MainWindow()
    win.show()
    assert win.coach_panel is not None
    assert win.repair_tab is not None
    assert win._stack.count() == 5  # coach, Setup & Repair, Match History, Decks, Leaderboard & Community

    # Test navigation
    win._show_repair_view()
    assert win._stack.currentIndex() == 1
    run_checks.assert_called_once()  # the tab's auto-run, into the stub
    win._show_performance_view()
    assert win._stack.currentIndex() == 2
    win._show_coach_view()
    assert win._stack.currentIndex() == 0

    win.close()


def test_watchdog_ping_bridge_delivers_pong(qapp):
    from arenamcp.desktop.ui_watchdog import WatchdogPingBridge

    bridge = WatchdogPingBridge()
    pongs = []

    def on_pong():
        pongs.append(True)

    bridge.ping_requested.emit(on_pong)
    qapp.processEvents()

    assert pongs == [True]


def test_reload_engine_keeps_window_open(qapp, monkeypatch):
    from unittest.mock import Mock

    win = MainWindow()
    reload_engine = Mock()
    monkeypatch.setattr(win._session, "restart", reload_engine)
    try:
        win.coach_panel.reload_engine_requested.emit()
        reload_engine.assert_called_once_with()
        assert not win._closed
        assert win._session is win.coach_panel._session
    finally:
        win.close()


def test_autopilot_bug_button_routes_to_capture(qapp, monkeypatch):
    from unittest.mock import Mock

    capture = Mock()
    monkeypatch.setattr("arenamcp.desktop.coach_session.CoachSession.trigger_autopilot_bug", capture)
    win = MainWindow()
    try:
        win.coach_panel.autopilot_bug_requested.emit()
        capture.assert_called_once_with()
    finally:
        win.close()


def test_update_button_tracks_download_and_requests_approval(qapp, monkeypatch, tmp_path):
    import json
    from unittest.mock import Mock

    from PySide6.QtWidgets import QMessageBox

    marker = tmp_path / "pending.json"
    monkeypatch.setenv("MTGACOACH_VELOPACK_PENDING", str(marker))
    win = MainWindow()
    try:
        button = win.coach_panel.update_btn
        assert not button.isHidden() and not button.isEnabled()
        from arenamcp.desktop.release_updates import pending_update

        marker.write_text(json.dumps({"version": "1.0.14", "downloading": True, "automatic": None}))
        win._show_pending_release()
        assert "Downloading 1.0.14" in button.text() and not button.isEnabled()
        assert pending_update() is None
        marker.write_text(json.dumps({"version": "1.0.14", "automatic": False}))
        win._show_pending_release()
        assert button.isEnabled() and button.text() == "Update to 1.0.14"
        apply = Mock()
        monkeypatch.setattr(win, "_apply_release", apply)
        for answer in (QMessageBox.No, QMessageBox.Yes):
            monkeypatch.setattr(QMessageBox, "question", lambda *args, result=answer: result)
            button.click()
            if answer == QMessageBox.No:
                apply.assert_not_called()
        apply.assert_called_once_with(approved=True)
        marker.unlink()
        win._show_pending_release()
        assert not button.isEnabled()
    finally:
        win.close()


def test_shortcut_rows_and_darwin_chord_registration(qapp, monkeypatch):
    from unittest.mock import Mock

    from arenamcp.desktop.hotkeys import HotkeyManager

    win = MainWindow()
    try:
        monkeypatch.setattr("arenamcp.desktop.main_window.sys.platform", "darwin")
        darwin_keys = [k for k, _ in win._shortcut_rows()]
        assert "Cmd+Shift+C" in darwin_keys
        assert any("Cmd+Shift+D" in k for k in darwin_keys)

        monkeypatch.setattr("arenamcp.desktop.main_window.sys.platform", "win32")
        win_keys = [k for k, _ in win._shortcut_rows()]
        assert "Ctrl+Shift+C" in win_keys
        assert any("Ctrl+Shift+D" in k for k in win_keys)

        # Modifier chords must not be forwarded to DarwinHotkeyListener
        monkeypatch.setattr("arenamcp.desktop.hotkeys.sys.platform", "darwin")
        hm = HotkeyManager(win)
        fake_listener = Mock()
        fake_listener.register.return_value = True
        hm._darwin_listener = fake_listener
        hm.register("Ctrl+Shift+C", lambda: None)
        fake_listener.register.assert_not_called()
        assert "Ctrl+Shift+C" in hm._shortcuts
        hm.register("F12", lambda: None)
        fake_listener.register.assert_called_once()
        hm.unregister_all()
    finally:
        win.close()


def test_update_reminder_waits_for_match_end_pauses_stale_auto_queue_and_applies(qapp, monkeypatch, tmp_path):
    import json
    from unittest.mock import Mock

    marker = tmp_path / "pending.json"
    monkeypatch.setenv("MTGACOACH_VELOPACK_PENDING", str(marker))
    monkeypatch.setenv("MTGACOACH_NO_UPDATE_CHECK", "1")
    monkeypatch.setattr("arenamcp.desktop.main_window.read_version", lambda: "4.0.206")
    win = MainWindow()
    try:
        # Turn Auto-queue ON and enter an active match first.
        win.coach_panel._auto_queue_enabled = True
        saved_setting_before = win.coach_panel._settings.get("auto_queue_enabled")
        win._on_game_state_for_updates(
            {"turn": {"turn_number": 3, "phase": "Main1", "step": ""}, "pending_decision": ""}
        )
        assert win._in_match is True

        # Stage a manual-approval update 47 builds ahead while mid-match:
        # footer button highlights immediately, but dialog waits until match ends.
        marker.write_text(json.dumps({"version": "4.0.253", "automatic": False}))
        win._show_pending_release()
        assert win.coach_panel.update_btn.property("variant") == "primary"
        assert win._update_reminder_dialog is None
        assert win.coach_panel._auto_queue_enabled is True

        # Match ends with a realistic get_game_state() reset snapshot (non-empty turn dict with turn_number=0).
        idle_state = {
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
        win._on_game_state_for_updates(idle_state)
        assert win._in_match is False
        dialog = win._update_reminder_dialog
        assert dialog is not None and dialog.isVisible()
        assert "4.0.253" in dialog.text()
        assert "47 builds behind" in dialog.text()
        assert "Auto-queue was paused" in dialog.informativeText()
        assert win.coach_panel._auto_queue_enabled is False
        # Pausing for an update must NOT clobber persisted auto_queue_enabled in settings.json.
        assert win.coach_panel._settings.get("auto_queue_enabled") == saved_setting_before

        apply = Mock()
        monkeypatch.setattr(win, "_apply_release", apply)
        update_btn = next(b for b in dialog.buttons() if "Update & Restart" in b.text())
        update_btn.click()
        apply.assert_called_once_with(approved=True)
    finally:
        win.close()


def test_remote_outdated_client_prompts_even_without_staged_marker(qapp, monkeypatch):
    from unittest.mock import Mock

    monkeypatch.delenv("MTGACOACH_VELOPACK_PENDING", raising=False)
    monkeypatch.setenv("MTGACOACH_NO_UPDATE_CHECK", "1")
    monkeypatch.setattr("arenamcp.desktop.main_window.read_version", lambda: "4.0.206")
    win = MainWindow()
    try:
        assert win.coach_panel.update_btn.isHidden()
        win._on_remote_release_found("4.0.253")
        assert not win.coach_panel.update_btn.isHidden()
        assert win.coach_panel.update_btn.property("variant") == "primary"
        assert win.coach_panel.update_btn.text() == "Update to 4.0.253"
        dialog = win._update_reminder_dialog
        assert dialog is not None and dialog.isVisible()

        opened = Mock()
        monkeypatch.setattr("arenamcp.desktop.main_window.open_url", opened)
        dl_btn = next(b for b in dialog.buttons() if "Open Download Page" in b.text())
        dl_btn.click()
        opened.assert_called_once()
    finally:
        win.close()


def test_downloading_suppresses_conflicting_remote_prompt_and_managed_remote_quits(
    qapp, monkeypatch, tmp_path
):
    import json
    from unittest.mock import Mock

    marker = tmp_path / "pending.json"
    monkeypatch.setenv("MTGACOACH_VELOPACK_PENDING", str(marker))
    monkeypatch.setenv("MTGACOACH_NO_UPDATE_CHECK", "1")
    monkeypatch.setattr("arenamcp.desktop.main_window.read_version", lambda: "4.0.206")
    win = MainWindow()
    try:
        # While Velopack is actively downloading, even if remote check knows 4.0.253,
        # button stays disabled "Downloading ..." and no conflicting dialog pops.
        marker.write_text(json.dumps({"version": "4.0.253", "downloading": True, "automatic": None}))
        win._on_remote_release_found("4.0.253")
        assert "Downloading 4.0.253" in win.coach_panel.update_btn.text()
        assert not win.coach_panel.update_btn.isEnabled()
        assert win._update_reminder_dialog is None

        # If download marker clears (e.g. long-running host didn't download yet), remote
        # reminder offers "Quit to Update" (clean close -> code 0, NOT exit 42).
        marker.unlink()
        win._show_pending_release()
        dialog = win._update_reminder_dialog
        assert dialog is not None and dialog.isVisible()
        quit_btn = next(b for b in dialog.buttons() if "Quit to Update" in b.text())
        close_mock = Mock()
        restart_mock = Mock()
        monkeypatch.setattr(win, "close", close_mock)
        monkeypatch.setattr(win, "_restart_coach", restart_mock)
        quit_btn.click()
        close_mock.assert_called_once_with()
        restart_mock.assert_not_called()
    finally:
        # Restore real close before teardown if patched
        monkeypatch.undo()
        win.close()


def test_update_reminder_snooze_counts_matches_and_resets_on_newer_version(qapp, monkeypatch, tmp_path):
    import json

    marker = tmp_path / "pending.json"
    monkeypatch.setenv("MTGACOACH_VELOPACK_PENDING", str(marker))
    monkeypatch.setenv("MTGACOACH_NO_UPDATE_CHECK", "1")
    monkeypatch.setattr("arenamcp.desktop.main_window.read_version", lambda: "4.0.206")
    win = MainWindow()
    idle = {"turn": {"turn_number": 0, "phase": "", "step": ""}, "pending_decision": ""}
    active = {"turn": {"turn_number": 2, "phase": "Main1", "step": ""}, "pending_decision": ""}
    try:
        marker.write_text(json.dumps({"version": "4.0.253", "automatic": False}))
        win._show_pending_release()
        assert win._update_reminder_dialog is not None and win._update_reminder_dialog.isVisible()
        later_btn = next(b for b in win._update_reminder_dialog.buttons() if b.text() == "Later")
        later_btn.click()
        qapp.processEvents()
        assert win._update_reminder_dialog is None

        # 4 completed matches stay quiet while snoozed.
        for _ in range(4):
            win._on_game_state_for_updates(active)
            win._on_game_state_for_updates(idle)
            assert win._update_reminder_dialog is None

        # 5th completed match re-prompts.
        win._on_game_state_for_updates(active)
        win._on_game_state_for_updates(idle)
        assert win._update_reminder_dialog is not None and win._update_reminder_dialog.isVisible()
        next(b for b in win._update_reminder_dialog.buttons() if b.text() == "Later").click()
        qapp.processEvents()
        assert win._update_reminder_dialog is None

        # Newer published version resets snooze immediately.
        marker.write_text(json.dumps({"version": "4.0.254", "automatic": False}))
        win._show_pending_release()
        assert win._update_reminder_dialog is not None and win._update_reminder_dialog.isVisible()
        assert "4.0.254" in win._update_reminder_dialog.text()
    finally:
        win.close()
