"""Tests for Wave 2 desktop 4-destination navigation, menu cleanup, and companion prompts."""

from __future__ import annotations

from typing import Any
from unittest.mock import Mock

import pytest

pytest.importorskip("PySide6")

from PySide6.QtCore import QObject, Signal

from arenamcp.desktop.compact_coach import CompactCoachPanel
from arenamcp.desktop.decks_tab import DecksTab
from arenamcp.desktop.leaderboard_tab import LeaderboardTab
from arenamcp.desktop.main_window import MainWindow
from arenamcp.desktop.repair_tab import RepairTab


def _patch_window_background_io(monkeypatch) -> None:
    monkeypatch.setenv("MTGACOACH_NO_UPDATE_CHECK", "1")
    monkeypatch.setattr(RepairTab, "run_checks", Mock())
    monkeypatch.setattr(DecksTab, "refresh", Mock())
    monkeypatch.setattr(DecksTab, "refresh_collection", Mock())
    monkeypatch.setattr(LeaderboardTab, "refresh", Mock())


def test_four_destination_nav_bar_switches_stack_and_keeps_five_pages(qapp, monkeypatch) -> None:
    _patch_window_background_io(monkeypatch)
    win = MainWindow()
    win.show()
    try:
        assert win._stack.count() == 5
        assert win._settings_gear_menu is not None
        assert win._limited_preview is not None

        assert win._stack.currentIndex() == 0
        assert win.nav_coach_btn.isChecked()

        win.nav_decks_btn.click()
        assert win._stack.currentIndex() == 3
        assert win.nav_decks_btn.isChecked()

        win.nav_history_btn.click()
        assert win._stack.currentIndex() == 2
        assert win.nav_history_btn.isChecked()
        assert win._history_page_perf_btn.isChecked()

        # Sub-header switcher toggles Match History [2] <-> Community Leaderboard [4]
        # while keeping the top "History" nav button checked.
        win._history_page_lb_btn.click()
        assert win._stack.currentIndex() == 4
        assert win.nav_history_btn.isChecked()
        assert win._lb_page_lb_btn.isChecked()

        win._lb_page_perf_btn.click()
        assert win._stack.currentIndex() == 2
        assert win.nav_history_btn.isChecked()

        win.nav_settings_btn.click()
        assert win._stack.currentIndex() == 1
        assert win.nav_settings_btn.isChecked()

        win.nav_coach_btn.click()
        assert win._stack.currentIndex() == 0
        assert win.nav_coach_btn.isChecked()

        # Programmatic views also keep nav bar synchronized.
        win._show_leaderboard_view()
        assert win._stack.currentIndex() == 4
        assert win.nav_history_btn.isChecked()

        win._show_repair_view()
        assert win._stack.currentIndex() == 1
        assert win.nav_settings_btn.isChecked()

        # LeaderboardTab hides the duplicate pending-decks sync card and routes to Decks -> My Decks.
        win.leaderboard_tab._set_pending_decks(
            [{"id": "w-1", "name": "Web Burn", "format": "standard", "main": []}]
        )
        assert win.leaderboard_tab.pending_frame.isHidden()
        assert not win.leaderboard_tab.pending_sync_note.isHidden()
        assert "Decks → My Decks" in win.leaderboard_tab.pending_sync_note.text()
    finally:
        win.close()


def test_tools_menu_excludes_redundant_page_navigation(qapp, monkeypatch) -> None:
    _patch_window_background_io(monkeypatch)
    win = MainWindow()
    try:
        tools_action = next(
            (a for a in win.menuBar().actions() if a.text().replace("&", "") == "Tools"),
            None,
        )
        assert tools_action is not None and tools_action.menu() is not None
        tools_menu = tools_action.menu()
        labels = [
            a.text().replace("&&", "&") for a in tools_menu.actions() if not a.isSeparator() and a.text()
        ]
        for forbidden in (
            "Decks…",
            "Match History…",
            "Leaderboard & Community…",
            "Setup & Repair…",
            "Draft deck recommendation…",
            "Open mtgacoach.com Profile ↗",
        ):
            assert forbidden not in labels, f"Unexpected nav entry left in Tools menu: {forbidden}"

        # Utilities, in-match actions, and diagnostics stay in Tools.
        assert any(label.startswith("Get Advice Now") for label in labels)
        assert "Reload Coaching Engine" in labels
        assert any(label.startswith("Save Debug Report") for label in labels)
        assert win.coach_panel.settings_gear_btn.menu() is win._settings_gear_menu
    finally:
        win.close()


