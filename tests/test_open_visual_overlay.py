"""End-to-end regression tests for MTGA Coach Open Visual Coaching Overlay.

Covers:
- Draft grid overlay (immediate 17Lands A+..F grades + GIH WR, Coach #1/#2 pick
  updates, PickTwo dual rings, graded draft commentary, clear on leave)
- Match Board Callout Strip + hand-slot indicators (manual advice & Q&A,
  auto-clear on turn/phase/decision advance or match end)
- Post-Draft & Sealed Deckbuilder Add/Cut Checklist & basic land delta bar
  (live DeckSubmit updates until 40/40 Ready, clear on leave)
- Cross-platform window tracking (multi-account "MTGA - ", self-PID & third-party
  exclusion, macOS windowed title-bar inset vs fullscreen) and OS click-through
  with strict cocoa QPA guard
- Persistent overlay settings, MainWindow View menu & F8/Ctrl+Shift+O hotkeys,
  and SettingsDialog Save/Cancel semantics
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import time
import types
import zipfile
from pathlib import Path
from typing import Any

import pytest

from arenamcp.card_db import CardInfo
from arenamcp.draftstats import DraftStats
from arenamcp.llm_backend import LLMBackend
from arenamcp.open_coach import OpenCoachSession
from arenamcp.settings import (
    SettingsManager,
    clamp_overlay_opacity,
    normalize_overlay_draft_detail,
    normalize_overlay_grid_custom_rect,
    normalize_overlay_grid_layout,
    reset_settings,
)

PySide6 = pytest.importorskip("PySide6")
from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtGui import QColor  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from arenamcp.desktop import window_tracking as wt  # noqa: E402
from arenamcp.desktop.main_window import MainWindow  # noqa: E402
from arenamcp.desktop.settings_dialog import SettingsDialog  # noqa: E402
from arenamcp.desktop.visual_overlay import VisualOverlayWindow  # noqa: E402


def _qapp() -> QApplication:
    return QApplication.instance() or QApplication([])


def _count_non_bg_pixels(image, bg: QColor) -> int:
    bg_rgb = bg.rgb()
    changed = 0
    for y in range(0, image.height(), 4):
        for x in range(0, image.width(), 4):
            if image.pixel(x, y) != bg_rgb:
                changed += 1
    return changed


class _StaticLLM(LLMBackend):
    def __init__(self, response: str) -> None:
        super().__init__(base_url="http://localhost:11434/v1", model="qwen3:8b")
        self._response = response

    def complete(self, *args: Any, **kwargs: Any) -> str:
        return self._response


class _DictCardDB:
    def __init__(self, cards: dict[int, CardInfo]) -> None:
        self._cards = cards

    def get_card_by_arena_id(self, grp_id: int) -> CardInfo | None:
        return self._cards.get(grp_id)

    def get_ability_text(self, grp_id: int) -> str:
        return ""


class _DictDraftStats:
    def __init__(self, stats_by_name: dict[str, DraftStats], pairs: dict[str, Any] | None = None) -> None:
        self._stats = stats_by_name
        self._pairs = pairs or {}

    def get_draft_rating(self, name: str, set_code: str) -> DraftStats | None:
        return self._stats.get(name)

    def get_color_pair_stats(self, set_code: str) -> dict[str, Any] | None:
        return self._pairs or None


# ---------------------------------------------------------------------------
# 1. Open Draft Grid Overlay + Graded Commentary
# ---------------------------------------------------------------------------


def test_open_draft_overlay_emits_instant_grid_then_pick_and_cites_grade(monkeypatch, tmp_path: Path) -> None:
    sm = SettingsManager(tmp_path / "settings.json")
    sm.set("overlay_grid_layout", "deck_right")
    monkeypatch.setattr("arenamcp.open_coach.get_settings", lambda: sm)

    cards = {
        7001: CardInfo(
            name="Cha'DIch Investigator",
            type_line="Creature — Alien Detective",
            mana_cost="{1}{B}{R}",
            oracle_text="Menace. When Cha'DIch Investigator enters, draw a card.",
            colors=["B", "R"],
        ),
        7002: CardInfo(
            name="Planetary Patrol",
            type_line="Creature — Human Soldier",
            mana_cost="{2}{W}",
            oracle_text="Vigilance",
            colors=["W"],
        ),
        7003: CardInfo(
            name="Rusty Relic",
            type_line="Artifact",
            mana_cost="{3}",
            oracle_text="{T}: Add {C}.",
            colors=[],
        ),
    }
    stats = {
        "Cha'DIch Investigator": DraftStats(
            name="Cha'DIch Investigator",
            set_code="TRK",
            gih_wr=0.585,
            alsa=3.2,
            iwd=0.048,
            games_in_hand=9000,
            grade="B+",
            z_score=1.0,
        ),
        "Planetary Patrol": DraftStats(
            name="Planetary Patrol",
            set_code="TRK",
            gih_wr=0.556,
            alsa=5.4,
            iwd=0.012,
            games_in_hand=8000,
            grade="B-",
            z_score=0.25,
        ),
        "Rusty Relic": DraftStats(
            name="Rusty Relic",
            set_code="TRK",
            gih_wr=0.491,
            alsa=10.5,
            iwd=-0.031,
            games_in_hand=4000,
            grade="D",
            z_score=-1.6,
        ),
    }

    monkeypatch.setattr("arenamcp.card_lookup.get_card_database", lambda: _DictCardDB(cards))

    advice_seen: list[str] = []
    frames_seen: list[dict[str, Any]] = []
    llm_saw_initial_frame: list[bool] = []

    class _CheckingBackend(_StaticLLM):
        def complete(self, *args: Any, **kwargs: Any) -> str:
            # Verify instant grid frame was already emitted BEFORE LLM responds
            llm_saw_initial_frame.append(
                len(frames_seen) >= 1
                and frames_seen[-1]["mode"] == "draft"
                and frames_seen[-1]["geometry_source"] == "grid"
            )
            return json.dumps(
                {
                    "picks": [{"grp_id": 7001, "reason": "Strong Rakdos threat with card draw."}],
                    "plan": "Draft aggressive BR Rakdos.",
                    "lane": "BR",
                    "needs": ["2-drops"],
                    "alternative": {"grp_id": 7002, "reason": "Off-color white creature."},
                }
            )

    session = OpenCoachSession(
        on_advice=advice_seen.append,
        on_overlay=frames_seen.append,
        backend=_CheckingBackend(""),
    )
    session._draft_stats_cache = _DictDraftStats(stats)

    spoken = session._advise_draft_pack(
        {
            "event_name": "QuickDraft_TRK_20261209",
            "set_code": "TRK",
            "pack_number": 1,
            "pick_number": 2,
            "picks_per_pack": 1,
            "cards_in_pack": [7003, 7001, 7002],  # intentionally unsorted to verify Arena pack slot order
            "picked_cards": [],
        }
    )

    assert llm_saw_initial_frame == [True]
    assert len(frames_seen) >= 2

    initial_frame = frames_seen[0]
    assert initial_frame["mode"] == "draft"
    assert initial_frame["geometry_source"] == "grid"
    assert [b["grp_id"] for b in initial_frame["draft_badges"]] == [7003, 7001, 7002]
    assert all(b["rect"] is not None for b in initial_frame["draft_badges"])

    final_frame = frames_seen[-1]
    assert final_frame["mode"] == "draft"
    assert final_frame["geometry_source"] == "grid"
    by_gid = {b["grp_id"]: b for b in final_frame["draft_badges"]}
    assert by_gid[7001]["grade"] == "B+"
    assert by_gid[7001]["gih_wr"] == pytest.approx(0.585)
    assert by_gid[7001]["is_recommended"] is True
    assert by_gid[7001]["rank"] == 1
    assert by_gid[7001]["pick_badge"] == "BEST PICK"
    assert by_gid[7002]["rank"] == 2
    assert by_gid[7003]["grade"] == "D"
    assert "Cha'DIch Investigator" in final_frame["banner"]["title"]
    assert "B+" in final_frame["banner"]["title"]

    # Commentary cites actual grade & GIH WR instead of generic 17Lands phrasing
    assert "B+" in spoken
    assert "58.5%" in spoken
    assert "on 17Lands data" not in spoken
    assert advice_seen == [spoken]

    # PickTwoDraft dual rings
    frames_seen.clear()
    session._advise_draft_pack(
        {
            "event_name": "PickTwoDraft_TRK_20261209",
            "set_code": "TRK",
            "pack_number": 1,
            "pick_number": 1,
            "picks_per_pack": 2,
            "cards_in_pack": [7001, 7002, 7003],
            "picked_cards": [],
        }
    )
    pick_two_frame = frames_seen[-1]
    rec_badges = [b for b in pick_two_frame["draft_badges"] if b["is_recommended"]]
    assert len(rec_badges) == 2
    assert {b["pick_badge"] for b in rec_badges} == {"PICK #1", "PICK #2"}

    # Leaving draft clears overlay
    session._was_draft_active = True
    session.draft_state.is_active = False
    session.draft_state.cards_in_pack = []
    session._maybe_handle_draft_updates()
    assert frames_seen[-1]["mode"] == "none"


def test_visual_overlay_renders_draft_match_and_deckbuild_offscreen(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    _qapp()
    sm = SettingsManager(tmp_path / "settings.json")
    win = VisualOverlayWindow(settings=sm)
    bg = QColor.fromRgb(18, 22, 28, 255)

    # Draft compact & detailed + 3x5 vs 2x7 live reflow
    draft_frame = {
        "mode": "draft",
        "seq": 1,
        "geometry_source": "grid",
        "banner": {
            "title": "TRK P1P2 · Best: Bolt (A · 62.1%)",
            "subtitle": "BR · Alt: Bear (C+)",
            "accent": "gold",
        },
        "draft_badges": [
            {
                "grp_id": 1,
                "slot_index": 0,
                "name": "Bolt",
                "grade": "A",
                "gih_wr": 0.621,
                "alsa": 2.1,
                "iwd": 0.06,
                "role_tag": "Removal",
                "rank": 1,
                "is_recommended": True,
                "pick_badge": "BEST PICK",
                "lane_fit": "on_color",
                "rect": {"nx": 0.15, "ny": 0.20, "nw": 0.10, "nh": 0.20},
            },
            {
                "grp_id": 2,
                "slot_index": 1,
                "name": "Bear",
                "grade": "C+",
                "gih_wr": 0.545,
                "alsa": 6.4,
                "iwd": 0.01,
                "role_tag": "Curve",
                "rank": 2,
                "is_recommended": False,
                "pick_badge": "#2",
                "lane_fit": "off_color",
                "rect": {"nx": 0.27, "ny": 0.20, "nw": 0.10, "nh": 0.20},
            },
        ],
    }
    win.set_frame(draft_frame)
    img_right = win.render_to_image(1280, 720, background_color=bg)
    assert _count_non_bg_pixels(img_right, bg) > 200

    sm.set("overlay_draft_detail", "detailed")
    sm.set("overlay_grid_layout", "deck_bottom")
    win.reload_settings()
    img_bottom = win.render_to_image(1280, 720, background_color=bg)
    assert _count_non_bg_pixels(img_bottom, bg) > 200
    assert img_bottom != img_right

    # Match Callout Strip + hand-slot indicator bar
    match_frame = {
        "mode": "match",
        "seq": 2,
        "geometry_source": "callout",
        "match_callouts": [
            {"kind": "cast", "card": "Lightning Strike", "target": "Sheoldred", "detail": "3 dmg"}
        ],
        "match_highlights": [
            {
                "instance_id": 101,
                "grp_id": 1001,
                "name": "Lightning Strike",
                "zone": "Hand",
                "role": "play",
                "label": "CAST",
                "source": "coach",
                "hand_index": 1,
                "hand_total": 4,
                "rect": None,
            }
        ],
        "match_arrows": [],
    }
    win.set_frame(match_frame)
    img_match = win.render_to_image(1280, 720, background_color=bg)
    assert _count_non_bg_pixels(img_match, bg) > 150

    # Deckbuilder Add/Cut Checklist & basic land bar
    deck_frame = {
        "mode": "deckbuild",
        "seq": 3,
        "geometry_source": "callout",
        "deckbuild_badges": [
            {
                "grp_id": 7001,
                "name": "Cha'DIch Investigator",
                "action": "add",
                "delta": 1,
                "zone": "sideboard",
                "grade": "B+",
                "gih_wr": 0.585,
                "reason": "",
                "rect": None,
            },
            {
                "grp_id": 7003,
                "name": "Rusty Relic",
                "action": "cut",
                "delta": -1,
                "zone": "main_deck",
                "grade": "D",
                "gih_wr": 0.491,
                "reason": "off-color",
                "rect": None,
            },
        ],
        "deckbuild_summary": {
            "event": "QuickDraft_TRK",
            "archetype": "BR Rakdos",
            "current_total": 37,
            "target_total": 40,
            "to_add": 4,
            "to_cut": 1,
            "land_deltas": [
                {"name": "Mountain", "current": 7, "target": 9},
                {"name": "Swamp", "current": 8, "target": 8},
            ],
            "selected_option": 0,
            "option_labels": ["Recommended: BR (17 basics)"],
        },
    }
    win.set_frame(deck_frame)
    img_deck = win.render_to_image(1280, 720, background_color=bg)
    assert _count_non_bg_pixels(img_deck, bg) > 250
    win.close()


# ---------------------------------------------------------------------------
# 2. Open Match Callout Strip + Hand-Slot Markers + Auto-Clear
# ---------------------------------------------------------------------------


def _gre_turn_chunk(turn_number: int, phase: str, *, pending_decision: bool = False) -> str:
    messages: list[dict[str, Any]] = [
        {
            "type": "GREMessageType_GameStateMessage",
            "systemSeatIds": [1],
            "gameStateMessage": {
                "gameStateId": turn_number * 10,
                "players": [
                    {"systemSeatNumber": 1, "lifeTotal": 18},
                    {"systemSeatNumber": 2, "lifeTotal": 14},
                ],
                "turnInfo": {
                    "turnNumber": turn_number,
                    "activePlayer": 1,
                    "priorityPlayer": 1,
                    "phase": phase,
                },
                "zones": [
                    {
                        "zoneId": 10,
                        "type": "ZoneType_Hand",
                        "ownerSeatId": 1,
                        "objectInstanceIds": [101, 102],
                    },
                    {"zoneId": 20, "type": "ZoneType_Battlefield", "objectInstanceIds": [201]},
                ],
                "gameObjects": [
                    {"instanceId": 101, "grpId": 1001, "ownerSeatId": 1, "controllerSeatId": 1, "zoneId": 10},
                    {"instanceId": 102, "grpId": 1002, "ownerSeatId": 1, "controllerSeatId": 1, "zoneId": 10},
                    {
                        "instanceId": 201,
                        "grpId": 1003,
                        "ownerSeatId": 2,
                        "controllerSeatId": 2,
                        "zoneId": 20,
                        "power": {"value": 4},
                        "toughness": {"value": 5},
                    },
                ],
            },
        }
    ]
    if pending_decision:
        messages.append(
            {
                "type": "GREMessageType_ActionsAvailableReq",
                "systemSeatIds": [1],
                "actionsAvailableReq": {"actions": []},
            }
        )
    return (
        "[UnityCrossThreadLogger]GreToClientEvent\n"
        + json.dumps({"greToClientEvent": {"greToClientMessages": messages}})
        + "\n"
    )


def test_open_match_overlay_callouts_hand_slots_and_auto_clear(monkeypatch) -> None:
    cards = {
        1001: CardInfo(
            name="Mountain", type_line="Basic Land — Mountain", mana_cost="", oracle_text="{T}: Add {R}."
        ),
        1002: CardInfo(
            name="Lightning Strike",
            type_line="Instant",
            mana_cost="{1}{R}",
            oracle_text="Lightning Strike deals 3 damage to any target.",
        ),
        1003: CardInfo(
            name="Sheoldred, the Apocalypse",
            type_line="Legendary Creature — Phyrexian Praetor",
            mana_cost="{2}{B}{B}",
            oracle_text="Deathtouch",
        ),
    }
    monkeypatch.setattr("arenamcp.card_lookup.get_card_database", lambda: _DictCardDB(cards))

    frames: list[dict[str, Any]] = []
    session = OpenCoachSession(
        on_overlay=frames.append,
        backend=_StaticLLM("Cast Lightning Strike targeting Sheoldred, the Apocalypse."),
    )
    monkeypatch.setattr(session.trigger_detector, "check_triggers", lambda *_a, **_kw: [])
    monkeypatch.setattr(
        session.coach,
        "get_advice",
        lambda *args, **kwargs: "Cast Lightning Strike targeting Sheoldred, the Apocalypse.",
    )

    room_chunk = (
        "[UnityCrossThreadLogger]MatchGameRoomStateChangedEvent\n"
        + json.dumps(
            {
                "matchGameRoomStateChangedEvent": {
                    "gameRoomInfo": {
                        "gameRoomConfig": {
                            "matchId": "match-overlay-1",
                            "reservedPlayers": [
                                {"systemSeatId": 1, "playerName": "You"},
                                {"systemSeatId": 2, "playerName": "Opp"},
                            ],
                        }
                    }
                }
            }
        )
        + "\n"
    )
    session._on_log_chunk(room_chunk + _gre_turn_chunk(3, "Phase_Main1"))

    # Manual advice emits match overlay with callout + hand_index/hand_total
    session.request_advice(force=True)
    match_frames = [f for f in frames if f["mode"] == "match"]
    assert len(match_frames) == 1
    mf = match_frames[0]
    assert mf["geometry_source"] == "callout"
    assert any(c["card"] == "Lightning Strike" for c in mf["match_callouts"])
    hl_strike = next(h for h in mf["match_highlights"] if h["name"] == "Lightning Strike")
    assert hl_strike["source"] == "coach"
    assert hl_strike["hand_index"] == 1
    assert hl_strike["hand_total"] == 2

    # Advancing phase automatically clears match overlay
    session._on_log_chunk(_gre_turn_chunk(3, "Phase_Combat"))
    assert frames[-1]["mode"] == "none"

    # Interactive Q&A also emits match callouts, and match completion clears it
    session.ask_question("Should I play Mountain?")
    assert frames[-1]["mode"] == "match"
    end_chunk = (
        "[UnityCrossThreadLogger]MatchGameRoomStateChangedEvent\n"
        + json.dumps(
            {
                "matchGameRoomStateChangedEvent": {
                    "gameRoomInfo": {
                        "stateType": "MatchGameRoomStateType_MatchCompleted",
                        "gameRoomConfig": {"matchId": "match-overlay-1"},
                    }
                }
            }
        )
        + "\n"
    )
    session._on_log_chunk(end_chunk)
    assert frames[-1]["mode"] == "none"


# ---------------------------------------------------------------------------
# 3. Open Post-Draft & Sealed Deckbuilder Overlay + Live DeckSubmit Updates
# ---------------------------------------------------------------------------


def _build_synthetic_limited_pool() -> tuple[dict[int, CardInfo], list[int]]:
    cards: dict[int, CardInfo] = {
        9901: CardInfo(
            name="Mountain", type_line="Basic Land — Mountain", mana_cost="", oracle_text="{T}: Add {R}."
        ),
        9902: CardInfo(
            name="Swamp", type_line="Basic Land — Swamp", mana_cost="", oracle_text="{T}: Add {B}."
        ),
        9903: CardInfo(
            name="Island", type_line="Basic Land — Island", mana_cost="", oracle_text="{T}: Add {U}."
        ),
    }
    pool_ids: list[int] = []
    # 13 Red creatures/spells + 12 Black creatures/spells + 8 off-color Blue cards = 33 nonbasic pool
    for i in range(13):
        gid = 8000 + i
        cards[gid] = CardInfo(
            name=f"Red Raider {i + 1}",
            type_line="Creature — Goblin" if i < 10 else "Instant",
            mana_cost="{1}{R}" if i < 6 else "{2}{R}",
            oracle_text="Haste" if i < 10 else "Deal 3 damage to target creature.",
            colors=["R"],
        )
        pool_ids.append(gid)
    for i in range(12):
        gid = 8100 + i
        cards[gid] = CardInfo(
            name=f"Black Stalker {i + 1}",
            type_line="Creature — Rogue" if i < 9 else "Instant",
            mana_cost="{1}{B}" if i < 5 else "{2}{B}",
            oracle_text="Menace" if i < 9 else "Destroy target creature.",
            colors=["B"],
        )
        pool_ids.append(gid)
    for i in range(8):
        gid = 8200 + i
        cards[gid] = CardInfo(
            name=f"Offcolor Crab {i + 1}",
            type_line="Creature — Crab",
            mana_cost="{3}{U}",
            oracle_text="Defender",
            colors=["U"],
        )
        pool_ids.append(gid)
    return cards, pool_ids


def test_open_deckbuilder_overlay_post_draft_live_decksubmit_and_clear(monkeypatch) -> None:
    cards, pool_ids = _build_synthetic_limited_pool()
    monkeypatch.setattr("arenamcp.card_lookup.get_card_database", lambda: _DictCardDB(cards))

    frames: list[dict[str, Any]] = []
    session = OpenCoachSession(
        on_overlay=frames.append,
        backend=_StaticLLM("[BACKEND ERROR] offline"),
    )
    session._draft_stats_cache = _DictDraftStats({})
    session.draft_state.is_building = True

    # Start with partial deck: first 10 recommended + 1 off-color card + 6 Mountain + 1 Island
    session.draft_state.editor_main_deck = {8000: 1, 8001: 1, 8200: 1, 9901: 6, 9903: 1}
    session._advise_limited_build(pool_ids, "TRK", "QuickDraft_TRK_20261209")

    deck_frames = [f for f in frames if f["mode"] == "deckbuild"]
    assert len(deck_frames) == 1
    first = deck_frames[0]
    assert first["geometry_source"] == "callout"
    summary = first["deckbuild_summary"]
    assert summary["current_total"] == 10
    assert summary["target_total"] == 40
    assert summary["to_add"] > 0
    assert summary["to_cut"] >= 2  # off-color Blue card + Island
    actions = {b["action"] for b in first["deckbuild_badges"]}
    assert {"add", "cut"} <= actions

    # Now send a live DeckSubmit matching the exact recommended 40-card build
    rec_state = session._active_limited_build
    assert rec_state is not None
    basic_gid_by_color = {"R": 9901, "B": 9902, "U": 9903}
    full_main: list[dict[str, int]] = [
        {"cardId": gid, "quantity": cnt} for gid, cnt in rec_state["recommended_main"].items()
    ]
    for col, cnt in rec_state["recommended_lands"].items():
        gid = basic_gid_by_color.get(col)
        if gid and cnt > 0:
            full_main.append({"cardId": gid, "quantity": cnt})

    submit_chunk = (
        "[UnityCrossThreadLogger]DeckSubmit\n"
        + json.dumps({"Deck": {"MainDeck": full_main, "Sideboard": []}})
        + "\n"
    )
    session._on_log_chunk(submit_chunk)

    updated = frames[-1]
    assert updated["mode"] == "deckbuild"
    assert updated["deckbuild_summary"]["current_total"] == 40
    assert updated["deckbuild_summary"]["to_add"] == 0
    assert updated["deckbuild_summary"]["to_cut"] == 0
    assert "Ready" in updated["banner"]["title"]

    # Leaving deckbuilding clears the deckbuild overlay
    session.draft_state.is_building = False
    session._was_deckbuilding = True
    session._maybe_handle_draft_updates()
    assert frames[-1]["mode"] == "none"


def test_open_sealed_pool_emits_deckbuilder_overlay(monkeypatch) -> None:
    cards, pool_ids = _build_synthetic_limited_pool()
    monkeypatch.setattr("arenamcp.card_lookup.get_card_database", lambda: _DictCardDB(cards))

    frames: list[dict[str, Any]] = []
    advice: list[str] = []
    session = OpenCoachSession(
        on_advice=advice.append,
        on_overlay=frames.append,
        backend=_StaticLLM("[BACKEND ERROR] offline"),
    )
    session._draft_stats_cache = _DictDraftStats({})
    session.draft_state.is_sealed = True

    spoken = session._advise_sealed_pool(pool_ids, "TRK", "Sealed_TRK_20261209")
    assert spoken
    assert any(a.startswith("Sealed pool:") for a in advice)
    assert frames[-1]["mode"] == "deckbuild"
    assert frames[-1]["geometry_source"] == "callout"
    assert frames[-1]["deckbuild_summary"]["target_total"] == 40


# ---------------------------------------------------------------------------
# 4. Window Tracking, OS Click-Through (Cocoa Guard), Auto-Hide & Timer
# ---------------------------------------------------------------------------


def test_window_tracking_multi_account_exclusions_and_cocoa_guard(monkeypatch) -> None:
    wt.clear_cache()
    own_pid = os.getpid()

    # Exact match beats prefix; self-PID, MTGA Coach, and MTGA_Draft_Tool are rejected
    assert wt._match_window_priority("MTGA") == 2
    assert wt._match_window_priority("MTGA - Account 2") == 1
    assert wt._match_window_priority("MTGA · Account 1") == 1
    assert wt._match_window_priority("MTGA – Account 2") == 1
    assert wt._match_window_priority("MTGA — Alt") == 1
    assert wt._match_window_priority("MTGA Coach Open") == 0
    assert wt._match_window_priority("MTGA · Coach") == 0
    assert wt._match_window_priority("MTGA_Draft_Tool") == 0

    fake_windows = [
        {
            "kCGWindowOwnerPID": own_pid,
            "kCGWindowLayer": 0,
            "kCGWindowOwnerName": "MTGA",
            "kCGWindowName": "MTGA",
            "kCGWindowBounds": {"X": 0, "Y": 0, "Width": 1200, "Height": 800},
        },
        {
            "kCGWindowOwnerPID": own_pid + 5,
            "kCGWindowLayer": 0,
            "kCGWindowAlpha": 0.0,
            "kCGWindowOwnerName": "MTGA",
            "kCGWindowName": "",
            "kCGWindowBounds": {"X": 0, "Y": 0, "Width": 1600, "Height": 928},
        },
        {
            "kCGWindowOwnerPID": own_pid + 10,
            "kCGWindowLayer": 0,
            "kCGWindowOwnerName": "MTGA_Draft_Tool",
            "kCGWindowName": "MTGA_Draft_Tool",
            "kCGWindowBounds": {"X": 10, "Y": 10, "Width": 900, "Height": 700},
        },
        {
            "kCGWindowOwnerPID": own_pid + 20,
            "kCGWindowLayer": 0,
            "kCGWindowAlpha": 1.0,
            "kCGWindowOwnerName": "MTGA · Account 1",
            "kCGWindowName": "MTGA · Account 1",
            "kCGWindowBounds": {"X": 100.4, "Y": 49.6, "Width": 1600.0, "Height": 928.0},
        },
    ]

    class _FakeQuartz:
        kCGWindowListOptionOnScreenOnly = 1
        kCGNullWindowID = 0

        @staticmethod
        def CGWindowListCopyWindowInfo(_opt: int, _wid: int) -> list[dict[str, Any]]:
            return fake_windows

        @staticmethod
        def CGMainDisplayID() -> int:
            return 1

        @staticmethod
        def CGDisplayBounds(_disp: int) -> Any:
            return types.SimpleNamespace(
                origin=types.SimpleNamespace(x=0, y=0),
                size=types.SimpleNamespace(width=2560, height=1440),
            )

    monkeypatch.setattr(wt, "_platform", lambda: "darwin")
    monkeypatch.setattr(wt, "_load_quartz", lambda: _FakeQuartz)

    assert wt.get_mtga_window_rect() == (100, 50, 1600, 928)
    # Windowed mode subtracts 28 pt titlebar
    assert wt.get_mtga_client_rect() == (100, 78, 1600, 900)

    # Fullscreen display-bounds match keeps full rect with zero inset
    wt.clear_cache()
    fake_windows[-1]["kCGWindowBounds"] = {"X": 0, "Y": 0, "Width": 2560, "Height": 1440}
    assert wt.get_mtga_client_rect() == (0, 0, 2560, 1440)

    # HiDPI physical-to-logical conversion scales Win32/Linux physical px by DPR, leaves macOS intact
    fake_screen = types.SimpleNamespace(
        geometry=lambda: types.SimpleNamespace(
            x=lambda: 0, y=lambda: 0, width=lambda: 1920, height=lambda: 1080
        ),
        devicePixelRatio=lambda: 1.5,
    )
    assert wt.physical_rect_to_logical((150, 300, 1920, 1080), platform="win32", screens=[fake_screen]) == (
        100,
        200,
        1280,
        720,
    )
    assert wt.physical_rect_to_logical((150, 300, 1920, 1080), platform="darwin", screens=[fake_screen]) == (
        150,
        300,
        1920,
        1080,
    )

    # Strict cocoa QPA guard: under offscreen QPA, darwin click-through MUST NOT call objc
    monkeypatch.setattr(wt, "_qt_platform_name", lambda: "offscreen")
    called_objc = False

    def _boom_import(*_a: Any, **_kw: Any) -> Any:
        nonlocal called_objc
        called_objc = True
        raise AssertionError("objc must never be touched on offscreen QPA")

    monkeypatch.setitem(sys.modules, "objc", types.SimpleNamespace(objc_object=_boom_import))
    _qapp()
    overlay = VisualOverlayWindow()
    assert wt.apply_click_through(overlay) is False
    assert called_objc is False
    assert bool(overlay.windowFlags() & Qt.WindowType.WindowTransparentForInput)
    assert bool(overlay.windowFlags() & Qt.WindowType.WindowDoesNotAcceptFocus)
    assert overlay.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
    overlay.close()
    wt.clear_cache()


def test_visual_overlay_auto_hide_ttl_and_adaptive_timer(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    _qapp()
    sm = SettingsManager(tmp_path / "settings.json")
    overlay = VisualOverlayWindow(settings=sm)

    rect_state = {"rect": (10, 20, 1280, 720), "fg": True}
    monkeypatch.setattr(
        "arenamcp.desktop.visual_overlay.get_mtga_client_rect",
        lambda *_a, **_kw: rect_state["rect"],
    )
    monkeypatch.setattr(
        "arenamcp.desktop.visual_overlay.is_mtga_or_coach_foreground",
        lambda *_a, **_kw: rect_state["fg"],
    )

    overlay.set_frame(
        {
            "mode": "match",
            "seq": 1,
            "expires_at": time.time() + 30.0,
            "match_callouts": [{"kind": "cast", "card": "Bolt"}],
        }
    )
    assert overlay.should_be_visible() is True
    # Initial placement moved from None -> rect, so timer accelerates to 20 Hz (50 ms)
    assert overlay.tracking_interval_ms == VisualOverlayWindow._POLL_MOVING_MS

    # Backgrounding MTGA auto-hides the overlay
    rect_state["fg"] = False
    assert overlay.should_be_visible() is False

    # Closing/minimizing MTGA stops tracking timer completely
    rect_state["rect"] = None
    overlay._poll_window_tracking()
    assert overlay.is_tracking_active is False

    # Expired TTL frame is never visible
    rect_state["rect"] = (10, 20, 1280, 720)
    rect_state["fg"] = True
    overlay.set_frame({"mode": "match", "seq": 2, "expires_at": time.time() - 5.0})
    assert overlay.should_be_visible() is False
    overlay.close()


# ---------------------------------------------------------------------------
# 5. Settings Persistence, MainWindow View Toggle/Hotkeys & SettingsDialog
# ---------------------------------------------------------------------------


def test_overlay_settings_persistence_and_normalization(tmp_path: Path) -> None:
    assert clamp_overlay_opacity(0.2) == 0.5
    assert clamp_overlay_opacity(1.5) == 1.0
    assert clamp_overlay_opacity("bad") == 0.92
    assert normalize_overlay_draft_detail("DETAILED") == "detailed"
    assert normalize_overlay_draft_detail("bogus") == "compact"
    assert normalize_overlay_grid_layout("deck_bottom") == "deck_bottom"
    assert normalize_overlay_grid_layout("invalid") == "deck_right"
    assert normalize_overlay_grid_custom_rect([0.1, 0.2, 0.5, 0.6]) == [0.1, 0.2, 0.5, 0.6]
    assert normalize_overlay_grid_custom_rect([0.1, 0.2]) is None

    path = tmp_path / "settings.json"
    sm = SettingsManager(path)
    sm.set("overlay_enabled", False, save=False)
    sm.set("overlay_draft", True, save=False)
    sm.set("overlay_match", False, save=False)
    sm.set("overlay_deckbuild", True, save=False)
    sm.set("overlay_only_when_mtga_active", False, save=False)
    sm.set("overlay_opacity", 0.78, save=False)
    sm.set("overlay_draft_detail", "detailed", save=False)
    sm.set("overlay_grid_layout", "deck_bottom", save=False)
    sm.set("overlay_grid_custom_rect", [0.12, 0.18, 0.62, 0.64], save=True)

    reloaded = SettingsManager(path)
    assert reloaded.get("overlay_enabled") is False
    assert reloaded.get("overlay_draft") is True
    assert reloaded.get("overlay_match") is False
    assert reloaded.get("overlay_deckbuild") is True
    assert reloaded.get("overlay_only_when_mtga_active") is False
    assert reloaded.get("overlay_opacity") == pytest.approx(0.78)
    assert reloaded.get("overlay_draft_detail") == "detailed"
    assert reloaded.get("overlay_grid_layout") == "deck_bottom"
    assert reloaded.get("overlay_grid_custom_rect") == [0.12, 0.18, 0.62, 0.64]


def test_main_window_and_settings_dialog_overlay_controls(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    monkeypatch.setenv("MTGACOACH_SKIP_ENGINE_START", "1")
    reset_settings()
    sm = SettingsManager(tmp_path / "settings.json")
    monkeypatch.setattr("arenamcp.desktop.main_window.get_settings", lambda: sm)
    monkeypatch.setattr("arenamcp.desktop.settings_dialog.get_settings", lambda: sm)
    monkeypatch.setattr("arenamcp.open_coach.get_settings", lambda: sm)
    monkeypatch.setattr("arenamcp.llm_backend.get_settings", lambda: sm)

    _qapp()
    win = MainWindow()
    assert isinstance(win.visual_overlay, VisualOverlayWindow)
    assert win._visual_overlay_action is not None
    assert win._visual_overlay_action.isCheckable()
    assert win._visual_overlay_action.isChecked() is True

    # Hotkey toggle flips setting & View menu checkmark in sync
    win._toggle_visual_overlay()
    assert sm.get("overlay_enabled") is False
    assert win._visual_overlay_action.isChecked() is False

    win._toggle_visual_overlay()
    assert sm.get("overlay_enabled") is True
    assert win._visual_overlay_action.isChecked() is True

    # Open engine overlay callback routes cleanly into VisualOverlayWindow
    win._engine._emit_overlay_frame(
        {"mode": "draft", "seq": 9, "geometry_source": "grid", "draft_badges": []}
    )
    QApplication.processEvents()
    assert win.visual_overlay.current_frame["mode"] == "draft"
    assert win.visual_overlay.current_frame["seq"] == 9

    # SettingsDialog: edits do NOT persist on Cancel, DO persist on Save
    dlg = SettingsDialog(win)
    osw = dlg.overlay_settings
    osw.draft_cb.setChecked(False)
    osw.opacity_slider.setValue(72)
    osw.draft_detail_combo.setCurrentIndex(osw.draft_detail_combo.findData("detailed"))
    osw.grid_layout_combo.setCurrentIndex(osw.grid_layout_combo.findData("deck_bottom"))
    osw.active_only_cb.setChecked(False)
    dlg.reject()
    assert sm.get("overlay_draft") is True
    assert sm.get("overlay_opacity") == pytest.approx(0.92)

    dlg2 = SettingsDialog(win)
    osw2 = dlg2.overlay_settings
    osw2.match_cb.setChecked(False)
    osw2.opacity_slider.setValue(80)
    osw2.draft_detail_combo.setCurrentIndex(osw2.draft_detail_combo.findData("detailed"))
    osw2.grid_layout_combo.setCurrentIndex(osw2.grid_layout_combo.findData("deck_bottom"))
    osw2.active_only_cb.setChecked(False)
    dlg2._save_and_close()

    assert sm.get("overlay_match") is False
    assert sm.get("overlay_opacity") == pytest.approx(0.80)
    assert sm.get("overlay_draft_detail") == "detailed"
    assert sm.get("overlay_grid_layout") == "deck_bottom"
    assert sm.get("overlay_only_when_mtga_active") is False

    win._on_visual_overlay_settings_changed()
    assert win.visual_overlay._draft_detail == "detailed"
    assert win.visual_overlay._grid_layout == "deck_bottom"
    win.close()


# ---------------------------------------------------------------------------
# 6. Regression Tests: Colors/Lane Fit, Stale Background Races, Role Tags
# ---------------------------------------------------------------------------


def test_draft_and_sealed_enrichment_preserves_colors_lane_fit_and_offcolor_cuts(
    monkeypatch, tmp_path: Path
) -> None:
    sm = SettingsManager(tmp_path / "settings.json")
    monkeypatch.setattr("arenamcp.open_coach.get_settings", lambda: sm)

    cards = {
        7101: CardInfo(
            name="Rakdos Cutthroat",
            type_line="Creature — Human Rogue",
            mana_cost="{1}{B}{R}",
            oracle_text="Menace",
            colors=["B", "R"],
        ),
        7102: CardInfo(
            name="Offcolor Paladin",
            type_line="Creature — Human Knight",
            mana_cost="{1}{W}{W}",
            oracle_text="First strike",
            colors=["W"],
        ),
        7103: CardInfo(
            name="Black Raider",
            type_line="Creature — Goblin",
            mana_cost="{1}{B}",
            oracle_text="",
            colors=["B"],
        ),
        7104: CardInfo(
            name="Red Striker",
            type_line="Creature — Warrior",
            mana_cost="{1}{R}",
            oracle_text="",
            colors=["R"],
        ),
    }
    monkeypatch.setattr("arenamcp.card_lookup.get_card_database", lambda: _DictCardDB(cards))

    frames: list[dict[str, Any]] = []
    session = OpenCoachSession(
        on_overlay=frames.append,
        backend=_StaticLLM("[BACKEND ERROR] offline"),
    )
    session._draft_stats_cache = _DictDraftStats({})

    # Draft pool already holds 4 BR picks -> _infer_pool_lane must infer "BR"
    # and the initial grid overlay must mark Rakdos Cutthroat "on_color" and Offcolor Paladin "off_color".
    session._advise_draft_pack(
        {
            "event_name": "QuickDraft_TRK_20261209",
            "set_code": "TRK",
            "pack_number": 2,
            "pick_number": 1,
            "picks_per_pack": 1,
            "cards_in_pack": [7101, 7102],
            "picked_cards": [7103, 7103, 7104, 7104],
        }
    )

    assert len(frames) >= 2
    initial = frames[0]
    assert "BR" in initial["banner"]["subtitle"]
    by_gid = {b["grp_id"]: b for b in initial["draft_badges"]}
    assert by_gid[7101]["lane_fit"] == "on_color"
    assert by_gid[7102]["lane_fit"] == "off_color"

    # Sealed fallback enrichment must preserve colors so off-color cards are cut, not kept
    pool = session._enrich_limited_pool([7101, 7102, 7103, 7104], "TRK", "Sealed_TRK_20261209")
    assert next(c for c in pool if c["grp_id"] == 7102)["colors"] == ["W"]
    fake_analysis = types.SimpleNamespace(
        recommended_build=types.SimpleNamespace(colors=("B", "R")),
    )
    fallback_plan = session._build_sealed_fallback_plan(fake_analysis, pool)
    assert fallback_plan is not None
    main_ids = {entry["grp_id"] for entry in fallback_plan["main_deck"]}
    cut_map = {entry["grp_id"]: entry["reason"] for entry in fallback_plan["cuts"]}
    assert 7101 in main_ids
    assert 7102 not in main_ids
    assert cut_map[7102] == "off-color"


def test_stale_background_draft_and_limited_threads_cannot_resurrect_overlays(
    monkeypatch, tmp_path: Path
) -> None:
    sm = SettingsManager(tmp_path / "settings.json")
    monkeypatch.setattr("arenamcp.open_coach.get_settings", lambda: sm)

    cards, pool_ids = _build_synthetic_limited_pool()
    monkeypatch.setattr("arenamcp.card_lookup.get_card_database", lambda: _DictCardDB(cards))

    frames: list[dict[str, Any]] = []
    session = OpenCoachSession(
        on_overlay=frames.append,
        backend=_StaticLLM("[BACKEND ERROR] offline"),
    )
    session._draft_stats_cache = _DictDraftStats({})

    # 1. Draft race: exit draft while LLM is running -> finished thread must NOT re-emit mode="draft"
    pack_key = ("QuickDraft_TRK_20261209", 1, 2, (8000, 8100))
    session.draft_state.is_active = True
    session.draft_state.cards_in_pack = [8000, 8100]
    session._was_draft_active = True
    session._last_draft_pack_key = pack_key

    def _exit_draft_during_recommend(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        session.draft_state.is_active = False
        session.draft_state.cards_in_pack = []
        session._maybe_handle_draft_updates()
        assert frames[-1]["mode"] == "none"
        return {"picks": [8000], "reason": "Late response after draft exit"}

    monkeypatch.setattr(session._draft_advisor, "recommend", _exit_draft_during_recommend)
    out = session._advise_draft_pack(
        {
            "event_name": "QuickDraft_TRK_20261209",
            "set_code": "TRK",
            "pack_number": 1,
            "pick_number": 2,
            "picks_per_pack": 1,
            "cards_in_pack": [8000, 8100],
            "picked_cards": [],
            "pack_key": pack_key,
        }
    )
    assert out == ""
    assert frames[-1]["mode"] == "none"

    # Pre-initial-frame draft race: already exited before thread starts -> zero emissions
    before_count = len(frames)
    out2 = session._advise_draft_pack(
        {
            "event_name": "QuickDraft_TRK_20261209",
            "set_code": "TRK",
            "pack_number": 1,
            "pick_number": 2,
            "picks_per_pack": 1,
            "cards_in_pack": [8000, 8100],
            "picked_cards": [],
            "pack_key": pack_key,
        }
    )
    assert out2 == ""
    assert len(frames) == before_count

    # 2. Limited-build race: enter live match while recommend_deck is running -> no stale deckbuild overlay
    frames.clear()
    session.draft_state.is_building = True
    session._was_deckbuilding = True
    start_gen = session._limited_build_generation

    match_counter = [0]

    def _enter_match_during_build(fallback: dict[str, Any], **_kwargs: Any) -> dict[str, Any]:
        match_counter[0] += 1
        session.apply_match_room_event(
            {
                "matchGameRoomStateChangedEvent": {
                    "gameRoomInfo": {
                        "stateType": "MatchGameRoomStateType_Playing",
                        "gameRoomConfig": {"matchId": f"live-match-after-build-{match_counter[0]}"},
                    }
                }
            }
        )
        return fallback

    monkeypatch.setattr(session._draft_advisor, "recommend_deck", _enter_match_during_build)
    build_spoken = session._advise_limited_build(
        pool_ids, "TRK", "QuickDraft_TRK_20261209", build_gen=start_gen
    )
    assert build_spoken == ""
    assert not any(f["mode"] == "deckbuild" for f in frames)
    assert session._active_limited_build is None

    # 3. Sealed race: match starts during recommend_deck -> no stale deckbuild overlay
    frames.clear()
    session.draft_state.is_sealed = True
    sealed_gen = session._limited_build_generation
    session._advise_sealed_pool(pool_ids, "TRK", "Sealed_TRK_20261209", build_gen=sealed_gen)
    assert not any(f["mode"] == "deckbuild" for f in frames)
    assert session._active_limited_build is None


def test_extract_role_tag_handles_reviewed_limited_role_schema() -> None:
    assert (
        OpenCoachSession._extract_role_tag(
            {
                "limited_role": {
                    "roles": ["enabler", "curve"],
                    "removal": "none",
                    "archetypes": [{"colors": "WU", "role": "payoff"}],
                }
            }
        )
        == "enabler"
    )
    assert (
        OpenCoachSession._extract_role_tag(
            {"limited_role": {"roles": [], "removal": "hard", "archetypes": []}}
        )
        == "hard removal"
    )
    assert (
        OpenCoachSession._extract_role_tag(
            {
                "limited_role": {
                    "roles": [],
                    "removal": "none",
                    "archetypes": [{"colors": "WU", "role": "payoff"}],
                }
            }
        )
        == "payoff"
    )
    assert (
        OpenCoachSession._extract_role_tag(
            {"limited_role": {"roles": [], "removal": "unknown", "archetypes": []}}
        )
        == ""
    )


# ---------------------------------------------------------------------------
# 7. Main-Screen Overlay ON/OFF Toggle Button Two-Way Sync (No Recursion)
# ---------------------------------------------------------------------------


def test_main_window_overlay_toggle_button_two_way_sync_and_tooltips(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    monkeypatch.setenv("MTGACOACH_SKIP_ENGINE_START", "1")
    reset_settings()
    sm = SettingsManager(tmp_path / "settings.json")
    monkeypatch.setattr("arenamcp.desktop.main_window.get_settings", lambda: sm)
    monkeypatch.setattr("arenamcp.desktop.settings_dialog.get_settings", lambda: sm)
    monkeypatch.setattr("arenamcp.open_coach.get_settings", lambda: sm)
    monkeypatch.setattr("arenamcp.llm_backend.get_settings", lambda: sm)

    _qapp()

    # Verify platform-specific shortcut hint on macOS vs Windows/Linux
    monkeypatch.setattr("arenamcp.desktop.main_window.sys.platform", "darwin")
    win_mac = MainWindow()
    assert "F8" in win_mac.overlay_btn.toolTip()
    assert "Cmd+Shift+O" in win_mac.overlay_btn.toolTip()
    assert "5.0.0" in win_mac.windowTitle()
    assert "alpha" not in win_mac.windowTitle().lower()
    win_mac.close()

    monkeypatch.setattr("arenamcp.desktop.main_window.sys.platform", "win32")
    win = MainWindow()
    assert "F8" in win.overlay_btn.toolTip()
    assert "Ctrl+Shift+O" in win.overlay_btn.toolTip()
    assert win.overlay_btn.isCheckable() is True
    assert win.overlay_btn.isChecked() is True
    assert win.overlay_btn.text() == "Overlay: ON"
    assert win.overlay_btn.property("state") == "on"
    assert win._visual_overlay_action is not None
    assert win._visual_overlay_action.isChecked() is True
    assert win.visual_overlay._enabled is True

    # Instrument _set_visual_overlay_enabled to prove zero signal recursion
    calls: list[bool] = []
    orig_set_enabled = win._set_visual_overlay_enabled

    def _tracked_set_enabled(enabled: bool) -> None:
        calls.append(bool(enabled))
        orig_set_enabled(enabled)

    monkeypatch.setattr(win, "_set_visual_overlay_enabled", _tracked_set_enabled)
    # Reconnect signals to tracked wrapper so button/action toggles are counted
    win.overlay_btn.toggled.disconnect()
    win.overlay_btn.toggled.connect(win._set_visual_overlay_enabled)
    win._visual_overlay_action.toggled.disconnect()
    win._visual_overlay_action.toggled.connect(win._set_visual_overlay_enabled)

    # 1. Clicking main-screen Overlay button turns overlay OFF everywhere with exactly 1 call
    win.overlay_btn.click()
    assert calls == [False]
    assert sm.get("overlay_enabled") is False
    assert win.overlay_btn.isChecked() is False
    assert win.overlay_btn.text() == "Overlay: OFF"
    assert win.overlay_btn.property("state") == "off"
    assert win._visual_overlay_action.isChecked() is False
    assert win.visual_overlay._enabled is False

    # 2. Toggling View -> Visual Overlay menu action turns it back ON in sync (1 call)
    calls.clear()
    win._visual_overlay_action.setChecked(True)
    assert calls == [True]
    assert sm.get("overlay_enabled") is True
    assert win.overlay_btn.isChecked() is True
    assert win.overlay_btn.text() == "Overlay: ON"
    assert win.overlay_btn.property("state") == "on"
    assert win.visual_overlay._enabled is True

    # 3. F8 and Ctrl/Cmd+Shift+O shortcuts toggle in sync with button, menu, settings, and overlay
    calls.clear()
    win._overlay_f8_shortcut.activated.emit()
    assert calls == [False]
    assert sm.get("overlay_enabled") is False
    assert win.overlay_btn.isChecked() is False
    assert win.overlay_btn.text() == "Overlay: OFF"
    assert win._visual_overlay_action.isChecked() is False
    assert win.visual_overlay._enabled is False

    calls.clear()
    win._overlay_combo_shortcut.activated.emit()
    assert calls == [True]
    assert sm.get("overlay_enabled") is True
    assert win.overlay_btn.isChecked() is True
    assert win.overlay_btn.text() == "Overlay: ON"
    assert win._visual_overlay_action.isChecked() is True
    assert win.visual_overlay._enabled is True

    # 4. Non-modal VisualOverlaySettingsDialog two-way sync in both directions
    win._open_visual_overlay_settings()
    assert win._overlay_settings_dialog is not None
    assert win._overlay_settings_dialog.panel.enable_cb.isChecked() is True

    win._overlay_settings_dialog.panel.enable_cb.setChecked(False)
    assert sm.get("overlay_enabled") is False
    assert win.overlay_btn.isChecked() is False
    assert win.overlay_btn.text() == "Overlay: OFF"
    assert win._visual_overlay_action.isChecked() is False
    assert win.visual_overlay._enabled is False

    calls.clear()
    win.overlay_btn.click()
    assert calls == [True]
    assert sm.get("overlay_enabled") is True
    assert win._overlay_settings_dialog.panel.enable_cb.isChecked() is True
    assert win.overlay_btn.text() == "Overlay: ON"
    assert win._visual_overlay_action.isChecked() is True
    assert win.visual_overlay._enabled is True

    # 5. SettingsDialog Cancel leaves button/state untouched; Save syncs button, menu, dialog, and overlay
    def _exec_cancel(dlg_self: SettingsDialog) -> int:
        dlg_self.overlay_settings.enable_cb.setChecked(False)
        dlg_self.reject()
        return int(SettingsDialog.DialogCode.Rejected)

    monkeypatch.setattr(SettingsDialog, "exec", _exec_cancel)
    win._open_settings()
    assert sm.get("overlay_enabled") is True
    assert win.overlay_btn.isChecked() is True
    assert win.overlay_btn.text() == "Overlay: ON"

    def _exec_save_off(dlg_self: SettingsDialog) -> int:
        dlg_self.overlay_settings.enable_cb.setChecked(False)
        dlg_self._save_and_close()
        return int(SettingsDialog.DialogCode.Accepted)

    monkeypatch.setattr(SettingsDialog, "exec", _exec_save_off)
    win._open_settings()
    assert sm.get("overlay_enabled") is False
    assert win.overlay_btn.isChecked() is False
    assert win.overlay_btn.text() == "Overlay: OFF"
    assert win.overlay_btn.property("state") == "off"
    assert win._visual_overlay_action.isChecked() is False
    assert win._overlay_settings_dialog.panel.enable_cb.isChecked() is False
    assert win.visual_overlay._enabled is False
    win.close()

    # 6. Fresh MainWindow started with saved overlay_enabled=False initializes OFF cleanly
    win_off = MainWindow()
    assert win_off.overlay_btn.isChecked() is False
    assert win_off.overlay_btn.text() == "Overlay: OFF"
    assert win_off.overlay_btn.property("state") == "off"
    assert win_off._visual_overlay_action is not None
    assert win_off._visual_overlay_action.isChecked() is False
    assert win_off.visual_overlay._enabled is False
    win_off.close()


# ---------------------------------------------------------------------------
# 8. Open 5.0.0-alpha.N SemVer2 / PEP 440 Versioning & Wheel Metadata Checks
# ---------------------------------------------------------------------------


def _load_script_module(rel_path: str, module_name: str):
    repo_root = Path(__file__).resolve().parents[1]
    script_path = repo_root / rel_path
    spec = importlib.util.spec_from_file_location(module_name, script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_open_5_0_0_alpha_versioning_and_wheel_pep440_equivalence(tmp_path: Path) -> None:
    import arenamcp

    assert arenamcp.__version__ == "5.0.0"

    release_version = _load_script_module("scripts/release_version.py", "open_release_version")
    set_build_version = _load_script_module("scripts/set_build_version.py", "open_set_build_version")
    packager = _load_script_module("installer/velopack/package.py", "open_velopack_package")

    # release_version.master_version (alpha for historical runs < 36, GA 5.0.x from run 36+)
    assert release_version.master_version(1) == "5.0.0-alpha.1"
    assert release_version.master_version(35) == "5.0.0-alpha.35"
    assert release_version.master_version(36) == "5.0.0"
    assert release_version.master_version(37) == "5.0.1"
    assert release_version.master_version(42) == "5.0.6"
    with pytest.raises(ValueError):
        release_version.master_version(0)
    with pytest.raises(ValueError):
        release_version.master_version(-3)

    # release_version.tag_version
    assert release_version.tag_version("v5.0.0-alpha.1") == "5.0.0-alpha.1"
    assert release_version.tag_version("v5.0.0-beta.2") == "5.0.0-beta.2"
    assert release_version.tag_version("v5.0.0-rc.10") == "5.0.0-rc.10"
    assert release_version.tag_version("v5.0.0") == "5.0.0"
    assert release_version.tag_version("v5.0.7") == "5.0.7"
    for bad_tag in ("v4.2.1", "v5.0.0-alpha.0", "v5.0.0-alpha", "v5.0.0-dev.1", "5.0.0-alpha.1", "v5.0.01"):
        with pytest.raises(ValueError):
            release_version.tag_version(bad_tag)

    # release_version.promotion_version
    manifests = {
        rid: {"lane": "master", "platform": rid, "version": "5.0.0-alpha.5", "commit": "abc123"}
        for rid in release_version.PLATFORMS
    }
    assert release_version.promotion_version("v5.0.0-alpha.5", "abc123", manifests) == "5.0.0-alpha.5"
    bad_manifests = dict(manifests)
    bad_manifests["win-x64"] = {
        "lane": "master",
        "platform": "win-x64",
        "version": "5.0.0-alpha.4",
        "commit": "abc123",
    }
    with pytest.raises(ValueError):
        release_version.promotion_version("v5.0.0-alpha.5", "abc123", bad_manifests)

    # set_build_version.stamp_version
    init_copy = tmp_path / "__init__.py"
    init_copy.write_text('"""doc"""\n\n__version__ = "4.2.0"\n', encoding="utf-8")
    for valid_ver in ("5.0.0-alpha.1", "5.0.0-beta.3", "5.0.0-rc.2", "5.0.0"):
        set_build_version.stamp_version(init_copy, valid_ver)
        assert f'__version__ = "{valid_ver}"' in init_copy.read_text(encoding="utf-8")
    for invalid_ver in ("5.0.0a1", "v5.0.0-alpha.1", "5.0.0-dev.1", "5.0.0-alpha.01", "not-a-version"):
        with pytest.raises(ValueError):
            set_build_version.stamp_version(init_copy, invalid_ver)

    # package.normalize_pep440_version
    assert packager.normalize_pep440_version("5.0.0-alpha.1") == "5.0.0a1"
    assert packager.normalize_pep440_version("5.0.0a1") == "5.0.0a1"
    assert packager.normalize_pep440_version("v5.0.0-alpha.12") == "5.0.0a12"
    assert packager.normalize_pep440_version("5.0.0-beta.2") == "5.0.0b2"
    assert packager.normalize_pep440_version("5.0.0b2") == "5.0.0b2"
    assert packager.normalize_pep440_version("5.0.0-rc.3") == "5.0.0rc3"
    assert packager.normalize_pep440_version("5.0.0c3") == "5.0.0rc3"
    assert packager.normalize_pep440_version("5.0.0") == "5.0.0"

    # package.verify_wheel_version (PEP 440 METADATA <-> SemVer2 release version)
    def _make_wheel(filename: str, dist_info_ver: str, metadata_ver: str) -> Path:
        whl = tmp_path / filename
        with zipfile.ZipFile(whl, "w") as zf:
            zf.writestr(
                f"arenamcp-{dist_info_ver}.dist-info/METADATA",
                f"Metadata-Version: 2.3\nName: arenamcp\nVersion: {metadata_ver}\n",
            )
        return whl

    whl_pep440 = _make_wheel("arenamcp-5.0.0a1-py3-none-any.whl", "5.0.0a1", "5.0.0a1")
    packager.verify_wheel_version(whl_pep440, "5.0.0-alpha.1")

    whl_semver = _make_wheel("arenamcp-5.0.0a1-semver-py3-none-any.whl", "5.0.0a1", "5.0.0-alpha.1")
    packager.verify_wheel_version(whl_semver, "5.0.0-alpha.1")

    whl_beta = _make_wheel("arenamcp-5.0.0b2-py3-none-any.whl", "5.0.0b2", "5.0.0b2")
    packager.verify_wheel_version(whl_beta, "5.0.0-beta.2")

    whl_ga = _make_wheel("arenamcp-5.0.0-py3-none-any.whl", "5.0.0", "5.0.0")
    packager.verify_wheel_version(whl_ga, "5.0.0")

    with pytest.raises(RuntimeError, match="differ"):
        packager.verify_wheel_version(whl_pep440, "5.0.0-alpha.2")
    with pytest.raises(RuntimeError, match="differ"):
        packager.verify_wheel_version(whl_pep440, "4.2.0")


def test_match_overlay_survives_benign_chunks_clears_on_play_and_supports_banner_fallback(
    monkeypatch,
) -> None:
    cards = {
        1001: CardInfo(
            name="Mountain", type_line="Basic Land — Mountain", mana_cost="", oracle_text="{T}: Add {R}."
        ),
        1002: CardInfo(
            name="Lightning Strike",
            type_line="Instant",
            mana_cost="{1}{R}",
            oracle_text="Lightning Strike deals 3 damage to any target.",
        ),
        1003: CardInfo(
            name="Sheoldred, the Apocalypse",
            type_line="Legendary Creature — Phyrexian Praetor",
            mana_cost="{2}{B}{B}",
            oracle_text="Deathtouch",
        ),
    }
    monkeypatch.setattr("arenamcp.card_lookup.get_card_database", lambda: _DictCardDB(cards))

    frames: list[dict[str, Any]] = []
    session = OpenCoachSession(
        on_overlay=frames.append,
        backend=_StaticLLM("Cast Lightning Strike targeting Sheoldred, the Apocalypse."),
    )
    monkeypatch.setattr(session.trigger_detector, "check_triggers", lambda *_a, **_kw: [])
    monkeypatch.setattr(
        session.coach,
        "get_advice",
        lambda *args, **kwargs: "Cast Lightning Strike targeting Sheoldred, the Apocalypse.",
    )

    session._on_log_chunk(_gre_turn_chunk(4, "Phase_Main1"))
    session.request_advice(force=True)
    assert frames[-1]["mode"] == "match"
    count_after_emit = len(frames)

    # 1. Benign non-state log chunk (hover / UI / timer) must NOT clear the active Match overlay.
    session._on_log_chunk('[UnityCrossThreadLogger]ClientUIHoverEvent {"cardId": 1002}\n')
    assert len(frames) == count_after_emit
    assert frames[-1]["mode"] == "match"

    # 2. Generic "Action Required" PromptReq toggling on during same Main 1 must NOT clear Match overlay.
    prompt_chunk = (
        "[UnityCrossThreadLogger]GreToClientEvent\n"
        + json.dumps(
            {
                "greToClientEvent": {
                    "greToClientMessages": [
                        {
                            "type": "GREMessageType_PromptReq",
                            "systemSeatIds": [1],
                            "promptReq": {"prompt": {"text": "Action Required"}},
                        }
                    ]
                }
            }
        )
        + "\n"
    )
    session._on_log_chunk(prompt_chunk)
    assert frames[-1]["mode"] == "match"

    # 3. Control: playing a land (hand/battlefield changes) DOES clear the stale Match overlay.
    played_land_chunk = (
        "[UnityCrossThreadLogger]GreToClientEvent\n"
        + json.dumps(
            {
                "greToClientEvent": {
                    "greToClientMessages": [
                        {
                            "type": "GREMessageType_GameStateMessage",
                            "systemSeatIds": [1],
                            "gameStateMessage": {
                                "gameStateId": 45,
                                "players": [
                                    {"systemSeatNumber": 1, "lifeTotal": 18},
                                    {"systemSeatNumber": 2, "lifeTotal": 14},
                                ],
                                "turnInfo": {
                                    "turnNumber": 4,
                                    "activePlayer": 1,
                                    "priorityPlayer": 1,
                                    "phase": "Phase_Main1",
                                },
                                "zones": [
                                    {
                                        "zoneId": 10,
                                        "type": "ZoneType_Hand",
                                        "ownerSeatId": 1,
                                        "objectInstanceIds": [102],
                                    },
                                    {
                                        "zoneId": 20,
                                        "type": "ZoneType_Battlefield",
                                        "objectInstanceIds": [101, 201],
                                    },
                                ],
                                "gameObjects": [
                                    {
                                        "instanceId": 101,
                                        "grpId": 1001,
                                        "ownerSeatId": 1,
                                        "controllerSeatId": 1,
                                        "zoneId": 20,
                                    },
                                    {
                                        "instanceId": 102,
                                        "grpId": 1002,
                                        "ownerSeatId": 1,
                                        "controllerSeatId": 1,
                                        "zoneId": 10,
                                    },
                                    {
                                        "instanceId": 201,
                                        "grpId": 1003,
                                        "ownerSeatId": 2,
                                        "controllerSeatId": 2,
                                        "zoneId": 20,
                                    },
                                ],
                            },
                        }
                    ]
                }
            }
        )
        + "\n"
    )
    session._on_log_chunk(played_land_chunk)
    assert frames[-1]["mode"] == "none"

    # 4. Non-card Pass advice emits explicit Phase 5.2 PASS decision_chip (bottom_right),
    # and generic non-card advice without a decision chip still falls back to a Match banner.
    monkeypatch.setattr(
        session.coach,
        "get_advice",
        lambda *args, **kwargs: "Pass the turn and hold up mana for instant-speed interaction.",
    )
    session.request_advice(force=True)
    assert frames[-1]["mode"] == "match"
    assert frames[-1]["decision_chip"] is not None
    assert frames[-1]["decision_chip"]["kind"] == "pass"
    assert frames[-1]["decision_chip"]["label"] == "PASS"
    assert frames[-1]["decision_chip"]["placement"] == "bottom_right"

    monkeypatch.setattr(
        session.coach,
        "get_advice",
        lambda *args, **kwargs: "Stay patient and protect your life total this turn.",
    )
    session.request_advice(force=True)
    assert frames[-1]["mode"] == "match"
    assert frames[-1]["banner"] is not None
    assert "Stay patient" in frames[-1]["banner"]["title"]


def test_packaging_pyobjc_deps_tls_init_and_native_win32_enum_tracking(monkeypatch) -> None:
    import tomllib

    import arenamcp
    from arenamcp import http_tls

    # 1. Verify pyproject.toml declares macOS pyobjc Cocoa & Quartz dependencies
    pyproject = Path(__file__).resolve().parents[1] / "pyproject.toml"
    data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    deps = data["project"]["dependencies"]
    assert any("pyobjc-framework-Cocoa" in d and "sys_platform == 'darwin'" in d for d in deps)
    assert any("pyobjc-framework-Quartz" in d and "sys_platform == 'darwin'" in d for d in deps)

    # 2. Verify package import initializes urllib TLS context cleanly
    assert arenamcp.__version__
    assert http_tls._INSTALLED_CONTEXT is not None

    # 3. Verify native Win32 EnumWindows fallback works with zero pygetwindow installed
    wt.clear_cache()
    own_pid = os.getpid()

    fake_hwnds = {
        100: {"visible": True, "iconic": False, "pid": own_pid, "title": "MTGA", "outer": (0, 0, 1280, 720)},
        101: {
            "visible": True,
            "iconic": False,
            "pid": own_pid + 5,
            "title": "MTGA Coach Open",
            "outer": (0, 0, 640, 700),
        },
        102: {
            "visible": True,
            "iconic": False,
            "pid": own_pid + 6,
            "title": "MTGA_Draft_Tool",
            "outer": (10, 10, 800, 600),
        },
        103: {
            "visible": True,
            "iconic": True,
            "pid": own_pid + 7,
            "title": "MTGA",
            "outer": (-32000, -32000, 160, 28),
        },
        104: {
            "visible": True,
            "iconic": False,
            "pid": own_pid + 8,
            "title": "MTGA - Account 2",
            "outer": (50, 40, 1616, 939),
            "client": (1600, 900),
            "origin": (58, 71),
        },
    }

    def _hwnd_key(raw: Any) -> int:
        return int(raw.value if hasattr(raw, "value") else raw)

    class _FakeUser32:
        def EnumWindows(self, callback: Any, lparam: int) -> int:
            for hwnd in fake_hwnds:
                if not callback(hwnd, lparam):
                    break
            return 1

        def IsWindowVisible(self, hwnd: Any) -> int:
            return 1 if fake_hwnds[_hwnd_key(hwnd)]["visible"] else 0

        def IsIconic(self, hwnd: Any) -> int:
            return 1 if fake_hwnds[_hwnd_key(hwnd)]["iconic"] else 0

        def GetWindowThreadProcessId(self, hwnd: Any, pid_ptr: Any) -> int:
            pid_ptr._obj.value = fake_hwnds[_hwnd_key(hwnd)]["pid"]
            return 1

        def GetWindowTextLengthW(self, hwnd: Any) -> int:
            return len(fake_hwnds[_hwnd_key(hwnd)]["title"])

        def GetWindowTextW(self, hwnd: Any, buf: Any, max_len: int) -> int:
            text = fake_hwnds[_hwnd_key(hwnd)]["title"][: max_len - 1]
            buf.value = text
            return len(text)

        def GetWindowRect(self, hwnd: Any, rc_ptr: Any) -> int:
            x, y, w, h = fake_hwnds[_hwnd_key(hwnd)]["outer"]
            rc = rc_ptr._obj
            rc.left, rc.top, rc.right, rc.bottom = x, y, x + w, y + h
            return 1

        def GetClientRect(self, hwnd: Any, rc_ptr: Any) -> int:
            cw, ch = fake_hwnds[_hwnd_key(hwnd)]["client"]
            rc = rc_ptr._obj
            rc.left, rc.top, rc.right, rc.bottom = 0, 0, cw, ch
            return 1

        def ClientToScreen(self, hwnd: Any, pt_ptr: Any) -> int:
            ox, oy = fake_hwnds[_hwnd_key(hwnd)]["origin"]
            pt = pt_ptr._obj
            pt.x, pt.y = ox, oy
            return 1

    monkeypatch.setattr(wt, "_platform", lambda: "win32")
    monkeypatch.setattr(wt, "gw", None)
    monkeypatch.setattr(wt, "_win32_user32", lambda: _FakeUser32())

    # Prefix match ("MTGA - Account 2") found via native EnumWindows while rejecting self/coach/minimized/third-party
    assert wt.get_mtga_window_rect() == (50, 40, 1616, 939)
    assert wt.get_mtga_client_rect() == (58, 71, 1600, 900)

    # Exact match ("MTGA") beats prefix match ("MTGA - Account 2")
    wt.clear_cache()
    fake_hwnds[105] = {
        "visible": True,
        "iconic": False,
        "pid": own_pid + 9,
        "title": "MTGA",
        "outer": (0, 0, 1920, 1080),
        "client": (1920, 1080),
        "origin": (0, 0),
    }
    assert wt.get_mtga_window_rect() == (0, 0, 1920, 1080)
    assert wt.get_mtga_client_rect() == (0, 0, 1920, 1080)
    wt.clear_cache()


# ---------------------------------------------------------------------------
# 9. Log-Only Hand-Slot Suppression, Land Cues, Play-First, Footer & Feed Order
# ---------------------------------------------------------------------------


def _count_non_bg_pixels_in_band(image, bg: QColor, y_start: int, y_end: int) -> int:
    bg_rgb = bg.rgb()
    changed = 0
    for y in range(max(0, y_start), min(image.height(), y_end), 4):
        for x in range(0, image.width(), 4):
            if image.pixel(x, y) != bg_rgb:
                changed += 1
    return changed


def test_open_callout_suppresses_guessed_multi_card_hand_slot_and_keeps_single_and_rect(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    _qapp()
    sm = SettingsManager(tmp_path / "settings.json")
    win = VisualOverlayWindow(settings=sm)
    bg = QColor.fromRgb(18, 22, 28, 255)
    try:
        hand_slot_calls: list[str] = []
        orig_slot = win._paint_hand_slot_indicator

        def _spy_slot(painter, hl, slot_rect, *, viewport_w):
            hand_slot_calls.append(str(hl.get("name") or ""))
            return orig_slot(painter, hl, slot_rect, viewport_w=viewport_w)

        monkeypatch.setattr(win, "_paint_hand_slot_indicator", _spy_slot)

        # Multi-card log-only frame: top callout renders, bottom hand-arc band stays untouched
        multi_frame = {
            "mode": "match",
            "seq": 10,
            "geometry_source": "callout",
            "match_callouts": [{"kind": "play_land", "card": "Swamp", "target": "", "detail": ""}],
            "match_highlights": [
                {
                    "instance_id": 101,
                    "grp_id": 1001,
                    "name": "Swamp",
                    "zone": "Hand",
                    "role": "play",
                    "label": "PLAY LAND",
                    "source": "coach",
                    "hand_index": 4,
                    "hand_total": 5,
                    "rect": None,
                }
            ],
            "match_arrows": [],
        }
        win.set_frame(multi_frame)
        img_multi = win.render_to_image(1280, 720, background_color=bg)
        assert hand_slot_calls == []
        assert _count_non_bg_pixels_in_band(img_multi, bg, 0, 120) > 100
        assert _count_non_bg_pixels_in_band(img_multi, bg, int(0.80 * 720), 720) == 0

        # Single-card log-only hand (hand_total=1): bottom hand-slot indicator DOES paint
        single_frame = {
            **multi_frame,
            "seq": 11,
            "match_highlights": [{**multi_frame["match_highlights"][0], "hand_index": 0, "hand_total": 1}],
        }
        win.set_frame(single_frame)
        img_single = win.render_to_image(1280, 720, background_color=bg)
        assert hand_slot_calls == ["Swamp"]
        assert _count_non_bg_pixels_in_band(img_single, bg, int(0.80 * 720), 720) > 50

        # Explicit rect highlight DOES paint on the exact card rect even when hand_total > 1
        hand_slot_calls.clear()
        rect_frame = {
            **multi_frame,
            "seq": 12,
            "geometry_source": "bridge",
            "match_highlights": [
                {
                    **multi_frame["match_highlights"][0],
                    "rect": {"nx": 0.22, "ny": 0.80, "nw": 0.08, "nh": 0.16},
                }
            ],
        }
        win.set_frame(rect_frame)
        img_rect = win.render_to_image(1280, 720, background_color=bg)
        assert hand_slot_calls == []
        assert _count_non_bg_pixels_in_band(img_rect, bg, int(0.75 * 720), 720) > 80

        # Explicit opt-in enables guessed multi-card hand slots
        sm.set("overlay_guessed_hand_slots", True, save=False)
        win.reload_settings()
        win.set_frame(multi_frame)
        img_opt_in = win.render_to_image(1280, 720, background_color=bg)
        assert hand_slot_calls == ["Swamp"]
        assert _count_non_bg_pixels_in_band(img_opt_in, bg, int(0.80 * 720), 720) > 50
    finally:
        win.close()


def test_open_main_window_dynamic_footer_and_newest_first_advice_log(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    monkeypatch.setenv("MTGACOACH_SKIP_ENGINE_START", "1")
    reset_settings()
    sm = SettingsManager(tmp_path / "settings.json")
    sm.set("provider", "ollama", save=False)
    sm.set("ollama_model", "qwen3:14b", save=False)
    sm.set("license_key", "", save=False)
    monkeypatch.setattr("arenamcp.desktop.main_window.get_settings", lambda: sm)
    monkeypatch.setattr("arenamcp.desktop.settings_dialog.get_settings", lambda: sm)
    monkeypatch.setattr("arenamcp.open_coach.get_settings", lambda: sm)
    monkeypatch.setattr("arenamcp.llm_backend.get_settings", lambda: sm)

    _qapp()
    win = MainWindow()
    monkeypatch.setattr(win._tts, "speak", lambda *_a, **_kw: None)
    try:
        # 1. Dynamic footer on startup (Local Ollama)
        local_footer = win.footer_label.text()
        assert "Free read-only log companion (Local · qwen3:14b)." in local_footer
        assert "https://mtgacoach.com/trial" in local_footer
        assert "Try MTGA Coach Pro free for 7 days (no card)" in local_footer
        assert "fine-tuned" not in local_footer.lower()

        # Switching to Hosted Pro with a license key removes the trial upsell link
        sm.set("provider", "mtgacoach", save=False)
        sm.set("license_key", "pat-live-key", save=False)
        win._refresh_provider_chip()
        patreon_footer = win.footer_label.text()
        assert patreon_footer == "Read-only log companion · Hosted Magic AI Engine (Pro)"
        assert "https://mtgacoach.com/trial" not in patreon_footer
        assert "Try MTGA Coach Pro" not in patreon_footer

        # Switching back to local restores the model + trial link
        sm.set("provider", "ollama", save=False)
        sm.set("ollama_model", "llama3.2:latest", save=False)
        win._refresh_provider_chip()
        restored_footer = win.footer_label.text()
        assert "Free read-only log companion (Local · llama3.2:latest)." in restored_footer
        assert "https://mtgacoach.com/trial" in restored_footer

        # 2. Newest-first advice feed ordering + scrollbar behavior
        win.resize(520, 420)
        win.show()
        QApplication.processEvents()

        win._on_advice_ui("Turn 1: Play Swamp.")
        win._on_advice_ui("Turn 2: Cast Crucias, Titan of the Waves.")
        win._on_advice_ui("Turn 3: Attack with all creatures.")

        feed = win.advice_log.toPlainText()
        assert feed.index("Turn 3: Attack with all creatures.") < feed.index(
            "Turn 2: Cast Crucias, Titan of the Waves."
        )
        assert feed.index("Turn 2: Cast Crucias, Titan of the Waves.") < feed.index("Turn 1: Play Swamp.")
        assert win.advice_log.verticalScrollBar().value() == 0

        # Fill enough lines to make scrollbar scrollable, scroll down to read history,
        # then verify prepending a new advice line preserves reading position instead of jumping to 0.
        for i in range(40):
            win._on_advice_ui(f"Historical advice line {i}.")
        QApplication.processEvents()
        sb = win.advice_log.verticalScrollBar()
        assert sb.maximum() > 0
        sb.setValue(0)
        win._on_advice_ui("Pinned-top newest line.")
        QApplication.processEvents()
        assert sb.value() == 0
        assert win.advice_log.toPlainText().startswith("• Pinned-top newest line.")

        sb.setValue(10)
        assert sb.value() == 10
        win._on_advice_ui("Background update while user reads older entries.")
        QApplication.processEvents()
        assert sb.value() > 10
    finally:
        win.close()


def test_open_multipart_step_advancement_short_names_and_target_spells(monkeypatch) -> None:
    cards = {
        1001: CardInfo(
            name="Mountain", type_line="Basic Land — Mountain", mana_cost="", oracle_text="{T}: Add {R}."
        ),
        1002: CardInfo(
            name="Shock",
            type_line="Instant",
            mana_cost="{R}",
            oracle_text="Shock deals 2 damage to any target.",
        ),
        1003: CardInfo(
            name="Crucias, Titan of the Waves",
            type_line="Legendary Creature — Dragon",
            mana_cost="{1}{B}{R}",
            oracle_text="At the beginning of your end step, discard a card.",
        ),
        1004: CardInfo(
            name="Najeela, the Blade-Blossom",
            type_line="Legendary Creature — Human Warrior",
            mana_cost="{2}{R}",
            oracle_text="Whenever a Warrior attacks...",
        ),
        1005: CardInfo(
            name="Burst Lightning",
            type_line="Instant",
            mana_cost="{R}",
            oracle_text="Burst Lightning deals 2 damage to any target.",
        ),
        1006: CardInfo(
            name="Optimistic Scavenger",
            type_line="Creature — Human Scout",
            mana_cost="{W}",
            oracle_text="Eerie",
        ),
        1007: CardInfo(
            name="Boltwave",
            type_line="Sorcery",
            mana_cost="{R}",
            oracle_text="Boltwave deals 3 damage to each opponent.",
        ),
    }
    monkeypatch.setattr("arenamcp.card_lookup.get_card_database", lambda: _DictCardDB(cards))

    def _chunk(
        gsid: int,
        *,
        hand_ids: list[int],
        bf_ids: list[int],
        cmd_ids: list[int],
        stack_ids: list[int],
        objs: list[dict[str, Any]],
    ) -> str:
        msg = {
            "type": "GREMessageType_GameStateMessage",
            "systemSeatIds": [1],
            "gameStateMessage": {
                "gameStateId": gsid,
                "players": [
                    {"systemSeatNumber": 1, "lifeTotal": 25},
                    {"systemSeatNumber": 2, "lifeTotal": 20},
                ],
                "turnInfo": {
                    "turnNumber": 3,
                    "activePlayer": 1,
                    "priorityPlayer": 1,
                    "phase": "Phase_Main1",
                },
                "zones": [
                    {"zoneId": 10, "type": "ZoneType_Hand", "ownerSeatId": 1, "objectInstanceIds": hand_ids},
                    {"zoneId": 20, "type": "ZoneType_Battlefield", "objectInstanceIds": bf_ids},
                    {
                        "zoneId": 30,
                        "type": "ZoneType_Command",
                        "ownerSeatId": 1,
                        "objectInstanceIds": cmd_ids,
                    },
                    {"zoneId": 40, "type": "ZoneType_Stack", "objectInstanceIds": stack_ids},
                ],
                "gameObjects": objs,
            },
        }
        return (
            "[UnityCrossThreadLogger]GreToClientEvent\n"
            + json.dumps({"greToClientEvent": {"greToClientMessages": [msg]}})
            + "\n"
        )

    frames: list[dict[str, Any]] = []
    session = OpenCoachSession(
        on_overlay=frames.append, backend=_StaticLLM("Play Mountain then cast Crucias.")
    )
    monkeypatch.setattr(session.trigger_detector, "check_triggers", lambda *_a, **_kw: [])
    monkeypatch.setattr(
        session.coach, "get_advice", lambda *args, **kwargs: "Play Mountain then cast Crucias."
    )

    objs_initial = [
        {"instanceId": 101, "grpId": 1001, "ownerSeatId": 1, "controllerSeatId": 1, "zoneId": 10},
        {"instanceId": 102, "grpId": 1002, "ownerSeatId": 1, "controllerSeatId": 1, "zoneId": 10},
        {"instanceId": 105, "grpId": 1005, "ownerSeatId": 1, "controllerSeatId": 1, "zoneId": 10},
        {"instanceId": 107, "grpId": 1007, "ownerSeatId": 1, "controllerSeatId": 1, "zoneId": 10},
        {"instanceId": 301, "grpId": 1004, "ownerSeatId": 2, "controllerSeatId": 2, "zoneId": 20},
        {"instanceId": 302, "grpId": 1006, "ownerSeatId": 2, "controllerSeatId": 2, "zoneId": 20},
        {"instanceId": 501, "grpId": 1003, "ownerSeatId": 1, "controllerSeatId": 1, "zoneId": 30},
    ]
    session._on_log_chunk(
        _chunk(
            10,
            hand_ids=[101, 102, 105, 107],
            bf_ids=[301, 302],
            cmd_ids=[501],
            stack_ids=[],
            objs=objs_initial,
        )
    )
    session.request_advice(force=True)
    first = frames[-1]
    assert first["mode"] == "match"
    assert {h["name"] for h in first["match_highlights"]} == {"Mountain", "Crucias, Titan of the Waves"}

    # Step 1 completes (Mountain moves Hand -> Battlefield in same Main 1):
    # overlay MUST advance to CAST Crucias instead of wiping!
    objs_after_land = [
        {"instanceId": 101, "grpId": 1001, "ownerSeatId": 1, "controllerSeatId": 1, "zoneId": 20},
        {"instanceId": 102, "grpId": 1002, "ownerSeatId": 1, "controllerSeatId": 1, "zoneId": 10},
        {"instanceId": 105, "grpId": 1005, "ownerSeatId": 1, "controllerSeatId": 1, "zoneId": 10},
        {"instanceId": 107, "grpId": 1007, "ownerSeatId": 1, "controllerSeatId": 1, "zoneId": 10},
        {"instanceId": 301, "grpId": 1004, "ownerSeatId": 2, "controllerSeatId": 2, "zoneId": 20},
        {"instanceId": 302, "grpId": 1006, "ownerSeatId": 2, "controllerSeatId": 2, "zoneId": 20},
        {"instanceId": 501, "grpId": 1003, "ownerSeatId": 1, "controllerSeatId": 1, "zoneId": 30},
    ]
    session._on_log_chunk(
        _chunk(
            11,
            hand_ids=[102, 105, 107],
            bf_ids=[101, 301, 302],
            cmd_ids=[501],
            stack_ids=[],
            objs=objs_after_land,
        )
    )
    advanced = frames[-1]
    assert advanced["mode"] == "match"
    assert [h["name"] for h in advanced["match_highlights"]] == ["Crucias, Titan of the Waves"]
    assert advanced["match_highlights"][0]["label"] == "CAST"
    assert [c["card"] for c in advanced["match_callouts"]] == ["Crucias, Titan of the Waves"]

    # Step 2 completes (Crucias leaves Command Zone -> Stack): overlay clears cleanly
    objs_after_crucias = [
        *objs_after_land[:-1],
        {"instanceId": 501, "grpId": 1003, "ownerSeatId": 1, "controllerSeatId": 1, "zoneId": 40},
    ]
    session._on_log_chunk(
        _chunk(
            12,
            hand_ids=[102, 105, 107],
            bf_ids=[101, 301, 302],
            cmd_ids=[],
            stack_ids=[501],
            objs=objs_after_crucias,
        )
    )
    assert frames[-1]["mode"] == "none"

    # Bare target spell & face burn callouts + arrows in Open
    monkeypatch.setattr(
        session.coach, "get_advice", lambda *args, **kwargs: "Burst Lightning their Optimistic Scavenger."
    )
    session.request_advice(force=True)
    bare_f = frames[-1]
    assert bare_f["mode"] == "match"
    assert any(h["name"] == "Burst Lightning" and h["label"] == "CAST" for h in bare_f["match_highlights"])
    assert any(
        h["name"] == "Optimistic Scavenger" and h["label"] == "TARGET" for h in bare_f["match_highlights"]
    )
    assert len(bare_f["match_arrows"]) == 1
    assert bare_f["match_arrows"][0]["from_instance_id"] == 105
    assert bare_f["match_arrows"][0]["to_instance_id"] == 302

    monkeypatch.setattr(session.coach, "get_advice", lambda *args, **kwargs: "Cast Boltwave at opponent.")
    session.request_advice(force=True)
    face_f = frames[-1]
    assert face_f["mode"] == "match"
    assert face_f["match_arrows"][0]["to_anchor"] == "opponent_face"
    assert any(
        c["kind"] == "cast" and c["card"] == "Boltwave" and c["target"] == "Opponent"
        for c in face_f["match_callouts"]
    )


# ---------------------------------------------------------------------------
# 11. Phase 5 Open Engine Wiring: Draft Pool Pulse, BO3 Sideboard, Sealed Top-3,
#     Match Decision/Danger Chips & Multipart Steps, and SettingsDialog Calibrator
# ---------------------------------------------------------------------------


def test_open_phase53_draft_pool_pulse_synergy_wheels_and_rationale(monkeypatch, tmp_path: Path) -> None:
    sm = SettingsManager(tmp_path / "settings.json")
    monkeypatch.setattr("arenamcp.open_coach.get_settings", lambda: sm)

    cards = {
        # Drafted pool (5 cards: 3 creatures + 2 spells incl. artifacts & 0 removal -> triggers curve + needs)
        7301: CardInfo(
            name="Clockwork Automaton",
            type_line="Artifact Creature — Construct",
            mana_cost="{2}",
            oracle_text="Whenever another artifact enters under your control, put a +1/+1 counter on Clockwork Automaton.",
            colors=[],
        ),
        7302: CardInfo(
            name="Goblin Tinkerer",
            type_line="Creature — Goblin Artificer",
            mana_cost="{1}{R}",
            oracle_text="When Goblin Tinkerer enters, create a Treasure token.",
            colors=["R"],
        ),
        7303: CardInfo(
            name="Nightblade Rogue",
            type_line="Creature — Human Rogue",
            mana_cost="{2}{B}",
            oracle_text="Menace",
            colors=["B"],
        ),
        7304: CardInfo(
            name="Scrap Salvage",
            type_line="Sorcery",
            mana_cost="{1}{R}",
            oracle_text="Draw two cards, then discard a card.",
            colors=["R"],
        ),
        7305: CardInfo(
            name="Dark Bargain",
            type_line="Instant",
            mana_cost="{3}{B}",
            oracle_text="Look at the top three cards of your library.",
            colors=["B"],
        ),
        # Current pack cards
        7310: CardInfo(
            name="Forged Warblade",
            type_line="Artifact — Equipment",
            mana_cost="{1}{R}",
            oracle_text="Equipped creature gets +2/+0. Equip {1}.",
            colors=["R"],
        ),
        7311: CardInfo(
            name="Late Wheel Trinket",
            type_line="Artifact",
            mana_cost="{1}",
            oracle_text="{T}: Add {C}.",
            colors=[],
        ),
        7312: CardInfo(
            name="Premium Bomb Dragon",
            type_line="Creature — Dragon",
            mana_cost="{3}{R}{R}",
            oracle_text="Flying, haste",
            colors=["R"],
        ),
    }
    stats = {
        "Forged Warblade": DraftStats(
            name="Forged Warblade",
            set_code="TRK",
            gih_wr=0.578,
            alsa=4.1,
            iwd=0.03,
            games_in_hand=5000,
            grade="B+",
        ),
        "Late Wheel Trinket": DraftStats(
            name="Late Wheel Trinket",
            set_code="TRK",
            gih_wr=0.515,
            alsa=11.8,
            iwd=-0.01,
            games_in_hand=4000,
            grade="C-",
        ),
        "Premium Bomb Dragon": DraftStats(
            name="Premium Bomb Dragon",
            set_code="TRK",
            gih_wr=0.642,
            alsa=1.6,
            iwd=0.09,
            games_in_hand=6000,
            grade="A+",
        ),
    }
    monkeypatch.setattr("arenamcp.card_lookup.get_card_database", lambda: _DictCardDB(cards))

    frames: list[dict[str, Any]] = []
    session = OpenCoachSession(
        on_overlay=frames.append,
        backend=_StaticLLM(
            json.dumps(
                {
                    "picks": [{"grp_id": 7312, "reason": "Unbeatable top-end flyer in BR."}],
                    "plan": "Draft aggressive BR artifacts.",
                    "lane": "BR",
                    "needs": ["2-drops", "removal"],
                    "alternative": {"grp_id": 7310, "reason": "Artifact synergy."},
                }
            )
        ),
    )
    session._draft_stats_cache = _DictDraftStats(stats)
    session.draft_state.picked_cards = [7301, 7302, 7303, 7304, 7305]

    session._advise_draft_pack(
        {
            "event_name": "QuickDraft_TRK_20261210",
            "set_code": "TRK",
            "pack_number": 1,
            "pick_number": 2,
            "picks_per_pack": 1,
            "cards_in_pack": [7310, 7311, 7312],
        }
    )

    assert len(frames) >= 2
    phase1 = frames[0]
    phase2 = frames[-1]

    # Both Phase-1 initial and Phase-2 recommended frames carry enriched DraftPoolPulse + synergy + wheels
    for fr in (phase1, phase2):
        pulse = fr["draft_pool_pulse"]
        assert pulse is not None
        assert pulse["total_picked"] == 5
        assert pulse["creatures"] == 3
        assert pulse["spells"] == 2
        assert pulse["lands"] == 0
        assert dict(pulse["curve"])["2"] == 3  # Automaton (2), Tinkerer (2), Salvage (2)
        by_id = {b["grp_id"]: b for b in fr["draft_badges"]}
        assert by_id[7310]["synergy_tag"]  # Artifact synergy with Clockwork Automaton
        assert by_id[7311]["likely_wheels"] is True  # pick 2, ALSA 11.8 >= 9.5
        assert by_id[7312]["likely_wheels"] is False  # pick 2, ALSA 1.6

    assert "removal" in phase2["draft_pool_pulse"]["needs"]
    assert "Unbeatable top-end flyer" in phase2["banner"]["subtitle"]

    # Control: P1P1 with empty picked_cards emits draft_pool_pulse=None
    frames.clear()
    session.draft_state.picked_cards = []
    session._advise_draft_pack(
        {
            "event_name": "QuickDraft_TRK_20261210",
            "set_code": "TRK",
            "pack_number": 1,
            "pick_number": 1,
            "picks_per_pack": 1,
            "cards_in_pack": [7310, 7312],
            "picked_cards": [],
        }
    )
    assert frames[-1]["draft_pool_pulse"] is None


def test_open_phase54_bo3_sideboard_overlay_swaps_live_update_and_clear(monkeypatch) -> None:
    import threading

    cards = {
        3001: CardInfo(
            name="Stock Up",
            type_line="Sorcery",
            mana_cost="{2}{U}",
            oracle_text="Look at the top five cards of your library.",
            colors=["U"],
        ),
        3002: CardInfo(
            name="Island",
            type_line="Basic Land — Island",
            mana_cost="",
            oracle_text="{T}: Add {U}.",
            colors=[],
        ),
        3003: CardInfo(
            name="Swamp",
            type_line="Basic Land — Swamp",
            mana_cost="",
            oracle_text="{T}: Add {B}.",
            colors=[],
        ),
        3004: CardInfo(
            name="Go for the Throat",
            type_line="Instant",
            mana_cost="{1}{B}",
            oracle_text="Destroy target nonartifact creature.",
            colors=["B"],
        ),
        3010: CardInfo(
            name="Cut Down",
            type_line="Instant",
            mana_cost="{B}",
            oracle_text="Destroy target creature with total power and toughness 5 or less.",
            colors=["B"],
        ),
        3011: CardInfo(
            name="Duress",
            type_line="Sorcery",
            mana_cost="{B}",
            oracle_text="Target opponent reveals their hand.",
            colors=["B"],
        ),
        3090: CardInfo(
            name="Monastery Swiftspear",
            type_line="Creature — Human Monk",
            mana_cost="{R}",
            oracle_text="Haste, prowess",
            colors=["R"],
        ),
    }
    monkeypatch.setattr("arenamcp.card_lookup.get_card_database", lambda: _DictCardDB(cards))

    # 60-card maindeck: 4 Stock Up, 32 Go for the Throat, 12 Island, 12 Swamp; 15-card sideboard: 4 Cut Down, 11 Duress
    main_ids = [3001] * 4 + [3004] * 32 + [3002] * 12 + [3003] * 12
    side_ids = [3010] * 4 + [3011] * 11

    sb_emitted = threading.Event()
    frames: list[dict[str, Any]] = []
    advice: list[str] = []

    def _on_overlay(frame: dict[str, Any]) -> None:
        frames.append(frame)
        if frame.get("mode") == "deckbuild":
            sb_emitted.set()

    session = OpenCoachSession(
        on_advice=advice.append,
        on_overlay=_on_overlay,
        backend=_StaticLLM(""),
    )
    monkeypatch.setattr(session.trigger_detector, "check_triggers", lambda *_a, **_kw: [])
    monkeypatch.setattr(
        session.coach,
        "recommend_sideboard",
        lambda main, side, opp, **_kw: (
            "**IN**:\n"
            "- 2x Cut Down — answers early aggro\n"
            "**OUT**:\n"
            "- 2x Stock Up — too slow on the draw\n"
            "**PLAN**:\n"
            "Lower your curve against Mono Red aggro."
        ),
    )

    from arenamcp.gamestate import Player

    session.game_state.match_id = "bo3-match-1"
    session.game_state.game_number = 1
    session.game_state.set_local_seat_id(1, source=2)
    session.game_state.players[1] = Player(seat_id=1, life_total=20)
    session.game_state.players[2] = Player(seat_id=2, life_total=20)
    session.game_state.deck_cards = list(main_ids)
    session.game_state.sideboard_cards = list(side_ids)
    session.game_state.last_game_result = {"winner_seat_id": 2}
    session.game_state.played_cards[2] = [3090]
    session.game_state.pending_decision = "Sideboard"
    session.game_state.decision_context = {"type": "sideboard"}
    session.game_state.publish_snapshot()

    # Trigger sideboarding via _on_log_chunk
    session._on_log_chunk("[UnityCrossThreadLogger]ClientUIEvent {}\n")
    assert sb_emitted.wait(timeout=3.0), "Expected BO3 sideboard overlay frame to be emitted"

    sb_frame = frames[-1]
    assert sb_frame["mode"] == "deckbuild"
    summary = sb_frame["deckbuild_summary"]
    assert summary["variant"] == "sideboard"
    assert summary["target_total"] == 60
    assert summary["current_total"] == 60
    assert summary["to_add"] == 2
    assert summary["to_cut"] == 2
    assert "Game 2 vs Mono Red (On Play)" in summary["matchup_label"]
    assert "+2 Cut Down" in summary["swap_summary"]
    assert "−2 Stock Up" in summary["swap_summary"]
    add_badge = next(b for b in sb_frame["deckbuild_badges"] if b["action"] == "add")
    cut_badge = next(b for b in sb_frame["deckbuild_badges"] if b["action"] == "cut")
    assert add_badge["name"] == "Cut Down" and add_badge["delta"] == 2
    assert "early aggro" in add_badge["reason"]
    assert cut_badge["name"] == "Stock Up" and cut_badge["delta"] == -2
    assert "too slow" in cut_badge["reason"]

    # Another log chunk while still sideboarding must NOT clear the sideboard overlay
    session._on_log_chunk("[UnityCrossThreadLogger]ClientUIEvent {}\n")
    assert frames[-1]["mode"] == "deckbuild"

    # Live DeckSubmit applying the 2 swaps updates sideboard overlay to Ready
    swapped_main = [
        {"cardId": 3001, "quantity": 2},
        {"cardId": 3010, "quantity": 2},
        {"cardId": 3004, "quantity": 32},
        {"cardId": 3002, "quantity": 12},
        {"cardId": 3003, "quantity": 12},
    ]
    swapped_side = [
        {"cardId": 3010, "quantity": 2},
        {"cardId": 3001, "quantity": 2},
        {"cardId": 3011, "quantity": 11},
    ]
    session._on_log_chunk(
        "[UnityCrossThreadLogger]DeckSubmit\n"
        + json.dumps({"Deck": {"MainDeck": swapped_main, "Sideboard": swapped_side}})
        + "\n"
    )
    assert frames[-1]["mode"] == "deckbuild"
    assert frames[-1]["deckbuild_summary"]["to_add"] == 0
    assert frames[-1]["deckbuild_summary"]["to_cut"] == 0
    assert "Ready" in frames[-1]["banner"]["title"]

    # Entering Game 2 (leaving sideboarding) automatically clears the "deckbuild" overlay
    session.game_state.pending_decision = None
    session.game_state.decision_context = None
    session._on_log_chunk(_gre_turn_chunk(1, "Phase_Main1"))
    assert frames[-1]["mode"] == "none"

    # Parser unit checks: inline "+2/-2", verb clauses, and unchanged control
    main_dicts = [{"grp_id": 3001, "name": "Stock Up", "type_line": "Sorcery"}] * 4
    side_dicts = [{"grp_id": 3010, "name": "Cut Down", "type_line": "Instant"}] * 4
    parsed_signed = OpenCoachSession._parse_sideboard_swaps(
        "+2 Cut Down, -2 Stock Up against aggro.", main_dicts, side_dicts
    )
    assert parsed_signed["recommended_main"] == {3001: 2, 3010: 2}

    parsed_verbs = OpenCoachSession._parse_sideboard_swaps(
        "Bring in 2 Cut Down and cut 2 Stock Up.", main_dicts, side_dicts
    )
    assert parsed_verbs["recommended_main"] == {3001: 2, 3010: 2}

    parsed_unchanged = OpenCoachSession._parse_sideboard_swaps(
        "No changes needed — keep the same 60.", main_dicts, side_dicts
    )
    assert parsed_unchanged["recommended_main"] == {3001: 4}


def test_open_phase55_sealed_archetype_options_and_bomb_removal_priority(monkeypatch) -> None:
    cards: dict[int, CardInfo] = {
        9901: CardInfo(
            name="Mountain", type_line="Basic Land — Mountain", mana_cost="", oracle_text="{T}: Add {R}."
        ),
        9902: CardInfo(
            name="Swamp", type_line="Basic Land — Swamp", mana_cost="", oracle_text="{T}: Add {B}."
        ),
        9903: CardInfo(
            name="Island", type_line="Basic Land — Island", mana_cost="", oracle_text="{T}: Add {U}."
        ),
        9904: CardInfo(
            name="Forest", type_line="Basic Land — Forest", mana_cost="", oracle_text="{T}: Add {G}."
        ),
        9905: CardInfo(
            name="Plains", type_line="Basic Land — Plains", mana_cost="", oracle_text="{T}: Add {W}."
        ),
    }
    stats: dict[str, DraftStats] = {}
    pool_ids: list[int] = []

    # Build a rich 3-color Sealed pool (R, B, G) so fallback_deck generates >= 2 distinct archetype options:
    # Red: 1 A+ Bomb + 3 Removal + 10 Creatures
    cards[8500] = CardInfo(
        name="Inferno Sovereign",
        type_line="Creature — Dragon",
        mana_cost="{3}{R}{R}",
        oracle_text="Flying, haste",
        colors=["R"],
    )
    stats["Inferno Sovereign"] = DraftStats(
        name="Inferno Sovereign",
        set_code="TRK",
        gih_wr=0.655,
        alsa=1.3,
        iwd=0.09,
        games_in_hand=5000,
        grade="A+",
    )
    pool_ids.append(8500)
    for i in range(3):
        gid = 8510 + i
        nm = f"Scorching Bolt {i + 1}"
        cards[gid] = CardInfo(
            name=nm,
            type_line="Instant",
            mana_cost="{1}{R}",
            oracle_text="Deal 4 damage to target creature.",
            colors=["R"],
        )
        stats[nm] = DraftStats(
            name=nm, set_code="TRK", gih_wr=0.582, alsa=3.1, iwd=0.04, games_in_hand=5000, grade="B+"
        )
        pool_ids.append(gid)
    for i in range(10):
        gid = 8520 + i
        nm = f"Red Raider {i + 1}"
        cards[gid] = CardInfo(
            name=nm,
            type_line="Creature — Goblin",
            mana_cost="{1}{R}" if i < 5 else "{2}{R}",
            oracle_text="Haste",
            colors=["R"],
        )
        stats[nm] = DraftStats(
            name=nm, set_code="TRK", gih_wr=0.545, alsa=6.2, iwd=0.01, games_in_hand=5000, grade="C+"
        )
        pool_ids.append(gid)

    # Black: 1 A Bomb + 3 Removal + 10 Creatures
    cards[8600] = CardInfo(
        name="Abyssal Overlord",
        type_line="Creature — Demon",
        mana_cost="{3}{B}{B}",
        oracle_text="Flying, lifelink",
        colors=["B"],
    )
    stats["Abyssal Overlord"] = DraftStats(
        name="Abyssal Overlord",
        set_code="TRK",
        gih_wr=0.640,
        alsa=1.5,
        iwd=0.08,
        games_in_hand=5000,
        grade="A",
    )
    pool_ids.append(8600)
    for i in range(3):
        gid = 8610 + i
        nm = f"Clean Murder {i + 1}"
        cards[gid] = CardInfo(
            name=nm,
            type_line="Instant",
            mana_cost="{1}{B}{B}",
            oracle_text="Destroy target creature.",
            colors=["B"],
        )
        stats[nm] = DraftStats(
            name=nm, set_code="TRK", gih_wr=0.575, alsa=3.5, iwd=0.03, games_in_hand=5000, grade="B"
        )
        pool_ids.append(gid)
    for i in range(10):
        gid = 8620 + i
        nm = f"Black Stalker {i + 1}"
        cards[gid] = CardInfo(
            name=nm,
            type_line="Creature — Rogue",
            mana_cost="{1}{B}" if i < 5 else "{2}{B}",
            oracle_text="Menace",
            colors=["B"],
        )
        stats[nm] = DraftStats(
            name=nm, set_code="TRK", gih_wr=0.540, alsa=6.5, iwd=0.0, games_in_hand=5000, grade="C"
        )
        pool_ids.append(gid)

    # Green: 1 A- Bomb + 11 Creatures (creates viable RG / BG alternatives for Top-3 strip)
    cards[8700] = CardInfo(
        name="Primeval Behemoth",
        type_line="Creature — Beast",
        mana_cost="{4}{G}{G}",
        oracle_text="Trample, reach",
        colors=["G"],
    )
    stats["Primeval Behemoth"] = DraftStats(
        name="Primeval Behemoth",
        set_code="TRK",
        gih_wr=0.620,
        alsa=2.0,
        iwd=0.06,
        games_in_hand=5000,
        grade="A-",
    )
    pool_ids.append(8700)
    for i in range(11):
        gid = 8710 + i
        nm = f"Forest Tracker {i + 1}"
        cards[gid] = CardInfo(
            name=nm,
            type_line="Creature — Elf",
            mana_cost="{1}{G}" if i < 5 else "{2}{G}",
            oracle_text="Vigilance",
            colors=["G"],
        )
        stats[nm] = DraftStats(
            name=nm, set_code="TRK", gih_wr=0.538, alsa=6.8, iwd=0.0, games_in_hand=5000, grade="C"
        )
        pool_ids.append(gid)

    monkeypatch.setattr("arenamcp.card_lookup.get_card_database", lambda: _DictCardDB(cards))

    frames: list[dict[str, Any]] = []
    session = OpenCoachSession(
        on_overlay=frames.append,
        backend=_StaticLLM("[BACKEND ERROR] offline"),
    )
    session._draft_stats_cache = _DictDraftStats(stats)
    session.draft_state.is_sealed = True

    session._advise_sealed_pool(pool_ids, "TRK", "Sealed_TRK_20261210")

    deck_frames = [f for f in frames if f["mode"] == "deckbuild"]
    assert deck_frames
    frame = deck_frames[-1]
    summary = frame["deckbuild_summary"]
    assert summary["variant"] == "limited"
    assert summary["target_spells"] > 0
    assert summary["target_lands"] > 0

    # Top-3 Archetype Comparison populated with WR, bombs, removal, lands, and selected flag
    arch_opts = summary["archetype_options"]
    assert len(arch_opts) >= 2
    assert arch_opts[0]["selected"] is True
    assert all(opt["selected"] is False for opt in arch_opts[1:])
    assert arch_opts[0]["avg_gih_wr"] is not None and 0.45 < arch_opts[0]["avg_gih_wr"] < 0.80
    assert arch_opts[0]["bombs"] >= 1
    assert arch_opts[0]["lands"] > 0

    # Add badges sorted Bombs -> Removal -> other cards
    add_badges = [b for b in frame["deckbuild_badges"] if b["action"] == "add"]
    assert add_badges
    role_ranks = [
        0 if b["role_tag"] == "Bomb" else (1 if b["role_tag"] == "Removal" else 2) for b in add_badges
    ]
    assert role_ranks == sorted(role_ranks)
    assert add_badges[0]["role_tag"] == "Bomb"
    assert any(b["role_tag"] == "Removal" for b in add_badges)


def test_open_phase52_match_decision_chips_crackback_danger_and_multipart_steps(monkeypatch) -> None:
    cards = {
        1001: CardInfo(
            name="Mountain", type_line="Basic Land — Mountain", mana_cost="", oracle_text="{T}: Add {R}."
        ),
        1002: CardInfo(
            name="Lightning Strike",
            type_line="Instant",
            mana_cost="{1}{R}",
            oracle_text="Lightning Strike deals 3 damage to any target.",
        ),
        1003: CardInfo(
            name="Sheoldred, the Apocalypse",
            type_line="Legendary Creature — Phyrexian Praetor",
            mana_cost="{2}{B}{B}",
            oracle_text="Deathtouch",
        ),
        1004: CardInfo(
            name="Monastery Swiftspear",
            type_line="Creature — Human Monk",
            mana_cost="{R}",
            oracle_text="Haste, prowess",
        ),
    }
    monkeypatch.setattr("arenamcp.card_lookup.get_card_database", lambda: _DictCardDB(cards))

    frames: list[dict[str, Any]] = []
    session = OpenCoachSession(on_overlay=frames.append, backend=_StaticLLM(""))
    monkeypatch.setattr(session.trigger_detector, "check_triggers", lambda *_a, **_kw: [])

    def _chunk(
        gs_id: int,
        *,
        local_life: int,
        hand_ids: list[int],
        bf_ids: list[int],
        objs: list[dict[str, Any]],
        pending_mulligan: bool = False,
    ) -> str:
        msgs: list[dict[str, Any]] = [
            {
                "type": "GREMessageType_GameStateMessage",
                "systemSeatIds": [1],
                "gameStateMessage": {
                    "gameStateId": gs_id,
                    "players": [
                        {"systemSeatNumber": 1, "lifeTotal": local_life},
                        {"systemSeatNumber": 2, "lifeTotal": 12},
                    ],
                    "turnInfo": {
                        "turnNumber": 4,
                        "activePlayer": 1,
                        "priorityPlayer": 1,
                        "phase": "Phase_Main1",
                    },
                    "zones": [
                        {
                            "zoneId": 10,
                            "type": "ZoneType_Hand",
                            "ownerSeatId": 1,
                            "objectInstanceIds": hand_ids,
                        },
                        {"zoneId": 20, "type": "ZoneType_Battlefield", "objectInstanceIds": bf_ids},
                    ],
                    "gameObjects": objs,
                },
            }
        ]
        if pending_mulligan:
            msgs.append(
                {
                    "type": "GREMessageType_MulliganReq",
                    "systemSeatIds": [1],
                    "mulliganReq": {"mulliganCount": 0},
                }
            )
        return (
            "[UnityCrossThreadLogger]GreToClientEvent\n"
            + json.dumps({"greToClientEvent": {"greToClientMessages": msgs}})
            + "\n"
        )

    base_objs = [
        {"instanceId": 101, "grpId": 1001, "ownerSeatId": 1, "controllerSeatId": 1, "zoneId": 10},
        {"instanceId": 102, "grpId": 1002, "ownerSeatId": 1, "controllerSeatId": 1, "zoneId": 10},
        {
            "instanceId": 201,
            "grpId": 1004,
            "ownerSeatId": 1,
            "controllerSeatId": 1,
            "zoneId": 20,
            "power": {"value": 1},
            "toughness": {"value": 2},
        },
        {
            "instanceId": 301,
            "grpId": 1003,
            "ownerSeatId": 2,
            "controllerSeatId": 2,
            "zoneId": 20,
            "power": {"value": 4},
            "toughness": {"value": 5},
        },
    ]

    # 1. Decision chips: PASS, MODE 2, ENTER TAPPED, and KEEP/MULLIGAN
    session._on_log_chunk(_chunk(10, local_life=18, hand_ids=[101, 102], bf_ids=[201, 301], objs=base_objs))
    for advice_str, expected_kind, expected_label in (
        ("Pass priority and hold Lightning Strike for end step.", "pass", "PASS"),
        ("Choose mode 2: Deal 4 damage to target creature.", "modal", "MODE 2"),
        ("Have Blood Crypt enter tapped to save 2 life.", "land_entry", "ENTER TAPPED"),
    ):
        monkeypatch.setattr(session.coach, "get_advice", lambda *_a, _t=advice_str, **_kw: _t)
        session.request_advice(force=True)
        chip = frames[-1]["decision_chip"]
        assert chip is not None
        assert chip["kind"] == expected_kind
        assert chip["label"] == expected_label

    # Mulligan decision chip
    session._on_log_chunk(
        _chunk(11, local_life=20, hand_ids=[101, 102], bf_ids=[], objs=base_objs[:2], pending_mulligan=True)
    )
    monkeypatch.setattr(session.coach, "get_advice", lambda *_a, **_kw: "Keep this hand — smooth curve.")
    session.request_advice(force=True)
    assert frames[-1]["decision_chip"] is not None
    assert frames[-1]["decision_chip"]["kind"] == "mulligan"
    assert "KEEP" in frames[-1]["decision_chip"]["label"]

    # 2. Danger chip: opponent 4/5 on board at local_life=4 (lethal crackback) vs safe local_life=18 control
    session._on_log_chunk(_chunk(12, local_life=4, hand_ids=[101, 102], bf_ids=[201, 301], objs=base_objs))
    monkeypatch.setattr(
        session.coach,
        "get_advice",
        lambda *_a, **_kw: "Attack with Monastery Swiftspear — watch out for lethal on crackback.",
    )
    session.request_advice(force=True)
    assert frames[-1]["danger_chip"] is not None
    assert frames[-1]["danger_chip"]["accent"] == "crimson"

    session._on_log_chunk(_chunk(13, local_life=18, hand_ids=[101, 102], bf_ids=[201, 301], objs=base_objs))
    monkeypatch.setattr(session.coach, "get_advice", lambda *_a, **_kw: "Attack with Monastery Swiftspear.")
    session.request_advice(force=True)
    assert frames[-1]["danger_chip"] is None

    # 3. Multipart 1->2->3 sequence numbering and step promotion via advance_match_overlay_frame
    monkeypatch.setattr(
        session.coach,
        "get_advice",
        lambda *_a, **_kw: (
            "Play Mountain, then cast Lightning Strike on Sheoldred, the Apocalypse, "
            "then attack with Monastery Swiftspear."
        ),
    )
    session.request_advice(force=True)
    seq_frame = frames[-1]
    assert seq_frame["mode"] == "match"
    hl_by_name = {h["name"]: h for h in seq_frame["match_highlights"]}
    assert hl_by_name["Mountain"]["step_index"] == 1 and hl_by_name["Mountain"]["is_active_step"] is True
    assert (
        hl_by_name["Lightning Strike"]["step_index"] == 2
        and hl_by_name["Lightning Strike"]["is_active_step"] is False
    )
    assert (
        hl_by_name["Monastery Swiftspear"]["step_index"] == 3
        and hl_by_name["Monastery Swiftspear"]["is_active_step"] is False
    )

    # Step 1 completes (Mountain moves Hand -> Battlefield): Step 2 promotes to 1 (active), Step 3 -> 2
    objs_after_land = [
        {"instanceId": 101, "grpId": 1001, "ownerSeatId": 1, "controllerSeatId": 1, "zoneId": 20},
        *base_objs[1:],
    ]
    session._on_log_chunk(
        _chunk(14, local_life=18, hand_ids=[102], bf_ids=[101, 201, 301], objs=objs_after_land)
    )
    step2_frame = frames[-1]
    assert step2_frame["mode"] == "match"
    hl2 = {h["name"]: h for h in step2_frame["match_highlights"]}
    assert "Mountain" not in hl2
    assert hl2["Lightning Strike"]["step_index"] == 1 and hl2["Lightning Strike"]["is_active_step"] is True
    assert (
        hl2["Monastery Swiftspear"]["step_index"] == 2
        and hl2["Monastery Swiftspear"]["is_active_step"] is False
    )

    # Step 2 completes (Lightning Strike leaves hand): Step 3 becomes sole active unnumbered step (step_index=0)
    objs_after_strike = [objs_after_land[0], *base_objs[2:]]
    session._on_log_chunk(
        _chunk(15, local_life=18, hand_ids=[], bf_ids=[101, 201, 301], objs=objs_after_strike)
    )
    step3_frame = frames[-1]
    assert step3_frame["mode"] == "match"
    assert [h["name"] for h in step3_frame["match_highlights"]] == ["Monastery Swiftspear"]
    assert step3_frame["match_highlights"][0]["step_index"] == 0
    assert step3_frame["match_highlights"][0]["is_active_step"] is True


def test_open_settings_dialog_calibrator_and_constructed_diff_cancel_vs_save(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    reset_settings()
    sm = SettingsManager(tmp_path / "settings.json")
    monkeypatch.setattr("arenamcp.desktop.settings_dialog.get_settings", lambda: sm)
    _qapp()

    # Cancel discards calibrated custom grid and constructed_diff toggle
    dlg_cancel = SettingsDialog()
    osw = dlg_cancel.overlay_settings
    osw.constructed_diff_cb.setChecked(True)
    osw._on_grid_calibrated([0.12, 0.18, 0.62, 0.64])
    assert osw.grid_status_label.text() == "Custom calibrated"
    dlg_cancel.reject()
    assert sm.get("overlay_constructed_diff") is False
    assert sm.get("overlay_grid_custom_rect") is None

    # Save persists both calibrated custom grid and constructed_diff toggle
    dlg_save = SettingsDialog()
    osw2 = dlg_save.overlay_settings
    osw2.constructed_diff_cb.setChecked(True)
    osw2._on_grid_calibrated([0.12, 0.18, 0.62, 0.64])
    dlg_save._save_and_close()
    assert sm.get("overlay_constructed_diff") is True
    assert sm.get("overlay_grid_custom_rect") == [0.12, 0.18, 0.62, 0.64]

    # Reset + Save clears overlay_grid_custom_rect back to None on disk
    dlg_reset = SettingsDialog()
    osw3 = dlg_reset.overlay_settings
    assert osw3.grid_status_label.text() == "Custom calibrated"
    osw3._reset_grid_calibration()
    assert osw3.grid_status_label.text() == "Preset default"
    dlg_reset._save_and_close()
    reloaded = SettingsManager(tmp_path / "settings.json")
    assert reloaded.get("overlay_grid_custom_rect") is None
    assert reloaded.get("overlay_constructed_diff") is True


def test_open_parse_sideboard_swaps_hardening_repros() -> None:
    main_dicts = (
        [{"grp_id": 4001, "name": "Shock", "type_line": "Instant"}] * 4
        + [{"grp_id": 4002, "name": "Go for the Throat", "type_line": "Instant"}] * 4
        + [{"grp_id": 4003, "name": "Stock Up", "type_line": "Sorcery"}] * 4
        + [{"grp_id": 4004, "name": "Sheoldred, the Apocalypse", "type_line": "Legendary Creature"}] * 2
    )
    side_dicts = (
        [{"grp_id": 4010, "name": "Cut Down", "type_line": "Instant"}] * 4
        + [{"grp_id": 4011, "name": "Negate", "type_line": "Instant"}] * 3
        + [{"grp_id": 4012, "name": "Duress", "type_line": "Sorcery"}] * 3
        + [{"grp_id": 4013, "name": "Keep Safe", "type_line": "Instant"}] * 2
    )

    # 1. Trailing rationale in parens / em-dash / en-dash / hyphen must NOT match card names inside rationale
    for out_text in (
        "OUT:\n- 2 Shock (keep Go for the Throat instead)",
        "OUT:\n- 2 Shock — keep Go for the Throat instead",
        "OUT:\n- 2 Shock – keep Go for the Throat instead",
        "OUT:\n- 2 Shock - keep Go for the Throat instead",
        "OUT:\n- 2 Shock -- better to keep Go for the Throat",
    ):
        parsed = OpenCoachSession._parse_sideboard_swaps(out_text, main_dicts, side_dicts)
        assert parsed["recommended_main"][4001] == 2, out_text
        assert parsed["recommended_main"][4002] == 4, out_text
        assert "Go for the Throat" in parsed["cut_reasons"].get(4001, ""), out_text

    # 2. Earliest-offset card match in clause head (even without parens/dash) + longest tie-break at same start
    parsed_earliest = OpenCoachSession._parse_sideboard_swaps(
        "OUT:\n- 2 Shock over Go for the Throat\n- 1 Sheoldred, the Apocalypse",
        main_dicts,
        side_dicts,
    )
    assert parsed_earliest["recommended_main"][4001] == 2
    assert parsed_earliest["recommended_main"][4002] == 4
    assert parsed_earliest["recommended_main"][4004] == 1

    # 3. Comma and "and" lists before \d+\s+ without 'x' (and preserving commas inside card names!)
    parsed_lists = OpenCoachSession._parse_sideboard_swaps(
        "IN: 2 Cut Down, 1 Negate and 2 Duress\nOUT: 1 Sheoldred, the Apocalypse, 2 Shock and 2 Stock Up",
        main_dicts,
        side_dicts,
    )
    assert parsed_lists["recommended_main"][4010] == 2
    assert parsed_lists["recommended_main"][4011] == 1
    assert parsed_lists["recommended_main"][4012] == 2
    assert parsed_lists["recommended_main"][4004] == 1
    assert parsed_lists["recommended_main"][4001] == 2
    assert parsed_lists["recommended_main"][4003] == 2

    # 4. Skip negated/keep lines inside sections (including multi-card lists!) AND reset section on blank lines
    parsed_neg_and_blank = OpenCoachSession._parse_sideboard_swaps(
        "OUT:\n"
        "- 2 Shock\n"
        "- Don't cut Go for the Throat\n"
        "- Do not remove Stock Up\n"
        "- Never cut Sheoldred, the Apocalypse\n"
        "- Keep 4 Go for the Throat in the deck\n"
        "- Leave 2 Stock Up and 1 Shock\n"
        "\n"
        "Go for the Throat and Stock Up are both critical in this matchup.",
        main_dicts,
        side_dicts,
    )
    assert parsed_neg_and_blank["recommended_main"][4001] == 2
    assert parsed_neg_and_blank["recommended_main"][4002] == 4
    assert parsed_neg_and_blank["recommended_main"][4003] == 4
    assert parsed_neg_and_blank["recommended_main"][4004] == 2

    # Positive control: literal card named "Keep Safe" IS still parsed inside IN:
    parsed_keep_card = OpenCoachSession._parse_sideboard_swaps(
        "IN:\n- Keep Safe\n",
        main_dicts,
        side_dicts,
    )
    assert parsed_keep_card["recommended_main"][4013] == 1

    # 5. Explicit zero quantities ("+0 Cut Down", "0x Negate", "Negate x0", "0 Duress", "-0 Shock") are skipped
    parsed_zeros_sec = OpenCoachSession._parse_sideboard_swaps(
        "IN:\n- +0 Cut Down\n- 0x Negate\n- Negate x0\n- 0 Duress\nOUT:\n- -0 Shock\n- 0x Stock Up",
        main_dicts,
        side_dicts,
    )
    assert parsed_zeros_sec["recommended_main"] == {4001: 4, 4002: 4, 4003: 4, 4004: 2}

    parsed_zeros_inline = OpenCoachSession._parse_sideboard_swaps(
        "+0 Cut Down, -0 Shock, +2 Negate, -2 Stock Up",
        main_dicts,
        side_dicts,
    )
    assert 4010 not in parsed_zeros_inline["recommended_main"]
    assert parsed_zeros_inline["recommended_main"][4001] == 4
    assert parsed_zeros_inline["recommended_main"][4011] == 2
    assert parsed_zeros_inline["recommended_main"][4003] == 2

    # 6. Negated inline verbs do not trigger false swaps while positive inline verbs still work
    parsed_inline_neg = OpenCoachSession._parse_sideboard_swaps(
        "Don't cut Stock Up; bring in 2 Cut Down and cut 2 Shock.",
        main_dicts,
        side_dicts,
    )
    assert parsed_inline_neg["recommended_main"][4003] == 4
    assert parsed_inline_neg["recommended_main"][4010] == 2
    assert parsed_inline_neg["recommended_main"][4001] == 2
