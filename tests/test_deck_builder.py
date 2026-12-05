from unittest.mock import Mock

import pytest

pytest.importorskip("PySide6")

from PySide6.QtCore import QObject, Signal
from PySide6.QtWidgets import QApplication, QMessageBox

from arenamcp.desktop.deck_builder import DeckBuilderDialog


class Session(QObject):
    collectionChanged = Signal(dict)

    def __init__(self):
        super().__init__()
        self.request_collection = Mock()


def candidate(owned=False, affordable=True):
    return {
        "name": "Test list",
        "source": "Test source",
        "source_rank": 1,
        "meta_share": "10%",
        "export": "Deck\n60 Island",
        "cost": {
            "owned": owned,
            "affordable": affordable,
            "missing": {} if owned else {"Spell": 2},
            "spend": {} if owned else {"rare": 2},
            "unknown": [],
        },
    }


def test_filter_and_import_do_not_spend_wildcards(qapp):
    session = Session()
    dialog = DeckBuilderDialog(session)
    dialog._loaded([candidate(owned=True), candidate(), candidate(affordable=False)], "")
    assert dialog.table.rowCount() == 1
    dialog.mode.setCurrentIndex(1)
    assert dialog.table.rowCount() == 2
    dialog.mode.setCurrentIndex(2)
    assert dialog.table.rowCount() == 3
    dialog.table.selectRow(0)
    dialog.copy_button.click()
    assert QApplication.clipboard().text() == "About\nName Test list\n\nDeck\n60 Island"
    assert "No wildcards have been spent" in dialog.status.text()
    dialog.close()


def test_arena_export_and_split_export_roundtrip_deck_name(qapp):
    from arenamcp import cloud_sync
    from arenamcp.deck_candidates import arena_export, split_export

    named = {
        "name": "Ruby Competitive Brawl",
        "commander": ["1 Ruby, Daring Tracker"],
        "mainboard": ["99 Forest"],
    }
    exported = arena_export(named, format_name="brawl")
    assert exported.startswith("About\nName Ruby Competitive Brawl\n\nCommander\n1 Ruby, Daring Tracker")
    parsed = split_export(exported)
    assert parsed["name"] == "Ruby Competitive Brawl"
    assert parsed["commander"] == ["1 Ruby, Daring Tracker"]
    assert parsed["mainboard"] == ["99 Forest"]

    # Control: unnamed deck export omits About header
    unnamed = {"mainboard": ["60 Island"]}
    assert arena_export(unnamed) == "Deck\n60 Island"

    # Synced clipboard export carries About / Name too
    synced_text = cloud_sync.build_arena_export_text(
        {
            "name": "Ruby Competitive Brawl",
            "commander": [{"count": 1, "name": "Ruby, Daring Tracker"}],
            "main": [{"count": 99, "name": "Forest"}],
        }
    )
    assert synced_text.startswith("About\nName Ruby Competitive Brawl\n\nCommander\n1 Ruby, Daring Tracker")

    # DeckBuilderDialog handles SyncedDeckImport clipboard fallback cleanly
    session = Session()
    dialog = DeckBuilderDialog(session)
    dialog._on_deck_op(
        {
            "ok": True,
            "submitted_type": "SyncedDeckImport",
            "mode": "clipboard",
            "name": "Ruby Competitive Brawl",
            "export_text": synced_text,
            "reason": "bridge offline",
        }
    )
    assert QApplication.clipboard().text() == synced_text
    assert "Ruby Competitive Brawl" in dialog.status.text()
    dialog.close()


def test_collection_failure_allows_retry(qapp):
    session = Session()
    dialog = DeckBuilderDialog(session)
    dialog.refresh_button.click()
    session.request_collection.assert_called_once()
    session.collectionChanged.emit({"ok": False, "error": "Return home"})
    assert dialog.refresh_button.isEnabled()
    assert "Return home" in dialog.status.text()
    dialog.close()


def test_popup_explains_reentry_and_opens_builder(qapp, monkeypatch):
    from arenamcp.deck_recommendation import ADVICE_LABEL
    from arenamcp.desktop.main_window import MainWindow

    monkeypatch.setattr(MainWindow, "_start_session", lambda self: None)
    win = MainWindow()
    try:
        win._show_decks_view = Mock()
        win.decks_tab.open_builder = Mock()
        win._on_deck_invitation("Would you like help building a new deck?", ADVICE_LABEL)
        popup = win._deck_invitation
        assert "Decks → Build a stronger deck" in popup.informativeText()
        next(b for b in popup.buttons() if popup.buttonRole(b) == QMessageBox.AcceptRole).click()
        win.decks_tab.open_builder.assert_called_once()
        win._show_decks_view.assert_called_once()
    finally:
        win.close()


def test_popup_acceptance_enters_real_builder_and_reads_collection(qapp, monkeypatch):
    from arenamcp.deck_recommendation import ADVICE_LABEL
    from arenamcp.desktop.main_window import MainWindow

    monkeypatch.setattr(MainWindow, "_start_session", lambda self: None)
    win = MainWindow()
    try:
        win._session.set_auto_queue = Mock()
        win._session.request_collection = Mock()
        win._session.request_deck_list = Mock()
        win._session.adviceReceived.emit("Would you like help building a new deck?", ADVICE_LABEL)
        popup = win._deck_invitation
        next(b for b in popup.buttons() if popup.buttonRole(b) == QMessageBox.AcceptRole).click()
        assert win._stack.currentIndex() == 3
        assert win.decks_tab._builder.isVisible()
        win._session.set_auto_queue.assert_called_once_with(False)
        win._session.request_collection.assert_called_once()
        win._session.collectionChanged.emit({"ok": False, "error": "bridge offline"})
        assert "bridge offline" in win.decks_tab._builder.status.text()
        assert win.decks_tab._builder.refresh_button.isEnabled()
    finally:
        win.close()


def test_popup_decline_leaves_queue_and_builder_alone(qapp, monkeypatch):
    from arenamcp.deck_recommendation import ADVICE_LABEL
    from arenamcp.desktop.main_window import MainWindow

    monkeypatch.setattr(MainWindow, "_start_session", lambda self: None)
    win = MainWindow()
    try:
        win._session.set_auto_queue = Mock()
        win._session.request_collection = Mock()
        win._session.adviceReceived.emit("Would you like help building a new deck?", ADVICE_LABEL)
        popup = win._deck_invitation
        next(b for b in popup.buttons() if popup.buttonRole(b) == QMessageBox.RejectRole).click()
        assert not hasattr(win.decks_tab, "_builder")
        win._session.set_auto_queue.assert_not_called()
        win._session.request_collection.assert_not_called()
    finally:
        win.close()