def test_limited_deck_preview_shows_banner_without_modal_and_opens_limited_builder(qapp, monkeypatch) -> None:
    _patch_window_background_io(monkeypatch)
    win = MainWindow()
    win.show()
    try:
        preview_show = Mock()
        monkeypatch.setattr(win._limited_preview, "show", preview_show)

        real_load = getattr(win.decks_tab, "load_limited_preview", None)
        load_calls: list[dict[str, Any]] = []

        def spy_load(data: dict[str, Any]) -> None:
            load_calls.append(data)
            if callable(real_load):
                real_load(data)

        monkeypatch.setattr(win.decks_tab, "load_limited_preview", spy_load, raising=False)

        real_open_limited = getattr(win.decks_tab, "open_limited_builder", None)
        open_calls: list[dict[str, Any]] = []

        def spy_open_limited(data: dict[str, Any]) -> None:
            open_calls.append(data)
            if callable(real_open_limited):
                real_open_limited(data)

        monkeypatch.setattr(win.decks_tab, "open_limited_builder", spy_open_limited, raising=False)

        payload = {
            "event": "Sealed_FDN",
            "pool_size": 84,
            "pool": [{"grp_id": 93901, "name": "Abrade", "count": 2}],
            "options": [
                {
                    "recommended": True,
                    "label": "BR Midrange",
                    "cards": [],
                    "cuts": [],
                    "total": 40,
                    "lands": 17,
                    "curve": {},
                    "plan": "Pressure early.",
                }
            ],
        }
        assert win.coach_panel.limited_pool_banner.isHidden()

        win._session.limitedDeckPreviewChanged.emit(payload)
        qapp.processEvents()

        # Must NOT auto-pop the old read-only modal dialog.
        preview_show.assert_not_called()
        assert not win._limited_preview.isVisible()

        assert not win.coach_panel.limited_pool_banner.isHidden()
        assert win.coach_panel.limited_pool_banner.isVisible()
        assert "Limited pool detected (84 cards)" in win.coach_panel.limited_pool_label.text()
        assert load_calls == [payload]

        win.coach_panel.limited_pool_open_btn.click()
        qapp.processEvents()

        assert win._stack.currentIndex() == 3
        assert win.nav_decks_btn.isChecked()
        assert open_calls == [payload]
        if callable(real_open_limited):
            # When DecksTab v2 is present, verify it switched to Build a Deck -> Sealed & Draft mode.
            mode_combo = getattr(win.decks_tab, "build_mode_combo", None)
            if mode_combo is not None:
                assert (
                    "limited" in str(mode_combo.currentData() or "").lower()
                    or "sealed" in mode_combo.currentText().lower()
                )

        # Dismiss hides the banner cleanly.
        win.coach_panel.limited_pool_dismiss_btn.click()
        assert win.coach_panel.limited_pool_banner.isHidden()

        # limitedPoolDetected signal also triggers the banner.
        win._session.limitedPoolDetected.emit({"event": "PremierDraft_FDN", "pool_size": 45})
        assert not win.coach_panel.limited_pool_banner.isHidden()
        assert "Limited pool detected (45 cards)" in win.coach_panel.limited_pool_label.text()
    finally:
        win.close()


def test_deck_screen_context_shows_companion_chip_and_opens_editor(qapp, monkeypatch) -> None:
    _patch_window_background_io(monkeypatch)
    win = MainWindow()
    win.show()
    try:
        win.decks_tab.set_decks(
            [
                {
                    "deck_id": "deck-minsc",
                    "name": "Minsc & Boo",
                    "format": "Brawl_Ladder",
                    "cards": 100,
                    "complete": True,
                    "command_zone": [{"grp_id": 1, "count": 1}],
                    "main": [{"grp_id": 7, "count": 99}],
                    "sideboard": [],
                    "companions": [],
                }
            ]
        )
        assert win.coach_panel.deck_screen_banner.isHidden()

        win._session.deckScreenContextChanged.emit(
            {
                "deck_id": "deck-minsc",
                "deck_name": "Minsc & Boo",
                "format_label": "Competitive Brawl",
                "legal": False,
                "summary": "Minsc & Boo is banned as Commander in Competitive Brawl.",
            }
        )
        qapp.processEvents()

        assert not win.coach_panel.deck_screen_banner.isHidden()
        assert win.coach_panel.deck_screen_banner.isVisible()
        assert (
            win.coach_panel.deck_screen_label.text() == "Viewing Minsc & Boo · Illegal in Competitive Brawl"
        )

        win.coach_panel.deck_screen_modify_btn.click()
        qapp.processEvents()

        assert win._stack.currentIndex() == 3
        assert win.nav_decks_btn.isChecked()
        assert win.decks_tab._editor is not None
        assert win.decks_tab._editor._deck["deck_id"] == "deck-minsc"

        # Legal context renders cleanly, and empty/None hides the banner.
        win._session.deckScreenContextChanged.emit(
            {
                "deck_id": "deck-std",
                "deck_name": "Mono Red",
                "format_label": "Standard",
                "legal": True,
            }
        )
        assert win.coach_panel.deck_screen_label.text() == "Viewing Mono Red · Legal in Standard"

        win.coach_panel.show_deck_screen_context(None)
        assert win.coach_panel.deck_screen_banner.isHidden()
    finally:
        if getattr(win.decks_tab, "_editor", None) is not None:
            win.decks_tab._editor.close()
        win.close()


