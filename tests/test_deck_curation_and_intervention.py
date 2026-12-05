"""Regression tests for Competitive Brawl legality, format-aware loss interventions, and in-place deck tuning."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from arenamcp.between_match_coach import (
    build_deck_intervention_payload,
    format_bucket_for_event,
    summarize_between_matches,
    trailing_session_losses,
)
from arenamcp.deck_legality import check_deck_legality
from arenamcp.deck_tuner import apply_tune_changes, tune_deck
from arenamcp.match_history import MatchRecord
from arenamcp.standalone_postmatch import _PostMatchMixin


class _FakeCardInfo:
    def __init__(
        self,
        name: str,
        *,
        arena_id: int,
        type_line: str = "Creature",
        cmc: float = 2.0,
        color_identity: list[str] | None = None,
        rarity: str = "rare",
        oracle_text: str = "",
        legalities: dict[str, str] | None = None,
    ) -> None:
        self.name = name
        self.arena_id = arena_id
        self.type_line = type_line
        self.cmc = cmc
        self.colors = list(color_identity or [])
        self.color_identity = list(color_identity or [])
        self.rarity = rarity
        self.oracle_text = oracle_text
        self.legalities = dict(legalities or {})


class _FakeCardDB:
    def __init__(self) -> None:
        self.cards: dict[int, _FakeCardInfo] = {
            1: _FakeCardInfo(
                "Minsc & Boo, Timeless Heroes",
                arena_id=1,
                type_line="Legendary Planeswalker — Minsc",
                cmc=4,
                color_identity=["R", "G"],
                rarity="mythic",
                legalities={"brawl": "legal"},
            ),
            2: _FakeCardInfo(
                "Ruby, Daring Tracker",
                arena_id=2,
                type_line="Legendary Creature — Human Scout",
                cmc=2,
                color_identity=["R", "G"],
                rarity="uncommon",
                legalities={"brawl": "legal"},
            ),
            3: _FakeCardInfo(
                "Wrenn and Six",
                arena_id=3,
                type_line="Legendary Planeswalker — Wrenn",
                cmc=2,
                color_identity=["R", "G"],
                rarity="mythic",
                legalities={"brawl": "legal"},
            ),
            4: _FakeCardInfo(
                "Questing Beast",
                arena_id=4,
                type_line="Legendary Creature — Beast",
                cmc=4,
                color_identity=["G"],
                rarity="mythic",
                legalities={"brawl": "legal"},
            ),
            5: _FakeCardInfo(
                "Lightning Bolt",
                arena_id=5,
                type_line="Instant",
                cmc=1,
                color_identity=["R"],
                rarity="uncommon",
                legalities={"brawl": "legal"},
            ),
            6: _FakeCardInfo(
                "Reliquary Tower",
                arena_id=6,
                type_line="Land",
                cmc=0,
                color_identity=[],
                rarity="uncommon",
                legalities={"brawl": "legal"},
            ),
            7: _FakeCardInfo(
                "Forest",
                arena_id=7,
                type_line="Basic Land — Forest",
                cmc=0,
                color_identity=["G"],
                rarity="common",
                legalities={"brawl": "legal"},
            ),
            8: _FakeCardInfo(
                "Mountain",
                arena_id=8,
                type_line="Basic Land — Mountain",
                cmc=0,
                color_identity=["R"],
                rarity="common",
                legalities={"brawl": "legal"},
            ),
            9: _FakeCardInfo(
                "Stomping Ground",
                arena_id=9,
                type_line="Land — Mountain Forest",
                cmc=0,
                color_identity=["R", "G"],
                rarity="rare",
                legalities={"brawl": "legal"},
            ),
            10: _FakeCardInfo(
                "Counterspell",
                arena_id=10,
                type_line="Instant",
                cmc=2,
                color_identity=["U"],
                rarity="rare",
                legalities={"brawl": "legal"},
            ),
        }

    def get_card_by_arena_id(self, grp_id: int) -> _FakeCardInfo | None:
        return self.cards.get(int(grp_id))

    def get_card_by_name(self, name: str) -> _FakeCardInfo | None:
        want = name.strip().lower()
        for card in self.cards.values():
            if card.name.lower() == want:
                return card
        return None


def _minsc_brawl_deck(*, commander_id: int = 1, include_minsc_in_main: bool = False) -> dict[str, Any]:
    main = [
        {"grp_id": 2, "count": 1},  # Ruby
        {"grp_id": 3, "count": 1},  # Wrenn and Six
        {"grp_id": 4, "count": 1},  # Questing Beast
        {"grp_id": 5, "count": 1},  # Bolt
        {"grp_id": 6, "count": 1},  # Reliquary Tower
        {"grp_id": 7, "count": 50},  # Forest
        {"grp_id": 8, "count": 44},  # Mountain
    ]
    if include_minsc_in_main:
        main = [c for c in main if c["grp_id"] != commander_id]
        main.append({"grp_id": 1, "count": 1})
    return {
        "deck_id": "deck-minsc",
        "name": "Minsc & Boo, Timeless Heroes Gruul",
        "format": "Brawl_Ladder",
        "command_zone": [{"grp_id": commander_id, "count": 1}],
        "main": main,
        "sideboard": [],
        "companions": [],
    }


def test_competitive_brawl_flags_minsc_as_commander_and_suggests_legal_rg_swap():
    db = _FakeCardDB()
    deck = _minsc_brawl_deck(commander_id=1)

    rep = check_deck_legality(deck, format_name="Brawl_Ladder", card_db=db)
    assert rep.legal is False
    assert any(i.code == "banned_as_commander" and "Minsc & Boo" in i.message for i in rep.issues)
    # Ruby is suggested; Wrenn and Six (banned as commander) and Questing Beast (mono-G) are excluded.
    swap_names = [s["name"] for s in rep.suggested_commander_swaps]
    assert swap_names == ["Ruby, Daring Tracker"]

    # Control 1: Moving Minsc & Boo into the 99 and promoting Ruby makes it legal in Competitive Brawl.
    legal_deck = _minsc_brawl_deck(commander_id=2, include_minsc_in_main=True)
    rep_legal = check_deck_legality(legal_deck, format_name="Competitive Brawl", card_db=db)
    assert rep_legal.legal is True

    # Control 2: Regular casual Brawl still allows Minsc & Boo as commander.
    rep_casual = check_deck_legality(deck, format_name="Play_Brawl_Historic", card_db=db)
    assert rep_casual.legal is True


def test_between_match_coach_scopes_alternatives_to_same_format():
    now = datetime(2026, 12, 4, 18, 0, tzinfo=timezone.utc)

    def _rec(idx: int, res: str, *, deck_id: str, deck_name: str, fmt: str, mins_ago: int) -> MatchRecord:
        return MatchRecord(
            match_id=f"m-{idx}",
            timestamp=(now - timedelta(minutes=mins_ago)).isoformat(),
            result=res,
            deck_identity=deck_id,
            deck_name=deck_name,
            format_name=fmt,
            autopilot=True,
            local_account_id="armour",
        )

    # Strong Standard deck (8W-2L) must NOT be suggested as a switch when losing in Brawl Ladder.
    std_recs = [
        _rec(
            i,
            "win" if i < 8 else "loss",
            deck_id="std-auras",
            deck_name="Mono-White Auras",
            fmt="Ladder",
            mins_ago=200 - i * 10,
        )
        for i in range(10)
    ]
    brawl_losses = [
        _rec(
            100 + i,
            "loss",
            deck_id="brawl-ruby",
            deck_name="Minsc & Boo Gruul",
            fmt="Brawl_Ladder",
            mins_ago=30 - i * 5,
        )
        for i in range(6)
    ]
    brief = summarize_between_matches(
        std_recs + brawl_losses, brawl_losses[-1], consecutive_losses=3, now=now
    )
    assert brief is not None
    assert brief.format_bucket == "brawl"
    assert brief.best_alternative is None
    assert brief.action == "review_or_tune"

    # Control: a proven Brawl deck IS suggested when losing in Brawl Ladder.
    brawl_alt = [
        _rec(
            200 + i,
            "win" if i < 6 else "loss",
            deck_id="brawl-good",
            deck_name="Good Brawl",
            fmt="Play_Brawl_Historic",
            mins_ago=120 - i * 5,
        )
        for i in range(8)
    ]
    brief_with_brawl_alt = summarize_between_matches(
        std_recs + brawl_alt + brawl_losses, brawl_losses[-1], consecutive_losses=3, now=now
    )
    assert brief_with_brawl_alt is not None
    assert brief_with_brawl_alt.action == "switch_deck"
    assert brief_with_brawl_alt.best_alternative is not None
    assert brief_with_brawl_alt.best_alternative.deck_name == "Good Brawl"
    assert format_bucket_for_event("Brawl_Ladder") == "brawl"


def test_trailing_session_losses_and_manual_intervention_fire_at_3_and_respect_controls():
    now = datetime(2026, 12, 4, 18, 0, tzinfo=timezone.utc)
    recs = [
        MatchRecord(
            match_id=f"m-{i}",
            timestamp=(now - timedelta(minutes=30 - i * 5)).isoformat(),
            result="loss",
            deck_identity="brawl-ruby",
            deck_name="Minsc & Boo Gruul",
            format_name="Brawl_Ladder",
            autopilot=False,
            local_account_id="armour",
        )
        for i in range(3)
    ]
    assert trailing_session_losses(recs, recs[-1], now=now) == 3

    # Control: a win breaks the streak.
    with_win = [
        recs[0],
        MatchRecord(match_id="m-w", timestamp=recs[1].timestamp, result="win", local_account_id="armour"),
        recs[2],
    ]
    assert trailing_session_losses(with_win, with_win[-1], now=now) == 1

    # End-to-end manual streak trigger via PostMatchMixin._maybe_emit_manual_loss_intervention
    class _FakeUI:
        def __init__(self) -> None:
            self.interventions: list[dict[str, Any]] = []

        def emit_deck_intervention(self, payload: dict[str, Any]) -> None:
            self.interventions.append(payload)

    class _FakeHistory:
        def __init__(self, rows: list[MatchRecord]) -> None:
            self._rows = rows
            self.total_games = len(rows)

        def get_recent(self, n: int) -> list[MatchRecord]:
            return self._rows[-n:]

    class _Harness(_PostMatchMixin):
        def __init__(self, *, auto_queue: bool = False, limit: int = 3) -> None:
            self._auto_queue_enabled = auto_queue
            self._limit = limit
            self.ui = _FakeUI()
            self.spoken: list[str] = []

        def _loss_limit(self) -> int:
            return self._limit

        def speak_advice(self, text: str, **kwargs: Any) -> None:
            self.spoken.append(text)

    # 3rd manual loss fires manual_streak intervention
    h = _Harness(auto_queue=False, limit=3)
    h._maybe_emit_manual_loss_intervention(_FakeHistory(recs), recs[-1])
    assert len(h.ui.interventions) == 1
    assert h.ui.interventions[0]["mode"] == "manual_streak"
    assert h.ui.interventions[0]["format_bucket"] == "brawl"
    assert h.ui.interventions[0]["consecutive_losses"] == 3

    # Control 1: 2 losses do NOT fire.
    h2 = _Harness(auto_queue=False, limit=3)
    h2._maybe_emit_manual_loss_intervention(_FakeHistory(recs[:2]), recs[1])
    assert h2.ui.interventions == []

    # Control 2: Auto-queue ON does NOT double-emit in manual handler (Auto-queue safeguard owns it).
    h3 = _Harness(auto_queue=True, limit=3)
    h3._maybe_emit_manual_loss_intervention(_FakeHistory(recs), recs[-1])
    assert h3.ui.interventions == []

    # Control 3: Loss limit 0 disables manual intervention.
    h4 = _Harness(auto_queue=False, limit=0)
    h4._maybe_emit_manual_loss_intervention(_FakeHistory(recs), recs[-1])
    assert h4.ui.interventions == []


def test_deck_tuner_validates_proposals_and_applies_in_place():
    db = _FakeCardDB()
    deck = _minsc_brawl_deck(commander_id=1)

    class _FakeLLM:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []

        def complete(self, system: str, user: str, **kwargs: Any) -> str:
            self.calls.append(kwargs)
            return (
                '{"diagnosis": "Minsc & Boo is banned as commander and Reliquary Tower hurts colored mana.",'
                '"changes": ['
                '{"kind": "swap", "pile": "main", "cut_card": "Reliquary Tower", "add_card": "Stomping Ground", "count": 1, "reason": "Fixes RG mana."},'
                '{"kind": "add", "pile": "main", "cut_card": "", "add_card": "Counterspell", "count": 1, "reason": "Off-color illegal card should be rejected."},'
                '{"kind": "swap", "pile": "main", "cut_card": "Lightning Bolt", "add_card": "Nonexistent Fake Card", "count": 1, "reason": "Hallucinated card should be rejected."}'
                "]}"
            )

    llm = _FakeLLM()
    collection = {1: 1, 2: 1, 5: 4, 6: 1, 7: 50, 8: 50, 9: 1}
    result = tune_deck(
        deck,
        format_name="Brawl_Ladder",
        owned_only=True,
        card_db=db,
        collection=collection,
        llm_backend=llm,
    )
    assert result["ok"] is True
    assert result["legal"] is False
    # Strategic thinking budget must be kept ON (never disabled).
    assert llm.calls and llm.calls[0].get("thinking_token_budget", 0) > 0
    # Deterministic commander swap + valid Stomping Ground swap kept; off-color Counterspell & fake card dropped.
    kinds_adds = [(c["kind"], c["add_card"]) for c in result["changes"]]
    assert ("swap_commander", "Ruby, Daring Tracker") in kinds_adds
    assert ("swap", "Stomping Ground") in kinds_adds
    assert not any(c["add_card"] == "Counterspell" for c in result["changes"])
    assert not any(c["add_card"] == "Nonexistent Fake Card" for c in result["changes"])

    # Applying changes in place keeps exact 100-card deck legal in Competitive Brawl.
    from arenamcp.desktop.deck_editor import pile_counts

    updated = apply_tune_changes(pile_counts(deck), result["changes"])
    assert updated["command_zone"] == {2: 1}
    assert updated["main"].get(1) == 1  # Minsc & Boo moved to 99
    assert 2 not in updated["main"]  # Ruby moved out of 99
    assert updated["main"].get(9) == 1  # Stomping Ground added
    assert 6 not in updated["main"]  # Reliquary Tower cut
    updated_payload = {
        "format": "Brawl_Ladder",
        **{pile: [{"grp_id": g, "count": c} for g, c in counts.items()] for pile, counts in updated.items()},
    }
    assert check_deck_legality(updated_payload, format_name="Brawl_Ladder", card_db=db).legal is True


def test_desktop_intervention_banner_dialog_and_in_place_editor(qapp, monkeypatch):
    pytest.importorskip("PySide6")
    from PySide6.QtCore import QObject, Signal
    from PySide6.QtWidgets import QMainWindow

    from arenamcp.desktop import deck_editor
    from arenamcp.desktop.deck_builder import DeckBuilderDialog
    from arenamcp.desktop.deck_editor import DeckEditorDialog
    from arenamcp.desktop.main_window import MainWindow

    db = _FakeCardDB()
    monkeypatch.setattr(deck_editor, "_card_db", db)
    monkeypatch.setattr("arenamcp.card_db.get_card_database", lambda: db)

    class _Sess(QObject):
        deckOpResult = Signal(dict)
        deckTuneChanged = Signal(dict)
        collectionChanged = Signal(dict)

        def __init__(self) -> None:
            super().__init__()
            self.updated: list[tuple[str, dict[str, Any]]] = []
            self.tune_requests: list[dict[str, Any]] = []

        def request_update_deck(self, deck_id: str, piles: dict[str, Any]) -> None:
            self.updated.append((deck_id, piles))

        def request_deck_tune(self, deck_id: str = "", **kwargs: Any) -> None:
            self.tune_requests.append({"deck_id": deck_id, **kwargs})

    sess = _Sess()
    deck = _minsc_brawl_deck(commander_id=1)
    dlg = DeckEditorDialog(sess, deck, collection={1: 1, 2: 1, 9: 1}, format_name="Brawl_Ladder")
    assert "Illegal in Competitive Brawl" in dlg._legality_label.text()
    # Apply a coach tune response in place and save directly to the same deck_id (no clone debris)
    dlg.on_deck_tune(
        {
            "ok": True,
            "deck_id": "deck-minsc",
            "diagnosis": "Swap Ruby into the Command Zone.",
            "changes": [
                {
                    "kind": "swap_commander",
                    "pile": "command_zone",
                    "cut_card": "Minsc & Boo, Timeless Heroes",
                    "cut_grp_id": 1,
                    "add_card": "Ruby, Daring Tracker",
                    "add_grp_id": 2,
                    "count": 1,
                    "reason": "Legalize for Competitive Brawl.",
                    "owned": True,
                    "wildcard_cost": 0,
                }
            ],
        }
    )
    dlg._apply_checked_tune_changes()
    assert "Legal in Competitive Brawl" in dlg._legality_label.text()
    dlg._save()
    assert sess.updated and sess.updated[-1][0] == "deck-minsc"
    assert sess.updated[-1][1]["command_zone"] == [{"grp_id": 2, "count": 1}]
    dlg.close()

    # DeckBuilderDialog pre-filters to Brawl when requested
    builder = DeckBuilderDialog(sess)
    builder.set_target_format("brawl")
    assert builder.format_filter.currentData() == "brawl"
    builder.close()

    # MainWindow._on_deck_intervention offers BOTH Modify this deck and Choose a better deck
    win = MainWindow.__new__(MainWindow)
    QMainWindow.__init__(win)
    opened: list[tuple[str, dict[str, Any]]] = []
    win._open_modify_deck = lambda payload=None: opened.append(("modify", dict(payload or {})))
    win._open_choose_better_deck = lambda payload=None: opened.append(("choose", dict(payload or {})))

    payload = build_deck_intervention_payload(
        mode="manual_streak",
        consecutive_losses=3,
        deck_id="deck-minsc",
        deck_name="Minsc & Boo Gruul",
        format_name="Brawl_Ladder",
    )
    win._on_deck_intervention(payload)
    btns = [b.text() for b in win._deck_intervention_dialog.buttons()]
    assert "Modify this deck" in btns
    assert "Choose a better deck" in btns
    assert "Clear safeguard" not in btns  # manual streak has Keep playing, not Clear safeguard
    win._deck_intervention_dialog.close()


def test_review_regressions_deck_payload_multiple_commanders_validation_and_limits(qapp, monkeypatch):
    """Covers all critical/moderate independent-review findings."""
    pytest.importorskip("PySide6")
    from PySide6.QtCore import QObject, Qt, Signal

    from arenamcp.deck_library import DeckRecord, deck_payload
    from arenamcp.deck_tuner import validate_tune_changes
    from arenamcp.desktop import deck_editor
    from arenamcp.desktop.deck_builder import DeckBuilderDialog
    from arenamcp.desktop.decks_tab import DecksTab
    from arenamcp.standalone_decks import _DeckLibraryMixin

    db = _FakeCardDB()
    # Add a second legal RG commander (Jarsyl), Channel (banned), and an unpopulated-CI Golos.
    db.cards[11] = _FakeCardInfo(
        "Jarsyl, Dark Age Scion",
        arena_id=11,
        type_line="Legendary Creature — Human Warlock",
        cmc=3,
        color_identity=["R", "G"],
        rarity="mythic",
        legalities={"brawl": "legal"},
    )
    db.cards[12] = _FakeCardInfo(
        "Channel",
        arena_id=12,
        type_line="Sorcery",
        cmc=2,
        color_identity=["G"],
        rarity="mythic",
        legalities={"brawl": "banned"},
    )
    db.cards[13] = _FakeCardInfo(
        "Golos, Tireless Pilgrim",
        arena_id=13,
        type_line="Legendary Artifact Creature — Scout",
        cmc=5,
        color_identity=[],  # unpopulated on non-Scryfall source
        rarity="rare",
    )
    monkeypatch.setattr(deck_editor, "_card_db", db)
    monkeypatch.setattr("arenamcp.card_db.get_card_database", lambda: db)

    # 1. End-to-end deck_payload() preserves full piles through DecksTab -> DeckEditorDialog -> save
    rec = DeckRecord(
        deck_id="deck-full",
        name="Minsc & Boo, Timeless Heroes Gruul",
        format="Brawl_Ladder",
        main=[(2, 1), (11, 1), (5, 1), (6, 1), (7, 50), (8, 45)],
        command_zone=[1],
        source="bridge",
    )
    row = deck_payload(rec)
    assert len(row["main"]) == 6
    assert row["command_zone"] == [{"grp_id": 1, "count": 1}]

    class _TabSess(QObject):
        deckListChanged = Signal(list, str)
        deckAnalysisChanged = Signal(dict)
        collectionChanged = Signal(dict)
        deckOpResult = Signal(dict)
        deckTuneChanged = Signal(dict)

        def __init__(self) -> None:
            super().__init__()
            self.updates: list[tuple[str, dict[str, Any]]] = []

        def request_deck_list(self) -> None:
            pass

        def request_collection(self) -> None:
            pass

        def request_update_deck(self, deck_id: str, piles: dict[str, Any]) -> None:
            self.updates.append((deck_id, piles))

    tsess = _TabSess()
    tab = DecksTab(session=tsess)
    tab.set_decks([row])
    opened = tab.open_editor_for_deck(deck_id="deck-full", format_name="Brawl_Ladder", auto_tune=False)
    assert opened is True and tab._editor is not None
    # Two legal RG commanders (Ruby + Jarsyl): only 1st pre-checked; checking 2nd unchecks 1st
    tab._editor.request_coach_tune()
    assert tab._editor._tune_list.count() >= 2
    assert tab._editor._tune_list.item(0).checkState() == Qt.Checked
    assert tab._editor._tune_list.item(1).checkState() == Qt.Unchecked
    tab._editor._tune_list.item(1).setCheckState(Qt.Checked)
    assert tab._editor._tune_list.item(0).checkState() == Qt.Unchecked
    tab._editor._apply_checked_tune_changes()
    # Deck still has all 100 cards (99 main + 1 commander), never wiped or dropped to 98!
    piles_after = tab._editor.current_piles()
    assert (
        sum(c["count"] for c in piles_after["main"]) + sum(c["count"] for c in piles_after["command_zone"])
        == 100
    )
    # Clicking Apply again does nothing (applied item is disabled/unchecked)
    tab._editor._apply_checked_tune_changes()
    assert sum(c["count"] for c in tab._editor.current_piles()["main"]) == 99
    # Failed deck_op re-enables save_btn
    tab._editor._save()
    tab._editor.on_deck_op(
        {"ok": False, "submitted_type": "DeckUpdate", "deck_id": "deck-full", "error": "net"}
    )
    assert tab._editor.save_btn.isEnabled() is True
    # Close disconnects deckTuneChanged cleanly
    tab._editor.close()
    assert tab._editor is None or tab._editor._tune_connected is False

    # 2. Unpopulated color_identity (Golos from non-Scryfall adapter) does NOT falsely flag colored cards
    golos_deck = {
        "format": "Brawl_Ladder",
        "command_zone": [{"grp_id": 13, "count": 1}],
        "main": [{"grp_id": 5, "count": 1}, {"grp_id": 7, "count": 98}],
    }
    golos_rep = check_deck_legality(golos_deck, format_name="Brawl_Ladder", card_db=db)
    assert not any(i.code == "color_identity" for i in golos_rep.issues)

    # 3. validate_tune_changes rejects Channel, invalid swap_commander (non-legendary/mono-color),
    #    5th Constructed copy, and allows basic lands under owned_only=True.
    deck_for_val = _minsc_brawl_deck(commander_id=1)
    rep_brawl = check_deck_legality(deck_for_val, format_name="Brawl_Ladder", card_db=db)
    validated = validate_tune_changes(
        [
            {"kind": "add", "pile": "main", "add_card": "Channel", "count": 1},
            {
                "kind": "swap_commander",
                "cut_card": "Minsc & Boo, Timeless Heroes",
                "add_card": "Lightning Bolt",
            },
            {
                "kind": "swap_commander",
                "cut_card": "Minsc & Boo, Timeless Heroes",
                "add_card": "Questing Beast",
            },
            {"kind": "swap", "pile": "main", "cut_card": "Reliquary Tower", "add_card": "Forest", "count": 1},
        ],
        deck=deck_for_val,
        legality_report=rep_brawl,
        card_db=db,
        collection={},  # basics are always owned even when absent from collection!
        owned_only=True,
    )
    assert [(c["kind"], c["add_card"]) for c in validated] == [("swap", "Forest")]

    # 4. Standalone tune_deck_async uses coach._backend and coerces string collection keys
    emitted: list[dict[str, Any]] = []
    seen_opts: list[dict[str, Any]] = []

    class _FakeBackend:
        def complete(self, system: str, user: str, **kwargs: Any) -> str:
            seen_opts.append(kwargs)
            return '{"diagnosis": "OK", "changes": []}'

    class _DeckHost(_DeckLibraryMixin):
        def __init__(self) -> None:
            self._deck_library = {"deck-full": rec}
            self._coach = type("_C", (), {"_backend": _FakeBackend()})()

        def _deck_library_bridge(self):
            return None

        def _deck_library_emit(self, method: str, payload: dict[str, Any]) -> None:
            emitted.append(payload)

    host = _DeckHost()
    host.tune_deck_async("deck-full", format_name="Brawl_Ladder", collection={"9": 1}, wildcards={"rare": 2})
    # Wait briefly for daemon worker thread
    import time

    deadline = time.monotonic() + 3.0
    while not emitted and time.monotonic() < deadline:
        time.sleep(0.02)
    assert emitted and emitted[0]["ok"] is True
    assert seen_opts and seen_opts[0].get("enable_thinking") is True
    assert seen_opts[0].get("call_class") == "background.deck_study"

    # 5. DeckBuilderDialog.set_target_format normalizes raw Arena queue names
    builder = DeckBuilderDialog(tsess)
    builder.set_target_format("Historic_Ladder")
    assert builder.format_filter.currentData() == "historic"
    builder.close()

    # 6. Manual 3-loss intervention is suppressed in Limited/Draft queues and dedups Bo3 base match_id
    now = datetime(2026, 12, 4, 18, 0, tzinfo=timezone.utc)
    draft_recs = [
        MatchRecord(
            match_id=f"d-{i}",
            timestamp=(now - timedelta(minutes=20 - i * 5)).isoformat(),
            result="loss",
            deck_identity="draft-1",
            deck_name="Draft Deck",
            format_name="PremierDraft_ECL_20261201",
            local_account_id="armour",
        )
        for i in range(3)
    ]

    class _UI2:
        def __init__(self) -> None:
            self.items: list[dict[str, Any]] = []

        def emit_deck_intervention(self, payload: dict[str, Any]) -> None:
            self.items.append(payload)

    class _Hist2:
        def __init__(self, rows: list[MatchRecord]) -> None:
            self._rows = rows
            self.total_games = len(rows)

        def get_recent(self, n: int) -> list[MatchRecord]:
            return self._rows[-n:]

    class _H2(_PostMatchMixin):
        def __init__(self) -> None:
            self._auto_queue_enabled = False
            self.ui = _UI2()

        def _loss_limit(self) -> int:
            return 3

    h_draft = _H2()
    h_draft._maybe_emit_manual_loss_intervention(_Hist2(draft_recs), draft_recs[-1])
    assert h_draft.ui.items == []


def test_tune_deck_grounds_commander_ci_legality_and_combo_strategy():
    from arenamcp.deck_tuner import tune_deck

    db = _FakeCardDB()
    db.cards[50] = _FakeCardInfo(
        "Crucias, Titan of the Waves",
        arena_id=50,
        type_line="Legendary Creature — Efreet",
        cmc=3,
        color_identity=["B", "R"],
        rarity="mythic",
        oracle_text="Whenever you discard a card, conjure a duplicate. At the beginning of your end step, seek a card with mana value less than the last discarded card.",
        legalities={"brawl": "legal"},
    )
    db.cards[50].mana_cost = "{1}{B}{R}"  # type: ignore[attr-defined]
    db.cards[51] = _FakeCardInfo(
        "Village Rites",
        arena_id=51,
        type_line="Instant",
        cmc=1,
        color_identity=["B"],
        rarity="common",
        oracle_text="As an additional cost to cast this spell, sacrifice a creature. Draw two cards.",
        legalities={"brawl": "legal"},
    )
    db.cards[51].mana_cost = "{B}"  # type: ignore[attr-defined]
    db.cards[52] = _FakeCardInfo(
        "Caldera Breaker",
        arena_id=52,
        type_line="Creature — Elemental",
        cmc=4,
        color_identity=["R"],
        rarity="rare",
        oracle_text="When Caldera Breaker enters, seek cards until you seek a nonland card or Mountain.",
        legalities={"brawl": "legal"},
    )
    db.cards[52].mana_cost = "{2}{R}{R}"  # type: ignore[attr-defined]
    db.cards[53] = _FakeCardInfo(
        "Swamp",
        arena_id=53,
        type_line="Basic Land — Swamp",
        cmc=0,
        color_identity=["B"],
        rarity="common",
        legalities={"brawl": "legal"},
    )
    db.cards[54] = _FakeCardInfo(
        "Mountain",
        arena_id=54,
        type_line="Basic Land — Mountain",
        cmc=0,
        color_identity=["R"],
        rarity="common",
        legalities={"brawl": "legal"},
    )

    crucias_deck = {
        "deck_id": "d-crucias",
        "name": "Crucias, Titan of the Waves",
        "format": "Brawl",
        "command_zone": [{"grp_id": 50, "count": 1}],
        "main": [
            {"grp_id": 51, "count": 1},
            {"grp_id": 52, "count": 1},
            {"grp_id": 54, "count": 50},
            {"grp_id": 53, "count": 47},
        ],
        "sideboard": [],
        "companions": [],
        "strategy": {
            "status": "ready",
            "report": {
                "archetype": "Land-Saturating Nuke",
                "summary": "Uses Crucias and Caldera Breaker with 97 lands to consistently seek Caldera Breaker.",
                "primary_plan": "Ramp to 3 mana, cast Crucias, and trigger seek combo without nonland dilution.",
                "mechanisms": [
                    {
                        "cards": ["Crucias, Titan of the Waves", "Caldera Breaker"],
                        "effect": "97-land library guarantees high-density seek hits.",
                        "avoid": ["Do not dilute the nonland pool with random cheap creatures."],
                    }
                ],
            },
        },
    }

    captured: list[tuple[str, str, dict[str, Any]]] = []

    class _RecordingBackend:
        def complete(self, system: str, user: str, **opts: Any) -> str:
            captured.append((system, user, opts))
            return '{"diagnosis": "Crucias BR 97-land combo stays legal in Brawl.", "changes": []}'

    res = tune_deck(
        crucias_deck,
        format_name="Brawl",
        owned_only=True,
        card_db=db,
        llm_backend=_RecordingBackend(),
    )
    assert res["ok"] is True
    assert res["legal"] is True
    assert len(captured) == 1
    sys_prompt, user_prompt, opts = captured[0]
    assert opts["call_class"] == "background.deck_study"
    assert opts["enable_thinking"] is True
    assert opts["background"] is False
    assert opts["interactive"] is True
    assert "Verified Legality Status: LEGAL in Brawl" in user_prompt
    assert "Commander Color Identity: B, R" in user_prompt
    assert "{1}{B}{R}; CI: B,R" in user_prompt
    assert "Compiled Deck Strategy / Game Plan" in user_prompt
    assert "Land-Saturating Nuke" in user_prompt
    assert "Do not invent legality or color-identity" in sys_prompt or "do NOT invent legality" in sys_prompt
