"""Tests for deck lineage tracking, workshop in-place ops, deck screen detection, and pipe/session wiring."""

from __future__ import annotations

import time
from types import SimpleNamespace
from typing import Any

import pytest

from arenamcp import deck_lineage, deck_workshop_ops
from arenamcp.deck_library import DeckRecord
from arenamcp.match_history import MatchRecord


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
            10001: _FakeCardInfo(
                "Minsc & Boo, Timeless Heroes",
                arena_id=10001,
                type_line="Legendary Planeswalker — Minsc",
                cmc=4,
                color_identity=["R", "G"],
                rarity="mythic",
                legalities={"brawl": "legal"},
            ),
            10002: _FakeCardInfo(
                "Ruby, Daring Tracker",
                arena_id=10002,
                type_line="Legendary Creature — Human Scout",
                cmc=2,
                color_identity=["R", "G"],
                rarity="uncommon",
                legalities={"brawl": "legal"},
            ),
            10005: _FakeCardInfo(
                "Lightning Bolt",
                arena_id=10005,
                type_line="Instant",
                cmc=1,
                color_identity=["R"],
                rarity="uncommon",
                legalities={"brawl": "legal", "standard": "not_legal"},
                oracle_text="Lightning Bolt deals 3 damage to any target.",
            ),
            10006: _FakeCardInfo(
                "Llanowar Elves",
                arena_id=10006,
                type_line="Creature — Elf Druid",
                cmc=1,
                color_identity=["G"],
                rarity="common",
                legalities={"brawl": "legal", "standard": "legal"},
                oracle_text="{T}: Add {G}.",
            ),
            10007: _FakeCardInfo(
                "Forest",
                arena_id=10007,
                type_line="Basic Land — Forest",
                cmc=0,
                color_identity=["G"],
                rarity="common",
                legalities={"brawl": "legal", "standard": "legal"},
            ),
            10008: _FakeCardInfo(
                "Mountain",
                arena_id=10008,
                type_line="Basic Land — Mountain",
                cmc=0,
                color_identity=["R"],
                rarity="common",
                legalities={"brawl": "legal", "standard": "legal"},
            ),
            10009: _FakeCardInfo(
                "Shock",
                arena_id=10009,
                type_line="Instant",
                cmc=1,
                color_identity=["R"],
                rarity="common",
                legalities={"brawl": "legal", "standard": "legal"},
                oracle_text="Shock deals 2 damage to any target.",
            ),
            10010: _FakeCardInfo(
                "Monastery Swiftspear",
                arena_id=10010,
                type_line="Creature — Human Monk",
                cmc=1,
                color_identity=["R"],
                rarity="uncommon",
                legalities={"brawl": "legal", "standard": "legal"},
                oracle_text="Haste, prowess",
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


def test_deck_lineage_recording_and_win_rate_progression(tmp_path):
    lineage_path = tmp_path / "deck_lineage.json"

    # Unchanged or empty identity is ignored.
    assert deck_lineage.record_deck_revision("d1", "id-a", "id-a", path=lineage_path) == {}
    assert deck_lineage.record_deck_revision("", "id-a", "id-b", path=lineage_path) == {}
    assert deck_lineage.load_deck_lineage("d1", path=lineage_path) == []

    rev = deck_lineage.record_deck_revision(
        "d1",
        "id-old",
        "id-new",
        label="Gruul Brawl",
        changes_summary="Moved Minsc to 99; promoted Ruby",
        path=lineage_path,
    )
    assert rev["deck_id"] == "d1"
    assert rev["old_identity"] == "id-old"
    assert rev["new_identity"] == "id-new"

    loaded = deck_lineage.load_deck_lineage("d1", path=lineage_path)
    assert len(loaded) == 1
    assert loaded[0]["changes_summary"] == "Moved Minsc to 99; promoted Ruby"

    # 5W-8L (38%) before tuning, 11W-8L (58%) after tuning.
    records: list[MatchRecord] = []
    for i in range(13):
        records.append(
            MatchRecord(
                match_id=f"old-{i}",
                result="win" if i < 5 else "loss",
                deck_identity="id-old",
                deck_name="Gruul Brawl",
            )
        )
    # Interleave wins/losses for id-new ending with W, L, W, W, L
    new_results = ["win"] * 8 + ["loss"] * 6 + ["win", "loss", "win", "win", "loss"]
    for i, res in enumerate(new_results):
        records.append(
            MatchRecord(
                match_id=f"new-{i}",
                result=res,
                deck_identity="id-new",
                deck_name="Gruul Brawl",
            )
        )

    prog = deck_lineage.revision_win_rate_progression(
        "d1",
        "id-new",
        records,
        path=lineage_path,
    )
    assert prog["recent_form"] == ["W", "L", "W", "W", "L"]
    assert prog["before"]["wins"] == 5 and prog["before"]["losses"] == 8
    assert prog["after"]["wins"] == 11 and prog["after"]["losses"] == 8
    assert prog["summary_text"] == "Before tuning: 38% (5W-8L) \u2192 After tuning: 58% (11W-8L)"


def test_update_deck_with_lineage_and_refresh_updates_record_and_reanalyzes(tmp_path, monkeypatch):
    lineage_path = tmp_path / "deck_lineage.json"
    monkeypatch.setattr(deck_lineage, "DEFAULT_LINEAGE_PATH", lineage_path)

    rec = DeckRecord(
        deck_id="deck-1",
        name="Gruul Brawl",
        format="Brawl_Ladder",
        main=[(10002, 1), (10005, 1), (10007, 50), (10008, 47)],
        command_zone=[10001],
        source="bridge",
    )
    old_id = rec.identity()

    class _Bridge:
        client_runtime = "il2cpp-macos"

        def __init__(self, ok: bool) -> None:
            self.ok = ok
            self.calls: list[tuple[str, dict[str, Any]]] = []

        def draft_command(self, action: str, **kwargs: Any) -> dict[str, Any]:
            self.calls.append((action, kwargs))
            if self.ok:
                return {"ok": True, "submitted_type": "DeckUpdate", "deck_id": kwargs["deck_id"]}
            return {"ok": False, "error": "bridge rejected edit"}

    class _Adapter:
        def __init__(self) -> None:
            self.ops: list[dict[str, Any]] = []

        def emit_deck_op(self, payload: dict[str, Any]) -> None:
            self.ops.append(payload)

    new_piles = {
        "command_zone": [{"grp_id": 10002, "count": 1}],
        "main": [
            {"grp_id": 10001, "count": 1},
            {"grp_id": 10005, "count": 1},
            {"grp_id": 10007, "count": 50},
            {"grp_id": 10008, "count": 47},
        ],
        "sideboard": [],
        "companions": [],
    }

    # Failure control: does NOT mutate record, record lineage, clear playbook, or trigger analyze_deck_async.
    analyzed_fail: list[tuple[str, bool]] = []
    coach_fail = SimpleNamespace(
        _deck_library={"deck-1": rec},
        _deck_library_bridge=lambda: _Bridge(ok=False),
        _coach=SimpleNamespace(_deck_playbook=SimpleNamespace(identity=old_id)),
        analyze_deck_async=lambda did, refresh=False: analyzed_fail.append((did, refresh)),
    )
    adapter_fail = _Adapter()
    deck_workshop_ops.update_deck_with_lineage_and_refresh(
        coach_fail, adapter_fail, "deck-1", new_piles, changes_summary="Swap commander"
    )
    assert adapter_fail.ops[-1]["ok"] is False
    assert rec.identity() == old_id
    assert coach_fail._coach._deck_playbook is not None
    assert analyzed_fail == []
    assert deck_lineage.load_deck_lineage("deck-1", path=lineage_path) == []

    # Success path: updates record piles, writes lineage, clears stale playbook, triggers refresh analysis.
    analyzed_ok: list[tuple[str, bool]] = []
    coach_ok = SimpleNamespace(
        _deck_library={"deck-1": rec},
        _deck_library_bridge=lambda: _Bridge(ok=True),
        _coach=SimpleNamespace(_deck_playbook=SimpleNamespace(identity=old_id)),
        analyze_deck_async=lambda did, refresh=False: analyzed_ok.append((did, refresh)),
    )
    adapter_ok = _Adapter()
    deck_workshop_ops.update_deck_with_lineage_and_refresh(
        coach_ok, adapter_ok, "deck-1", new_piles, changes_summary="Swap Ruby to commander"
    )
    assert adapter_ok.ops[-1]["ok"] is True
    assert rec.command_zone == [10002]
    assert rec.identity() != old_id
    assert coach_ok._coach._deck_playbook is None
    assert analyzed_ok == [("deck-1", True)]
    entries = deck_lineage.load_deck_lineage("deck-1", path=lineage_path)
    assert len(entries) == 1
    assert entries[0]["old_identity"] == old_id
    assert entries[0]["new_identity"] == rec.identity()
    assert entries[0]["changes_summary"] == "Swap Ruby to commander"


def test_import_synced_deck_in_place_or_create_updates_in_place_without_cloning(tmp_path, monkeypatch):
    lineage_path = tmp_path / "deck_lineage.json"
    monkeypatch.setattr(deck_lineage, "DEFAULT_LINEAGE_PATH", lineage_path)

    from arenamcp import card_db, cloud_sync
    from arenamcp.desktop import deck_editor

    db = _FakeCardDB()
    monkeypatch.setattr(card_db, "get_card_database", lambda: db)
    monkeypatch.setattr(deck_editor, "_card_db", db)
    acks: list[tuple[str, str, dict[str, Any]]] = []
    monkeypatch.setattr(
        cloud_sync,
        "ack_arena_deck_sync",
        lambda web_id, status, **kw: acks.append((web_id, status, kw)) or {"ok": True},
    )

    class _LiveBridge:
        client_runtime = "il2cpp-macos"

        def __init__(self) -> None:
            self.actions: list[str] = []

        def draft_command(self, action: str, **kwargs: Any) -> dict[str, Any]:
            self.actions.append(action)
            if action == "get_decks":
                return {
                    "ok": True,
                    "decks": [
                        {
                            "deck_id": "arena-123",
                            "name": "Mono Red",
                            "format": "Standard",
                            "main": [{"grp_id": 10009, "count": 4}, {"grp_id": 10008, "count": 56}],
                        }
                    ],
                }
            if action == "get_collection":
                return {
                    "ok": True,
                    "cards": {10009: 4, 10008: 60, 10010: 2},
                    "wildcards": {"common": 5, "uncommon": 1, "rare": 0, "mythic": 0},
                }
            if action == "update_deck":
                return {"ok": True, "submitted_type": "DeckUpdate", "deck_id": kwargs["deck_id"]}
            raise AssertionError(f"Unexpected bridge action: {action}")

    bridge = _LiveBridge()
    rec = DeckRecord(
        deck_id="arena-123",
        name="Mono Red",
        format="Standard",
        main=[(10009, 4), (10008, 56)],
        source="bridge",
    )
    old_id = rec.identity()
    analyzed: list[tuple[str, bool]] = []
    fallback_imports: list[dict[str, Any]] = []
    coach = SimpleNamespace(
        _deck_library={"arena-123": rec},
        _deck_library_bridge=lambda: bridge,
        _coach=SimpleNamespace(_deck_playbook=SimpleNamespace(identity=old_id)),
        analyze_deck_async=lambda did, refresh=False: analyzed.append((did, refresh)),
        import_synced_deck_async=lambda d: fallback_imports.append(d),
    )

    class _Adapter:
        def __init__(self) -> None:
            self.ops: list[dict[str, Any]] = []

        def emit_deck_op(self, payload: dict[str, Any]) -> None:
            self.ops.append(payload)

    adapter = _Adapter()
    synced_deck = {
        "id": "web-99",
        "arena_deck_id": "arena-123",
        "name": "Mono Red",
        "format": "Standard",
        "main": [
            {"name": "Shock", "count": 4},
            {"name": "Monastery Swiftspear", "count": 4},
            {"name": "Mountain", "count": 52},
        ],
    }
    deck_workshop_ops.import_synced_deck_in_place_or_create(coach, adapter, synced_deck)

    assert "create_deck" not in bridge.actions
    assert "update_deck" in bridge.actions
    assert "craft" not in bridge.actions
    assert fallback_imports == []
    assert adapter.ops[-1]["ok"] is True
    assert adapter.ops[-1]["mode"] == "bridge_in_place"
    assert adapter.ops[-1]["updated_in_place"] is True
    assert adapter.ops[-1]["deck_id"] == "arena-123"
    assert adapter.ops[-1]["missing_count"] == 2  # 4 needed Swiftspears - 2 owned
    assert len(adapter.ops[-1]["craft_plan"]) == 1
    assert coach._coach._deck_playbook is None
    assert analyzed == [("arena-123", True)]
    assert acks and acks[-1][0] == "web-99" and acks[-1][1] == "synced"
    assert len(deck_lineage.load_deck_lineage("arena-123", path=lineage_path)) == 1

    # Control: when arena_deck_id is absent, delegates to coach.import_synced_deck_async.
    deck_workshop_ops.import_synced_deck_in_place_or_create(
        coach, adapter, {"id": "web-new", "name": "Brand New", "main": []}
    )
    assert len(fallback_imports) == 1
    assert fallback_imports[0]["id"] == "web-new"


def test_detect_arena_deck_screen_context_flags_minsc_and_allows_valid():
    db = _FakeCardDB()
    illegal_event = {
        "scene": "DeckEditor",
        "deck_id": "deck-minsc",
        "deck_name": "Minsc Gruul",
        "format": "Brawl_Ladder",
        "piles": {
            "command_zone": [{"grp_id": 10001, "count": 1}],
            "main": [
                {"grp_id": 10002, "count": 1},
                {"grp_id": 10005, "count": 1},
                {"grp_id": 10007, "count": 50},
                {"grp_id": 10008, "count": 47},
            ],
        },
    }
    ctx = deck_workshop_ops.detect_arena_deck_screen_context(illegal_event, card_db=db)
    assert ctx is not None
    assert ctx["legal"] is False
    assert ctx["status"] == "banned_commander"
    assert ctx["pill_label"] == "Banned Commander"
    assert ctx["format_key"] == "competitive_brawl"
    assert any("Minsc & Boo" in i["message"] for i in ctx["issues"])

    # Control 1: Legal Competitive Brawl deck (Ruby as commander, Minsc in 99) via library lookup
    legal_record = DeckRecord(
        deck_id="deck-ruby",
        name="Ruby Gruul",
        format="Brawl_Ladder",
        command_zone=[10002],
        main=[(10001, 1), (10005, 1), (10007, 50), (10008, 47)],
        source="bridge",
    )
    legal_event = {
        "module": "ConstructedDeckSelectController",
        "deck_id": "deck-ruby",
        "deck_name": "Ruby Gruul",
    }
    legal_ctx = deck_workshop_ops.detect_arena_deck_screen_context(
        legal_event, library={"deck-ruby": legal_record}, card_db=db
    )
    assert legal_ctx is not None
    assert legal_ctx["legal"] is True
    assert legal_ctx["status"] == "legal"
    assert legal_ctx["pill_label"] == "Legal"

    # Control 2: Non-deck screen returns None.
    assert deck_workshop_ops.detect_arena_deck_screen_context({"scene": "DuelScene"}, card_db=db) is None


def test_pipe_adapter_and_coach_session_round_trip(qapp, monkeypatch):
    pytest.importorskip("PySide6")
    from arenamcp import card_db
    from arenamcp.desktop.coach_session import CoachSession
    from arenamcp.pipe_adapter import PipeAdapter

    db = _FakeCardDB()
    monkeypatch.setattr(card_db, "get_card_database", lambda: db)

    adapter = PipeAdapter()
    emitted: list[dict[str, Any]] = []
    adapter._emit = emitted.append  # type: ignore[method-assign]
    adapter._coach = SimpleNamespace(_deck_library_bridge=lambda: None)

    session = CoachSession()
    sent_payloads: list[dict[str, Any]] = []
    session._process.send_payload = sent_payloads.append  # type: ignore[method-assign]

    brews: list[dict[str, Any]] = []
    screens: list[dict[str, Any]] = []
    pools: list[dict[str, Any]] = []
    ops: list[dict[str, Any]] = []
    session.deckBrewChanged.connect(brews.append)
    session.deckScreenContextChanged.connect(screens.append)
    session.limitedPoolDetected.connect(pools.append)
    session.deckOpResult.connect(ops.append)

    # 1. CoachSession outbound commands include expected shapes
    session.request_update_deck("d1", {"main": []}, changes_summary="Cut slow 5-drop")
    session.request_brew_deck(["Lightning Bolt"], format_name="standard", archetype_hint="burn")
    session.request_adapt_deck({"name": "Red", "main": []}, format_name="standard")
    session.request_apply_limited_deck([{"grp_id": 10009, "count": 40}], deck_name="Draft Burn")
    assert [p["cmd"] for p in sent_payloads] == [
        "update_deck",
        "brew_deck",
        "adapt_deck",
        "apply_limited_deck",
    ]
    assert sent_payloads[0]["changes_summary"] == "Cut slow 5-drop"

    # 2. PipeAdapter -> CoachSession round trip for brew_deck
    monkeypatch.setattr(
        "arenamcp.deck_brewery.brew_deck",
        lambda seeds, **kw: {
            "ok": True,
            "name": "Bolt Brew",
            "format_key": kw["format_name"],
            "seed_cards": list(seeds),
            "export_text": "About\nName Bolt Brew\n\nDeck\n4 Shock",
        },
    )
    adapter._dispatch({"cmd": "brew_deck", "seed_cards": ["Shock"], "format_name": "standard"})
    deadline = time.monotonic() + 2.0
    while not any(e.get("type") == "deck_brew" for e in emitted) and time.monotonic() < deadline:
        time.sleep(0.02)
    brew_ev = next(e for e in emitted if e.get("type") == "deck_brew")
    session._handle_process_event(brew_ev)
    assert brews and brews[-1]["ok"] is True and brews[-1]["name"] == "Bolt Brew"

    # 3. limited_deck_preview also emits limited_pool_detected
    adapter.limited_deck_preview(
        {"event": "PremierDraft_FDN", "pool_size": 42, "options": [{"label": "UR Spells"}]}
    )
    pool_ev = next(e for e in emitted if e.get("type") == "limited_pool_detected")
    session._handle_process_event(pool_ev)
    assert pools and pools[-1]["event"] == "PremierDraft_FDN"
    assert pools[-1]["pool_size"] == 42 and pools[-1]["option_count"] == 1

    # 4. emit_deck_screen_context -> deckScreenContextChanged
    adapter.emit_deck_screen_context({"deck_id": "d1", "legal": False, "pill_label": "Banned Commander"})
    ctx_ev = next(e for e in emitted if e.get("type") == "deck_screen_context")
    session._handle_process_event(ctx_ev)
    assert screens and screens[-1]["pill_label"] == "Banned Commander"

    # 5. apply_limited_deck offline emits checklist + named Arena export fallback
    emitted.clear()
    adapter._dispatch(
        {
            "cmd": "apply_limited_deck",
            "main_deck": [{"grp_id": 10009, "count": 23}, {"grp_id": 10008, "count": 17}],
            "deck_name": "FDN Red",
        }
    )
    deadline = time.monotonic() + 2.0
    while not any(e.get("type") == "deck_op" for e in emitted) and time.monotonic() < deadline:
        time.sleep(0.02)
    op_ev = next(e for e in emitted if e.get("type") == "deck_op")
    session._handle_process_event(op_ev)
    assert ops and ops[-1]["ok"] is True
    assert ops[-1]["submitted_type"] == "LimitedDeckApply"
    assert ops[-1]["mode"] == "checklist"
    assert ops[-1]["export_text"].startswith("About\nName FDN Red\n\nDeck\n")

    # 6. adapt_deck round trip -> deck_brew (mode="adapt") -> deckBrewChanged
    emitted.clear()
    monkeypatch.setattr(
        "arenamcp.deck_brewery.adapt_netdeck_to_collection",
        lambda deck, **kw: {
            "ok": True,
            "name": f"{deck.get('name', 'Deck')} (Adapted)",
            "swaps": [{"cut_card": "Shock", "add_card": "Lightning Bolt"}],
        },
    )
    adapter._dispatch({"cmd": "adapt_deck", "deck": {"name": "Burn", "main": []}, "format_name": "standard"})
    deadline = time.monotonic() + 2.0
    while not any(e.get("type") == "deck_brew" for e in emitted) and time.monotonic() < deadline:
        time.sleep(0.02)
    adapt_ev = next(e for e in emitted if e.get("type") == "deck_brew")
    session._handle_process_event(adapt_ev)
    assert brews[-1]["ok"] is True
    assert brews[-1]["mode"] == "adapt"
    assert brews[-1]["name"] == "Burn (Adapted)"

    # 7. apply_limited_deck with live bridge -> set_limited_deck -> LimitedDeckApply
    emitted.clear()
    limited_calls: list[tuple[str, dict[str, Any]]] = []

    class _LimitedBridge:
        def draft_command(self, action: str, **kwargs: Any) -> dict[str, Any]:
            limited_calls.append((action, kwargs))
            return {"ok": True, "main_deck": kwargs["main_deck"], "mismatched": {}}

    adapter._coach = SimpleNamespace(_deck_library_bridge=lambda: _LimitedBridge())
    adapter._dispatch(
        {
            "cmd": "apply_limited_deck",
            "main_deck": [{"grp_id": 10009, "count": 23}, {"grp_id": 10008, "count": 17}],
            "deck_name": "FDN Red",
        }
    )
    deadline = time.monotonic() + 2.0
    while not any(e.get("type") == "deck_op" for e in emitted) and time.monotonic() < deadline:
        time.sleep(0.02)
    live_op = next(e for e in emitted if e.get("type") == "deck_op")
    session._handle_process_event(live_op)
    assert limited_calls and limited_calls[0][0] == "set_limited_deck"
    assert ops[-1]["ok"] is True
    assert ops[-1]["submitted_type"] == "LimitedDeckApply"
    assert ops[-1]["mode"] == "bridge"

    session.shutdown()


def test_compute_piles_identity_matches_deck_record():
    rec = DeckRecord(
        deck_id="d-id",
        name="Gruul",
        format="Brawl_Ladder",
        command_zone=[10002],
        main=[(10001, 1), (10005, 1), (10007, 50), (10008, 47)],
    )
    piles = {
        "command_zone": [{"grp_id": 10002, "count": 1}],
        "main": [
            {"grp_id": 10001, "count": 1},
            {"grp_id": 10005, "count": 1},
            {"grp_id": 10007, "count": 50},
            {"grp_id": 10008, "count": 47},
        ],
    }
    assert deck_workshop_ops.compute_piles_identity(piles) == rec.identity()
    assert deck_workshop_ops.compute_piles_identity({"main": []}) == ""


def test_pipe_adapter_emits_and_clears_live_deck_screen_context(monkeypatch):
    from arenamcp.pipe_adapter import PipeAdapter

    db = _FakeCardDB()
    adapter = PipeAdapter()
    emitted: list[dict[str, Any]] = []
    adapter._emit = emitted.append  # type: ignore[method-assign]
    adapter._coach = SimpleNamespace(_deck_library={}, _card_db=db, settings={}, _muted=True)
    # Stub heavy commentary / library inspection dependencies so emit_game_state focuses on screen context.
    monkeypatch.setattr(
        "arenamcp.commentary.private_outs.player_library_facts", lambda *_a, **_kw: (None, None)
    )
    monkeypatch.setattr("arenamcp.synergy_tracker.player_synergy_facts", lambda *_a, **_kw: None)

    deck_snapshot = {
        "scene": "DeckEditor",
        "deck_id": "deck-minsc",
        "deck_name": "Minsc & Boo",
        "format": "Brawl_Ladder",
        "piles": {
            "command_zone": [{"grp_id": 10001, "count": 1}],
            "main": [
                {"grp_id": 10002, "count": 1},
                {"grp_id": 10005, "count": 1},
                {"grp_id": 10007, "count": 50},
                {"grp_id": 10008, "count": 47},
            ],
        },
    }

    adapter.emit_game_state(deck_snapshot)
    ctx_events = [e for e in emitted if e.get("type") == "deck_screen_context"]
    assert len(ctx_events) == 1
    assert ctx_events[0]["pill_label"] == "Banned Commander"

    # Identical deck-screen snapshot must be deduplicated.
    adapter.emit_game_state(deck_snapshot)
    assert len([e for e in emitted if e.get("type") == "deck_screen_context"]) == 1

    # Entering a live match clears the deck-screen context banner.
    adapter.emit_game_state({"turn": {"turn_number": 1}})
    ctx_events = [e for e in emitted if e.get("type") == "deck_screen_context"]
    assert len(ctx_events) == 2
    assert ctx_events[-1] == {"type": "deck_screen_context"}