def test_compact_coach_handles_stub_session_without_v2_signals(qapp) -> None:
    """Stub sessions missing limitedPoolDetected / deckScreenContextChanged must not crash."""

    class _StubSession(QObject):
        gameStateChanged = Signal(dict)
        turnPlanChanged = Signal(object)
        gamePlanChanged = Signal(object)
        statusChanged = Signal(str, str)
        commentaryStatusChanged = Signal(dict)
        spokenLine = Signal(str)
        adviceReceived = Signal(str, str)
        logEmitted = Signal(str, str)
        errorOccurred = Signal(str)
        mctsUpdated = Signal(object)
        bugReportSaved = Signal(str, str)
        startupStatusChanged = Signal(dict)
        backendHealthChanged = Signal(dict)
        concedeCountdownChanged = Signal(dict)

        def toggle_autopilot(self) -> None:
            pass

        def stop_speaking(self) -> None:
            pass

        def cycle_speed(self) -> None:
            pass

        def toggle_style(self) -> None:
            pass

        def toggle_mute(self) -> None:
            pass

        def set_voice(self, _voice_id: str) -> None:
            pass

    panel = CompactCoachPanel(session=_StubSession())  # type: ignore[arg-type]
    try:
        assert panel.limited_pool_banner.isHidden()
        assert panel.deck_screen_banner.isHidden()
        panel.show_limited_pool_prompt({"pool": [{"count": 23}, {"count": 17}]})
        assert "Limited pool detected (40 cards)" in panel.limited_pool_label.text()
        assert not panel.limited_pool_banner.isHidden()
    finally:
        panel.close()


def test_main_window_single_fire_signals_bridge_in_place_and_close_disconnect(qapp, monkeypatch) -> None:
    _patch_window_background_io(monkeypatch)
    pool_calls: list[dict[str, Any]] = []
    screen_calls: list[dict[str, Any]] = []
    orig_pool = CompactCoachPanel.show_limited_pool_prompt
    orig_screen = CompactCoachPanel.show_deck_screen_context

    def _wrapped_pool(self, data: Any) -> None:
        pool_calls.append(dict(data or {}))
        orig_pool(self, data)

    def _wrapped_screen(self, data: Any) -> None:
        screen_calls.append(dict(data or {}))
        orig_screen(self, data)

    monkeypatch.setattr(CompactCoachPanel, "show_limited_pool_prompt", _wrapped_pool)
    monkeypatch.setattr(CompactCoachPanel, "show_deck_screen_context", _wrapped_screen)

    win = MainWindow()
    win.show()
    try:
        win._session.limitedPoolDetected.emit({"event": "Sealed_FDN", "pool_size": 84})
        win._session.deckScreenContextChanged.emit(
            {"deck_id": "d1", "deck_name": "Gruul", "format_label": "Standard", "legal": True}
        )
        qapp.processEvents()
        assert len(pool_calls) == 1
        assert len(screen_calls) == 1

        win.decks_tab.on_deck_op(
            {
                "ok": True,
                "submitted_type": "SyncedDeckImport",
                "mode": "bridge_in_place",
                "name": "Gruul Brawl",
                "missing_count": 1,
            }
        )
        assert "Updated 'Gruul Brawl' in place in Arena!" in win.decks_tab._summary.text()
        assert "1 missing copies" in win.decks_tab._summary.text()
        assert win.decks_tab.refresh.called  # type: ignore[attr-defined]
        win.decks_tab.set_decks(
            [{"deck_id": "keep-me", "name": "Keep", "format": "standard", "cards": 60, "main": []}]
        )
    finally:
        win.close()

    assert getattr(win.decks_tab, "_session_connected", True) is False
    assert getattr(win.leaderboard_tab, "_deck_op_connected", True) is False
    win._session.deckListChanged.emit([], "")
    qapp.processEvents()
    assert len(win.decks_tab._decks) == 1
    assert win.decks_tab._decks[0]["deck_id"] == "keep-me"
