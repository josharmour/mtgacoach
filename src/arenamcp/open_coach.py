"""Read-only Player.log coaching session orchestrator for MTGA Coach Open.

Connects MTG Arena's local ``Player.log`` to the full Shared Coaching Core:
- Complete GRE game-state tracking and local MTGA/Scryfall card resolution
- Oracle-grounded Deck Playbooks and live multi-turn GamePlan management
- Deterministic combat math, line search, board assessment, and live Outlook
- Smart GameStateTrigger spoken advice and interactive Q&A
- Deep Draft (17Lands + DraftGuidance + DraftAdvisor), Sealed, and Bo3 Sideboard coaching
"""

from __future__ import annotations

import contextlib
import copy
import json
import logging
import re
import threading
import time
from collections import Counter, deque
from collections.abc import Callable
from typing import Any

from arenamcp import card_lookup
from arenamcp.backend_health import LOCAL_FALLBACK_PREFIX, is_backend_error_text
from arenamcp.board_assessment import assess as assess_board
from arenamcp.coach import CoachEngine
from arenamcp.coach_triggers import GameStateTrigger
from arenamcp.draft_advisor import DraftAdvisor
from arenamcp.draft_grades import format_grade_wr, normalize_grade, resolve_card_grade
from arenamcp.draftstate import DraftState, create_draft_handler
from arenamcp.gamestate import GameState, create_game_state_handler
from arenamcp.llm_backend import LLMBackend, create_backend
from arenamcp.outlook import outlook as compute_outlook
from arenamcp.overlay_cues import advance_match_overlay_frame, build_match_overlay_frame
from arenamcp.overlay_deck_diff import (
    build_deckbuild_overlay_frame,
    build_sideboard_overlay_frame,
    normalize_basic_land_name,
)
from arenamcp.overlay_models import (
    OverlayFrame,
    build_draft_overlay_frame,
    build_draft_pool_pulse,
    empty_overlay_frame,
)
from arenamcp.parser import LogParser
from arenamcp.player_names import clean_name
from arenamcp.settings import (
    get_settings,
    normalize_overlay_grid_custom_rect,
    normalize_overlay_grid_layout,
)
from arenamcp.watcher import MTGALogWatcher

logger = logging.getLogger(__name__)


def controlled_turn_state(players: list[dict], turn: dict, local_seat_id: int | None) -> dict[str, bool]:
    """Track turn-control effects (Emrakul, Mindslaver) from GRE PlayerInfo/turnInfo."""
    opponent_controlled = False
    local_controlled = False
    opponent_seats: set[Any] = set()
    for p in players or []:
        seat = p.get("seat_id")
        controller = p.get("controller_seat_id")
        if seat != local_seat_id:
            opponent_seats.add(seat)
        if controller in (None, 0, seat):
            continue
        if seat == local_seat_id:
            local_controlled = True
        elif controller == local_seat_id:
            opponent_controlled = True
    decider = (turn or {}).get("decision_player") or (turn or {}).get("priority_player")
    return {
        "opponent_controlled_by_you": opponent_controlled,
        "you_controlled_by_opponent": local_controlled,
        "deciding_for_opponent": opponent_controlled and decider in opponent_seats,
    }


# Priority order when multiple GameStateTriggers fire on the same log chunk.
_TRIGGER_PRIORITY: tuple[str, ...] = (
    "decision_required",
    "threat_detected",
    "combat_attackers",
    "combat_blockers",
    "stack_spell_opponent",
    "low_life",
    "opponent_low_life",
    "new_turn",
    "priority_gained",
    "opponent_turn",
    "mulligan",
)

_MISSING_PATREON_KEY_MSG = (
    "Enter your Pro trial or Patreon license key in Model & Voice Settings "
    "(or switch to Local Ollama) to enable AI coaching."
)


def _extract_deck_entries(entries: Any) -> list[int]:
    """Expand Arena deck entry lists (``[{"cardId": 1, "quantity": 4}]`` or flat ints) to grp_ids."""
    out: list[int] = []
    if not isinstance(entries, list):
        return out
    i = 0
    # Arena sometimes encodes MainDeck as alternating [grpId, qty, grpId, qty, ...]
    if len(entries) >= 2 and all(isinstance(x, int) for x in entries[:6]) and len(entries) % 2 == 0:
        likely_pairs = all(
            entries[j] > 1000 and 1 <= entries[j + 1] <= 99 for j in range(0, min(len(entries), 10), 2)
        )
        if likely_pairs:
            while i + 1 < len(entries):
                gid = int(entries[i])
                qty = max(1, min(99, int(entries[i + 1])))
                out.extend([gid] * qty)
                i += 2
            return out
    for item in entries:
        if isinstance(item, int) and item > 0:
            out.append(item)
        elif isinstance(item, dict):
            gid = item.get("cardId") or item.get("grpId") or item.get("id")
            qty = item.get("quantity") or item.get("count") or 1
            try:
                gid_i = int(gid)
                qty_i = max(1, min(99, int(qty)))
            except (TypeError, ValueError):
                continue
            if gid_i > 0:
                out.extend([gid_i] * qty_i)
    return out


def _serialize_revealed_cards(revealed: Any) -> list[dict[str, Any]]:
    if not isinstance(revealed, list):
        return []
    out: list[dict[str, Any]] = []
    for entry in revealed:
        if not isinstance(entry, dict):
            continue
        item = dict(entry)
        gid = int(item.get("grp_id") or 0)
        if gid and (not item.get("name") or str(item.get("name", "")).startswith("Unknown")):
            info = card_lookup.enrich_with_oracle_text(gid)
            item["name"] = info.get("name", item.get("name", f"Unknown ({gid})"))
            item.setdefault("type_line", info.get("type_line", ""))
            item.setdefault("mana_cost", info.get("mana_cost", ""))
            item.setdefault("oracle_text", info.get("oracle_text", ""))
        out.append(item)
    return out


def build_coach_snapshot(game_state: GameState) -> dict[str, Any]:
    """Build the Shared Core coaching snapshot dict from ``GameState`` (read-only log state)."""
    game_state.ensure_local_seat_id()
    snap = game_state.get_snapshot()
    turn_info = snap.get("turn_info") or {}
    zones = snap.get("zones") or {}
    players = copy.deepcopy(snap.get("players") or [])

    turn = {
        "turn_number": int(turn_info.get("turn_number", 0) or 0),
        "active_player": int(turn_info.get("active_player", 0) or 0),
        "priority_player": int(turn_info.get("priority_player", 0) or 0),
        "phase": str(turn_info.get("phase") or ""),
        "step": str(turn_info.get("step") or ""),
        "decision_player": int(turn_info.get("decision_player", 0) or 0),
        "pending_combat_steps": list(snap.get("pending_combat_steps") or []),
    }

    battlefield = [o for o in zones.get("battlefield") or [] if o.get("object_kind") != "ABILITY"]
    hand = list(zones.get("my_hand") or [])
    graveyard = list(zones.get("graveyard") or [])
    stack = list(zones.get("stack") or [])
    exile = list(zones.get("exile") or [])
    command = list(zones.get("command") or [])
    library_visible = list(zones.get("library_visible") or [])

    local_seat_id = snap.get("local_seat_id")
    opponent_seat_id = snap.get("opponent_seat_id")

    pending_sel_objects = []
    for obj in snap.get("pending_selection_objects") or []:
        if not isinstance(obj, dict):
            continue
        if obj.get("object_kind") == "ABILITY":
            enriched_ab = card_lookup.enrich_ability(int(obj.get("grp_id") or 0))
            pending_sel_objects.append({**obj, **enriched_ab, "instance_id": obj.get("instance_id")})
        else:
            pending_sel_objects.append(dict(obj))

    public_zones = {
        "battlefield": battlefield,
        "hand": hand,
        "my_hand": hand,
        "graveyard": graveyard,
        "stack": stack,
        "exile": exile,
        "command": command,
        "opponent_hand_count": zones.get("opponent_hand_count", 0),
        "opponent_library_count": zones.get("opponent_library_count"),
        "library_count": zones.get("library_count", "?"),
        "library_count_source": zones.get("library_count_source", "unknown"),
        "library_visible": library_visible,
    }

    hand_coverage = snap.get("hand_coverage") or {}
    return {
        "pending_selection_objects": pending_sel_objects,
        "match_id": snap.get("match_id"),
        "game_number": snap.get("game_number"),
        "opponent_name": snap.get("opponent_name", ""),
        "player_names": dict(snap.get("player_names") or {}),
        "format_name": snap.get("format_name", ""),
        "event_id": snap.get("event_id", ""),
        "deck_name": snap.get("deck_name", ""),
        "arena_deck_id": snap.get("arena_deck_id", ""),
        "turn": turn,
        "players": players,
        "battlefield": battlefield,
        "hand": hand,
        "graveyard": graveyard,
        "stack": stack,
        "exile": exile,
        "command": command,
        "local_seat_id": local_seat_id,
        "opponent_seat_id": opponent_seat_id,
        "controlled_turn": controlled_turn_state(players, turn, local_seat_id),
        "zones": public_zones,
        "pending_decision": snap.get("pending_decision"),
        "decision_context": copy.deepcopy(snap.get("decision_context")),
        "decision_seat_id": snap.get("decision_seat_id"),
        "last_cleared_decision": snap.get("last_cleared_decision"),
        "legal_actions": list(snap.get("legal_actions") or []),
        "legal_actions_raw": copy.deepcopy(snap.get("legal_actions_raw") or []),
        "recent_events": copy.deepcopy(snap.get("recent_events") or []),
        "raw_gre_events": copy.deepcopy(snap.get("raw_gre_events") or []),
        "raw_gre_event_count": snap.get("raw_gre_event_count", 0),
        "last_game_result": snap.get("last_game_result"),
        "commentary_events": copy.deepcopy(snap.get("commentary_events") or []),
        "commentary_source_sequence": snap.get("commentary_source_sequence", 0),
        "deck_cards": list(snap.get("deck_cards") or []),
        "commander_grp_ids": list(snap.get("commander_grp_ids") or []),
        "commander_casts": dict(snap.get("commander_casts") or {}),
        "damage_taken": dict(snap.get("damage_taken") or {}),
        "designations": copy.deepcopy(snap.get("designations") or {}),
        "dungeon_status": copy.deepcopy(snap.get("dungeon_status") or {}),
        "timer_state": copy.deepcopy(snap.get("timer_state") or {}),
        "action_history": copy.deepcopy(snap.get("action_history") or []),
        "sideboard_cards": copy.deepcopy(snap.get("sideboard_cards") or []),
        "revealed_cards": _serialize_revealed_cards(snap.get("revealed_in_opponent_hand")),
        "library_visible": library_visible,
        "hand_complete": bool(hand_coverage.get("complete", False)),
        "hand_count": hand_coverage.get("total_count"),
        "format": snap.get("format", ""),
        "format_profile": snap.get("format_profile"),
    }


def _seat_player(players: list[dict[str, Any]], seat_id: Any, *, is_local: bool) -> dict[str, Any]:
    for p in players:
        if seat_id is not None and p.get("seat_id") == seat_id:
            return p
    for p in players:
        if bool(p.get("is_local")) is is_local:
            return p
    return {}


def build_ui_snapshot(
    coach_snap: dict[str, Any],
    *,
    assessment: Any = None,
    plan_summary: str = "",
    deck_summary: str = "",
) -> dict[str, Any]:
    """Build a compact UI state snapshot for the desktop companion window."""
    players = coach_snap.get("players") or []
    local_seat = coach_snap.get("local_seat_id")
    opp_seat = coach_snap.get("opponent_seat_id")
    you_p = _seat_player(players, local_seat, is_local=True)
    opp_p = _seat_player(players, opp_seat, is_local=False)

    if local_seat is None:
        local_seat = you_p.get("seat_id")
    if opp_seat is None:
        opp_seat = opp_p.get("seat_id")

    names = coach_snap.get("player_names") or {}
    you_name = names.get(local_seat) or names.get(str(local_seat)) or "You"
    opp_name = (
        coach_snap.get("opponent_name") or names.get(opp_seat) or names.get(str(opp_seat)) or "Opponent"
    )

    battlefield = coach_snap.get("battlefield") or []
    you_bf = [c for c in battlefield if (c.get("controller_seat_id") or c.get("owner_seat_id")) == local_seat]
    opp_bf = [c for c in battlefield if (c.get("controller_seat_id") or c.get("owner_seat_id")) == opp_seat]
    command = coach_snap.get("command") or []
    you_cmd = [c for c in command if (c.get("controller_seat_id") or c.get("owner_seat_id")) == local_seat]
    opp_cmd = [c for c in command if (c.get("controller_seat_id") or c.get("owner_seat_id")) == opp_seat]

    zones = coach_snap.get("zones") or {}
    outlook_info: dict[str, Any] = {}
    if assessment is not None:
        raw_out = compute_outlook(assessment)
        if raw_out:
            outlook_info = {
                **raw_out,
                "role": str(getattr(assessment, "role", "") or ""),
                "race": str(getattr(assessment, "race", "") or ""),
                "headline": assessment.headline() if hasattr(assessment, "headline") else "",
                "facts": assessment.facts_line() if hasattr(assessment, "facts_line") else "",
            }

    return {
        "match_id": coach_snap.get("match_id"),
        "format_name": coach_snap.get("format_name", ""),
        "deck_name": coach_snap.get("deck_name", ""),
        "local_seat_id": local_seat,
        "opponent_seat_id": opp_seat,
        "pending_decision": coach_snap.get("pending_decision"),
        "turn": dict(coach_snap.get("turn") or {}),
        "you": {
            "seat_id": local_seat,
            "name": you_name,
            "life": int(you_p.get("life_total", 20) if you_p.get("life_total") is not None else 20),
            "hand": list(coach_snap.get("hand") or []),
            "hand_count": len(coach_snap.get("hand") or []),
            "battlefield": you_bf,
            "command": you_cmd,
            "library_count": zones.get("library_count", "?"),
        },
        "opponent": {
            "seat_id": opp_seat,
            "name": opp_name,
            "life": int(opp_p.get("life_total", 20) if opp_p.get("life_total") is not None else 20),
            "hand_count": int(zones.get("opponent_hand_count") or 0),
            "battlefield": opp_bf,
            "command": opp_cmd,
            "revealed_hand": list(coach_snap.get("revealed_cards") or []),
            "library_count": zones.get("opponent_library_count"),
        },
        "stack": list(coach_snap.get("stack") or []),
        "exile": list(coach_snap.get("exile") or []),
        "outlook": outlook_info,
        "game_plan": plan_summary,
        "deck_playbook": deck_summary,
    }


def format_board_summary(coach_snap: dict[str, Any]) -> str:
    """Format a compact human-readable board summary for diagnostics and debug reports."""
    ui = build_ui_snapshot(coach_snap)
    turn = ui.get("turn") or {}
    you = ui.get("you") or {}
    opp = ui.get("opponent") or {}

    def _fmt_card(c: dict[str, Any]) -> str:
        name = str(c.get("name") or "Unknown")
        power = c.get("power")
        tough = c.get("toughness")
        pt = f" {power}/{tough}" if power is not None and tough is not None else ""
        tapped = " (T)" if c.get("is_tapped") else ""
        return f"{name}{pt}{tapped}"

    phase = str(turn.get("phase") or "").removeprefix("Phase_")
    opp_lib = opp.get("library_count")
    opp_lib_str = f", deck: {opp_lib}" if opp_lib is not None else ""
    lines = [
        f"Turn {turn.get('turn_number', 0)} · {phase}",
        f"You ({you.get('name', 'You')}): {you.get('life', 20)} (hand: {you.get('hand_count', 0)}, deck: {you.get('library_count', '?')})",
        f"Opponent ({opp.get('name', 'Opponent')}): {opp.get('life', 20)} (hand: {opp.get('hand_count', 0)}{opp_lib_str})",
    ]
    hand_cards = you.get("hand") or []
    if hand_cards:
        lines.append("Hand: " + ", ".join(_fmt_card(c) for c in hand_cards))
    you_bf = you.get("battlefield") or []
    if you_bf:
        lines.append("Your Board: " + ", ".join(_fmt_card(c) for c in you_bf))
    opp_bf = opp.get("battlefield") or []
    if opp_bf:
        lines.append("Opp Board: " + ", ".join(_fmt_card(c) for c in opp_bf))
    if you.get("command"):
        lines.append("Your Command: " + ", ".join(_fmt_card(c) for c in you["command"]))
    if opp.get("command"):
        lines.append("Opp Command: " + ", ".join(_fmt_card(c) for c in opp["command"]))
    if ui.get("stack"):
        lines.append("Stack: " + ", ".join(_fmt_card(c) for c in ui["stack"]))
    if ui.get("pending_decision"):
        lines.append(f"Decision: {ui['pending_decision']}")
    return "\n".join(lines)


def get_zones_debug_summary(game_state: GameState) -> list[dict[str, Any]]:
    """Return a compact list of raw GRE zones tracked by ``GameState`` for debug reports."""
    rows: list[dict[str, Any]] = []
    with game_state._state_lock:
        for z in sorted(game_state.zones.values(), key=lambda zone: zone.zone_id):
            rows.append(
                {
                    "zone_id": z.zone_id,
                    "type": getattr(z.zone_type, "value", str(z.zone_type)),
                    "owner_seat_id": z.owner_seat_id,
                    "object_count": len(z.object_instance_ids),
                }
            )
    return rows


class OpenCoachSession:
    """Read-only log-following coaching session backed by the full Shared Core."""

    def __init__(
        self,
        *,
        on_advice: Callable[[str], None] | None = None,
        on_state: Callable[[dict[str, Any]], None] | None = None,
        on_status: Callable[[str], None] | None = None,
        on_overlay: Callable[[dict[str, Any]], None] | None = None,
        log_path: str | None = None,
        backend: LLMBackend | None = None,
    ) -> None:
        self._on_advice = on_advice
        self._on_state = on_state
        self._on_status = on_status
        self._on_overlay = on_overlay

        self._lock = threading.RLock()
        self._advice_lock = threading.Lock()
        self._recent_llm_calls: deque[dict[str, Any]] = deque(maxlen=25)
        self._last_advice: str = ""
        self._last_trigger_key: tuple[Any, ...] | None = None
        self._last_own_main1_key: tuple[Any, ...] | None = None
        self._last_combat_step_sig: tuple[Any, ...] | None = None
        self._active_advice_window: tuple[Any, ...] | None = None
        self._active_advice_cancel: threading.Event | None = None
        self._pending_trigger: dict[str, Any] | None = None
        self._prev_coach_snap: dict[str, Any] = {}
        self._analyzed_deck_identity: str = ""
        self._last_draft_pack_key: tuple[Any, ...] | None = None
        self._last_completed_pool_key: tuple[int, ...] | None = None
        self._last_sideboard_key: tuple[Any, ...] | None = None
        self._draft_stats_cache: Any | None = None
        self._overlay_seq: int = 0
        self._last_overlay_mode: str = "none"
        self._last_overlay_frame: dict[str, Any] = empty_overlay_frame().to_dict()
        self._match_overlay_context: tuple[Any, ...] | None = None
        self._match_overlay_state: dict[str, Any] | None = None
        self._match_overlay_frame: OverlayFrame | None = None
        self._was_draft_active: bool = False
        self._was_deckbuilding: bool = False
        self._limited_build_generation: int = 0
        self._active_limited_build: dict[str, Any] | None = None
        self._logged_limited_main: Counter[int] | None = None
        self._logged_limited_sideboard: Counter[int] | None = None
        self._last_deckbuild_signature: tuple[Any, ...] | None = None
        self._sideboard_overlay_gen: int = 0
        self._active_sideboard_overlay: dict[str, Any] | None = None
        self._was_sideboarding: bool = False
        self._running = False

        self.game_state = GameState()
        self.draft_state = DraftState()
        self.trigger_detector = GameStateTrigger()
        self.parser = LogParser()

        self._explicit_backend: bool = backend is not None
        self._backend: LLMBackend | None = backend
        if self._backend is None:
            try:
                self._backend = create_backend()
            except Exception as exc:
                logger.info("Initial LLM backend not configured yet: %s", exc)
                self._backend = LLMBackend(base_url="http://localhost:11434/v1", model="qwen3:8b")

        self.coach = CoachEngine(backend=self._backend)
        self._apply_settings_to_coach()
        self._draft_advisor = DraftAdvisor(self._backend)

        self._wire_parser_handlers()
        self.watcher = MTGALogWatcher(log_path=log_path, callback=self._on_log_chunk)

    def _apply_settings_to_coach(self) -> None:
        try:
            s = get_settings()
            self.coach.advice_style = str(s.get("advice_style", "quick") or "quick")
        except Exception:
            self.coach.advice_style = "quick"

    def _wire_parser_handlers(self) -> None:
        gs_handler = create_game_state_handler(self.game_state)
        draft_handler = create_draft_handler(self.draft_state)

        def _default_handler(event_type: str, payload: dict[str, Any]) -> None:
            draft_handler(event_type, payload)
            if isinstance(payload, dict) and self._looks_like_deck_payload(payload):
                self._handle_deck_event(payload)

        self.parser.register_handler("GreToClientEvent", gs_handler)
        self.parser.register_handler("MatchCreated", self._handle_match_room_event)
        self.parser.register_handler("MatchGameRoomStateChangedEvent", self._handle_match_room_event)
        self.parser.register_handler("ClientToMatchServiceMessage", self._handle_match_room_event)
        self.parser.register_handler("EventSetDeckV3", self._handle_deck_event)
        self.parser.set_default_handler(_default_handler)

    @staticmethod
    def _looks_like_deck_payload(payload: dict[str, Any]) -> bool:
        if "greToClientEvent" in payload:
            return False
        if any(
            key in payload for key in ("MainDeck", "mainDeck", "Deck", "deck", "CourseDeck", "courseDeck")
        ):
            return True
        course = payload.get("Course")
        if isinstance(course, dict) and ("CourseDeck" in course or "courseDeck" in course):
            return True
        raw_req = payload.get("request")
        if isinstance(raw_req, dict):
            return any(key in raw_req for key in ("MainDeck", "mainDeck", "Deck", "deck"))
        if isinstance(raw_req, str):
            return any(tok in raw_req for tok in ("MainDeck", "mainDeck", '"Deck"', '"deck"'))
        return False

    # ── Lifecycle & configuration ──

    def start(self) -> None:
        with self._lock:
            if self._running:
                return
            self._running = True
        self._emit_status(f"Watching MTG Arena log: {self.watcher.log_path}")
        self.watcher.start()

    def stop(self) -> None:
        with self._lock:
            self._running = False
            self._was_draft_active = False
            self._last_draft_pack_key = None
            self._last_combat_step_sig = None
            self._pending_trigger = None
            active_cancel = self._active_advice_cancel
        if active_cancel is not None:
            active_cancel.set()
        if hasattr(self._backend, "abort_all"):
            self._backend.abort_all()
        elif hasattr(self._backend, "abort_tactical"):
            self._backend.abort_tactical()
        self._clear_limited_build_state()
        self._clear_sideboard_overlay_state()
        self._clear_overlay()
        try:
            self.watcher.stop()
        except Exception as exc:
            logger.debug("Watcher stop failed: %s", exc)

    def set_backend(self, backend: LLMBackend) -> None:
        with self._lock:
            self._backend = backend
            self.coach._backend = backend
            self._draft_advisor = DraftAdvisor(backend)
            if self.coach._game_plan_mgr is not None:
                self.coach._game_plan_mgr._backend = backend
            self._last_trigger_key = None
            self._last_own_main1_key = None
            self._last_combat_step_sig = None
            self._pending_trigger = None
        self._apply_settings_to_coach()
        self._emit_status(f"Model updated: {backend.provider_name} ({backend.model})")

    def set_advice_style(self, style: str) -> None:
        clean = str(style or "quick").strip().lower()
        self.coach.advice_style = clean

    # ── Log ingestion & event handlers ──

    def apply_gre_event(self, payload: dict[str, Any]) -> None:
        """Feed a parsed GreToClientEvent dict directly (useful in tests and replays)."""
        create_game_state_handler(self.game_state)(payload)

    def apply_match_room_event(self, payload: dict[str, Any]) -> None:
        """Feed a parsed MatchGameRoomStateChangedEvent/MatchCreated dict directly."""
        self._handle_match_room_event(payload)

    def _handle_deck_event(self, payload: dict[str, Any]) -> None:
        if not isinstance(payload, dict):
            return
        root = payload
        # Arena sometimes wraps DeckSubmit / EventSetDeck payloads inside a JSON-encoded "request" field.
        raw_req = payload.get("request")
        if isinstance(raw_req, str) and raw_req.strip().startswith("{"):
            try:
                parsed_req = json.loads(raw_req)
                if isinstance(parsed_req, dict):
                    root = parsed_req
            except ValueError:
                pass
        elif isinstance(raw_req, dict):
            root = raw_req
        if isinstance(root.get("Course"), dict) and (
            "CourseDeck" in root["Course"] or "courseDeck" in root["Course"]
        ):
            root = root["Course"]

        deck_obj = (
            root.get("Deck") or root.get("deck") or root.get("CourseDeck") or root.get("courseDeck") or root
        )
        summary = root.get("Summary") or root.get("summary") or root.get("CourseDeckSummary") or {}
        if isinstance(summary, dict):
            name = summary.get("Name") or summary.get("name")
            deck_id = summary.get("DeckId") or summary.get("deckId")
            if name:
                self.game_state.deck_name = str(name)
            if deck_id:
                self.game_state.arena_deck_id = str(deck_id)
        if isinstance(deck_obj, dict):
            raw_main = deck_obj.get("MainDeck")
            if raw_main is None:
                raw_main = deck_obj.get("mainDeck")
            raw_side = deck_obj.get("Sideboard")
            if raw_side is None:
                raw_side = deck_obj.get("sideboard")
            raw_cmd = deck_obj.get("CommandZone")
            if raw_cmd is None:
                raw_cmd = deck_obj.get("commandZone")

            main = _extract_deck_entries(raw_main)
            side = _extract_deck_entries(raw_side)
            cmd = _extract_deck_entries(raw_cmd)
            with self.game_state._state_lock:
                if main:
                    self.game_state.deck_cards = main
                if side:
                    self.game_state.sideboard_cards = side
                if cmd:
                    self.game_state.commander_grp_ids = list(dict.fromkeys(cmd))
                self.game_state._published_snapshot = self.game_state._build_raw_snapshot_locked()

            # Live Limited deckbuilder or BO3 sideboard sync from DeckSubmit / EventSetDeckV3
            if raw_main is not None or raw_side is not None:
                should_refresh = False
                should_refresh_sb = False
                with self._lock:
                    in_limited_build = (
                        self._active_limited_build is not None
                        or self.draft_state.is_building
                        or self.draft_state.is_sealed
                    )
                    if in_limited_build:
                        if raw_main is not None:
                            main_counter = Counter(main)
                            self._logged_limited_main = main_counter
                            self.draft_state.editor_main_deck = dict(main_counter)
                        if raw_side is not None:
                            self._logged_limited_sideboard = Counter(side)
                        should_refresh = self._active_limited_build is not None
                    elif self._active_sideboard_overlay is not None:
                        should_refresh_sb = True
                if should_refresh:
                    self._emit_active_deckbuild_overlay()
                elif should_refresh_sb:
                    self._refresh_active_sideboard_overlay()

    def _handle_match_room_event(self, payload: dict[str, Any]) -> None:
        if not isinstance(payload, dict):
            return
        event_payload = payload.get("matchGameRoomStateChangedEvent") or payload
        if not isinstance(event_payload, dict):
            return

        room_info = event_payload.get("gameRoomInfo") or {}
        if not isinstance(room_info, dict):
            room_info = {}
        config = room_info.get("gameRoomConfig") or {}
        if not isinstance(config, dict):
            config = {}

        state_type = str(room_info.get("stateType") or "")
        match_id = (
            config.get("matchId")
            or room_info.get("matchId")
            or event_payload.get("matchId")
            or payload.get("matchId")
        )
        participants = (
            config.get("reservedPlayers") or room_info.get("players") or event_payload.get("players") or []
        )
        if not isinstance(participants, list):
            participants = []

        seat_id = (
            config.get("systemSeatId")
            or event_payload.get("systemSeatId")
            or event_payload.get("systemSeatNumber")
            or event_payload.get("localPlayerSeatId")
            or payload.get("systemSeatId")
            or payload.get("systemSeatNumber")
            or payload.get("localPlayerSeatId")
        )

        # Capture deck cards if carried in ClientToMatchServiceMessage connect payload
        connect_resp = payload.get("connectResp") or event_payload.get("connectResp")
        if isinstance(connect_resp, dict):
            deck_msg = connect_resp.get("deckMessage") or {}
            if isinstance(deck_msg, dict):
                main = _extract_deck_entries(deck_msg.get("deckCards"))
                side = _extract_deck_entries(deck_msg.get("sideboardCards"))
                cmd = _extract_deck_entries(deck_msg.get("commanderCards"))
                with self.game_state._state_lock:
                    if main:
                        self.game_state.deck_cards = main
                    if side:
                        self.game_state.sideboard_cards = side
                    if cmd:
                        self.game_state.commander_grp_ids = list(dict.fromkeys(cmd))

        if state_type == "MatchGameRoomStateType_MatchCompleted":
            self._clear_sideboard_overlay_state()
            self._clear_overlay(only_modes=("match", "deckbuild"))

        if match_id and self.game_state.match_id != match_id:
            if state_type != "MatchGameRoomStateType_MatchCompleted":
                if self.game_state.match_id is not None:
                    logger.info("New match detected (%s); resetting coaching state.", match_id)
                    self.game_state.reset()
                    self._reset_match_trackers()
                self.game_state.note_game_identity(str(match_id))
                if self.draft_state.is_active:
                    self.draft_state.is_active = False
                if self.draft_state.is_building:
                    self.draft_state.is_building = False
                if self.draft_state.is_sealed:
                    self.draft_state.is_sealed = False
                with self._lock:
                    self._was_draft_active = False
                    self._last_draft_pack_key = None
                self._clear_limited_build_state()
                self._clear_sideboard_overlay_state()
                self._clear_overlay(only_modes=("draft", "deckbuild", "match"))
            self.game_state.match_id = str(match_id)

        if seat_id is not None:
            try:
                self.game_state.set_local_seat_id(int(seat_id), source=2)
            except (TypeError, ValueError):
                pass

        event_id = (
            config.get("eventId")
            or room_info.get("eventId")
            or event_payload.get("eventId")
            or payload.get("eventId")
            or next((p.get("eventId") for p in participants if isinstance(p, dict) and p.get("eventId")), "")
        )
        if event_id:
            self.game_state.event_id = str(event_id)
            self.game_state.format_name = str(event_id).replace("_", " ").replace("Play ", "").strip()

        opp_name = self._select_opponent_name(participants, self.game_state.local_seat_id)
        if opp_name:
            self.game_state.opponent_name = opp_name

        if participants:
            self.game_state.record_player_names(self.game_state.match_id, participants)

        self.game_state.publish_snapshot()

    @staticmethod
    def _select_opponent_name(participants: list[Any], local_seat: int | None) -> str:
        for p in participants or []:
            if not isinstance(p, dict):
                continue
            seat = p.get("systemSeatId") or p.get("seatId")
            if local_seat is not None and seat == local_seat:
                continue
            raw = p.get("playerName") or p.get("screenName") or ""
            cleaned = clean_name(raw)
            if cleaned:
                return cleaned
        return ""

    def _reset_match_trackers(self) -> None:
        with self._lock:
            self.trigger_detector = GameStateTrigger()
            self._last_trigger_key = None
            self._last_own_main1_key = None
            self._last_combat_step_sig = None
            self._pending_trigger = None
            active_cancel = self._active_advice_cancel
            self._prev_coach_snap = {}
            self._analyzed_deck_identity = ""
            self._last_sideboard_key = None
            self._match_overlay_context = None
            self._match_overlay_state = None
            self._match_overlay_frame = None
            if self.coach._game_plan_mgr is not None:
                self.coach._game_plan_mgr.reset()
        if active_cancel is not None:
            active_cancel.set()
        if hasattr(self._backend, "abort_tactical"):
            self._backend.abort_tactical()
        self._clear_sideboard_overlay_state()
        self._clear_overlay(only_modes=("match", "deckbuild"))

    def _on_log_chunk(self, chunk: str) -> None:
        try:
            self.parser.process_chunk(chunk)
        except Exception as exc:
            logger.debug("Log parser error: %s", exc)
            return

        # 1) Draft & Sealed coaching
        self._maybe_handle_draft_updates()

        # 2) Gameplay coaching
        coach_snap = build_coach_snapshot(self.game_state)
        turn_num = int((coach_snap.get("turn") or {}).get("turn_number") or 0)
        pending = coach_snap.get("pending_decision")

        if turn_num <= 0 and not pending:
            return

        # Cancel any in-flight automatic advice whose turn/phase/step/decision already moved on.
        with self._lock:
            active_win = self._active_advice_window
            active_cancel = self._active_advice_cancel
        if active_win is not None and active_cancel is not None and not active_cancel.is_set():
            if self._is_advice_window_stale(active_win, coach_snap):
                active_cancel.set()
                if hasattr(self._backend, "abort_tactical"):
                    self._backend.abort_tactical()

        is_sideboard = self._is_sideboard_decision(coach_snap)

        # Entering live gameplay clears any lingering or in-flight draft/deckbuild overlay
        # (preserving an active BO3 sideboard overlay while still sideboarding),
        # and advancing turn/phase/decision clears stale match callouts.
        with self._lock:
            had_sideboard_to_clear = (not is_sideboard) and (
                self._was_sideboarding or self._active_sideboard_overlay is not None
            )
            had_limited_activity = (
                self._was_draft_active
                or self._was_deckbuilding
                or self._last_draft_pack_key is not None
                or self._active_limited_build is not None
                or (not is_sideboard and self._last_overlay_mode in ("draft", "deckbuild"))
                or (is_sideboard and self._last_overlay_mode == "draft")
            )
            if had_limited_activity:
                self._was_draft_active = False
                self._last_draft_pack_key = None
            if is_sideboard:
                self._was_sideboarding = True
        if had_sideboard_to_clear:
            self._clear_sideboard_overlay_state()
            self._clear_overlay(only_modes=("deckbuild",))
        if had_limited_activity:
            self._clear_limited_build_state()
            self._clear_overlay(only_modes=("draft",) if is_sideboard else ("draft", "deckbuild"))
        if is_sideboard and self._last_overlay_mode == "match":
            self._clear_overlay(only_modes=("match",))
        elif not is_sideboard and self._last_overlay_mode == "match":
            cur_ctx = self._match_context_key(coach_snap)
            with self._lock:
                prev_ctx = self._match_overlay_context
                prev_state = self._match_overlay_state
                prev_frame = self._match_overlay_frame
            if coach_snap.get("last_game_result") and not pending:
                self._clear_overlay(only_modes=("match",))
            elif prev_ctx is not None and cur_ctx != prev_ctx:
                advanced = (
                    advance_match_overlay_frame(
                        prev_frame,
                        prev_state,
                        coach_snap,
                        seq=self._next_overlay_seq(),
                        expires_at=prev_frame.expires_at,
                    )
                    if prev_frame is not None and prev_state is not None
                    else None
                )
                if advanced is not None:
                    with self._lock:
                        self._match_overlay_context = cur_ctx
                        self._match_overlay_state = copy.deepcopy(coach_snap)
                        self._match_overlay_frame = advanced
                    self._emit_overlay_frame(advanced)
                else:
                    self._clear_overlay(only_modes=("match",))

        assessment = self._safe_assess(coach_snap)
        self._emit_ui_state(coach_snap, assessment=assessment)

        # Background Deck Playbook + CardFacts prefetch (once per deck identity)
        self._maybe_start_deck_analysis(coach_snap)

        # Background GamePlan refresh
        self._maybe_refresh_game_plan(coach_snap)

        # Bo3 Sideboarding advice
        if is_sideboard:
            self._maybe_advise_sideboard(coach_snap)
            self._prev_coach_snap = coach_snap
            return

        # Smart triggers
        prev_snap = self._prev_coach_snap
        triggers = list(self.trigger_detector.check_triggers(prev_snap, coach_snap))
        if (coach_snap.get("turn") or {}).get("pending_combat_steps"):
            # Clear consumed combat steps so subsequent chunks in Step_DeclareBlock /
            # Step_CombatDamage / Step_EndCombat never re-fire stale combat triggers.
            self.game_state.clear_pending_combat_steps()
        self._prev_coach_snap = coach_snap

        turn = coach_snap.get("turn") or {}
        prev_turn = prev_snap.get("turn") or {}
        local_seat = coach_snap.get("local_seat_id")
        is_your_turn = bool(local_seat and turn.get("active_player") == local_seat)
        has_priority = bool(
            local_seat
            and (turn.get("priority_player") == local_seat or turn.get("decision_player") == local_seat)
        )
        curr_phase = str(turn.get("phase") or "")
        prev_phase = str(prev_turn.get("phase") or "")
        prev_turn_num = int(prev_turn.get("turn_number") or 0)
        has_stack = bool(coach_snap.get("stack"))

        # Drop already-passed combat triggers when the current step already moved past them.
        curr_step_now = str(turn.get("step") or "")
        if "combat_blockers" in triggers and (
            "Combat" not in curr_phase
            or any(m in curr_step_now for m in ("CombatDamage", "FirstStrikeDamage", "EndCombat"))
        ):
            triggers = [t for t in triggers if t != "combat_blockers"]
        if "combat_attackers" in triggers and (
            "Combat" not in curr_phase
            or any(
                m in curr_step_now for m in ("DeclareBlock", "CombatDamage", "FirstStrikeDamage", "EndCombat")
            )
        ):
            triggers = [t for t in triggers if t != "combat_attackers"]

        # Filter noisy/premature `new_turn` triggers:
        # - Opponent's turn start should not prompt "Your turn just started (Main 1)".
        # - Own-turn Beginning phase (Untap/Upkeep/Draw) without a pending decision or stack waits for Main 1.
        if "new_turn" in triggers and local_seat is not None:
            if not is_your_turn:
                triggers = [t for t in triggers if t != "new_turn"]
            elif "Beginning" in curr_phase and not pending and not has_stack:
                triggers = [t for t in triggers if t != "new_turn"]

        # Guarantee own-turn Main 1 fires once you have priority/decision when entering Main 1
        # from an earlier phase (e.g. Beginning/Upkeep/Draw) or gaining Main 1 priority.
        in_own_main1 = is_your_turn and "Main1" in curr_phase and (has_priority or bool(pending))
        if in_own_main1:
            main1_key = (coach_snap.get("match_id"), coach_snap.get("game_number"), turn_num)
            with self._lock:
                seen_main1 = main1_key == self._last_own_main1_key
            if not seen_main1 and "new_turn" not in triggers:
                entered_from_other_phase = prev_turn_num > 0 and "Main1" not in prev_phase
                if entered_from_other_phase or "priority_gained" in triggers:
                    triggers.append("new_turn")

        curr_step = str(turn.get("step") or "")
        is_combat_decl_step = ("DeclareBlock" in curr_step) or ("DeclareAttack" in curr_step)
        if not is_combat_decl_step:
            with self._lock:
                self._last_combat_step_sig = None

        if triggers:
            primary = self._pick_primary_trigger(triggers)
            pending_norm = self._normalize_match_decision(pending)
            mull_sig = self._mulligan_signature(coach_snap)
            tkey = (
                coach_snap.get("match_id"),
                coach_snap.get("game_number"),
                turn.get("turn_number"),
                turn.get("priority_player"),
                turn.get("phase"),
                curr_step,
                pending_norm,
                primary,
                mull_sig,
            )
            # In Step_DeclareBlock / Step_DeclareAttack, Arena often emits back-to-back GRE
            # chunks that switch the trigger label between combat_blockers / combat_attackers,
            # decision_required, and priority_gained on the exact same combat step & board.
            # Deduplicate on the combat step + board/stack signature so we never speak twice.
            dedup_combat_step = (
                is_combat_decl_step
                and primary in ("combat_attackers", "combat_blockers", "decision_required", "priority_gained")
                and (not pending_norm or self._is_same_combat_step_decision(curr_step, pending_norm))
            )
            combat_sig = self._combat_step_signature(coach_snap) if dedup_combat_step else None
            with self._lock:
                if tkey == self._last_trigger_key:
                    return
                if combat_sig is not None and combat_sig == self._last_combat_step_sig:
                    self._last_trigger_key = tkey
                    return
                self._last_trigger_key = tkey
                if combat_sig is not None:
                    self._last_combat_step_sig = combat_sig
                if in_own_main1:
                    self._last_own_main1_key = (
                        coach_snap.get("match_id"),
                        coach_snap.get("game_number"),
                        turn_num,
                    )

            threat = (
                copy.deepcopy(self.trigger_detector._last_threat) if primary == "threat_detected" else None
            )
            threading.Thread(
                target=self.request_advice,
                kwargs={"force": False, "trigger": primary, "threat": threat},
                daemon=True,
                name="open-coach-trigger",
            ).start()

    # ── Assessment, UI state, Playbook & GamePlan helpers ──

    def _safe_assess(self, coach_snap: dict[str, Any]) -> Any:
        try:
            if int((coach_snap.get("turn") or {}).get("turn_number") or 0) > 0:
                return assess_board(coach_snap)
        except Exception as exc:
            logger.debug("Board assessment skipped: %s", exc)
        return None

    def _compact_plan_summary(self, coach_snap: dict[str, Any]) -> str:
        mgr = self.coach._game_plan_mgr
        if mgr is None:
            return ""
        try:
            step = mgr.current_step(coach_snap)
            plan = mgr.current()
            if plan is not None:
                parts: list[str] = []
                win_cond = getattr(plan, "primary_win_condition", "") or getattr(plan, "win_plan", "")
                if win_cond:
                    parts.append(str(win_cond).strip())
                if step:
                    parts.append(f"Next: {str(step).strip()}")
                if parts:
                    return " · ".join(parts)[:220]
            text = mgr.plan_text()
            if text:
                return str(text).splitlines()[0].strip()[:220]
        except Exception:
            pass
        return ""

    def _compact_deck_summary(self) -> str:
        pb = getattr(self.coach, "_deck_playbook", None)
        if pb is not None:
            data = getattr(pb, "data", None)
            if isinstance(data, dict):
                arch = str(data.get("archetype") or data.get("deck_type") or "").strip()
                plan = str(data.get("game_plan") or data.get("primary_plan") or "").strip()
                if arch and plan:
                    return f"{arch} — {plan}"[:200]
                if arch or plan:
                    return (arch or plan)[:200]
        strat = getattr(self.coach, "_deck_strategy", None)
        if strat:
            first = str(strat).strip().splitlines()[0].strip()
            return first[:200]
        return ""

    def _emit_ui_state(self, coach_snap: dict[str, Any], *, assessment: Any = None) -> None:
        if self._on_state is None:
            return
        ui_snap = build_ui_snapshot(
            coach_snap,
            assessment=assessment,
            plan_summary=self._compact_plan_summary(coach_snap),
            deck_summary=self._compact_deck_summary(),
        )
        try:
            self._on_state(ui_snap)
        except Exception as exc:
            logger.debug("on_state callback failed: %s", exc)

    def _emit_current_ui_state(self) -> None:
        snap = build_coach_snapshot(self.game_state)
        self._emit_ui_state(snap, assessment=self._safe_assess(snap))

    def _maybe_start_deck_analysis(self, coach_snap: dict[str, Any]) -> None:
        if self._missing_patreon_key_message() is not None:
            return
        try:
            settings = get_settings()
            if not settings.get("auto_deck_strategy", True):
                return
            license_key = str(settings.get("license_key") or "").strip()
        except Exception:
            license_key = ""

        deck_cards = coach_snap.get("deck_cards") or []
        if len(deck_cards) < 15:
            return

        try:
            from arenamcp.deck_strategy import deck_identity

            identity = deck_identity(coach_snap)
        except Exception:
            return
        if not identity:
            return

        with self._lock:
            if identity == self._analyzed_deck_identity:
                return
            self._analyzed_deck_identity = identity

        if license_key:
            try:
                from arenamcp.card_facts.client import prefetch_grp_ids

                prefetch_grp_ids(deck_cards)
            except Exception as exc:
                logger.debug("CardFacts prefetch skipped: %s", exc)

        snap_copy = copy.deepcopy(coach_snap)

        def _run_playbook() -> None:
            try:
                self._emit_status("Analyzing deck playbook in background…")
                self.coach.analyze_deck(snap_copy)
                self._emit_current_ui_state()
            except Exception as exc:
                logger.debug("Background deck analysis failed: %s", exc)

        threading.Thread(target=_run_playbook, daemon=True, name="open-coach-playbook").start()

    def _maybe_refresh_game_plan(self, coach_snap: dict[str, Any]) -> None:
        if self._missing_patreon_key_message() is not None:
            return
        if hasattr(self._backend, "is_foreground_busy") and self._backend.is_foreground_busy():
            return
        try:
            if not get_settings().get("auto_game_plan", True):
                return
        except Exception:
            pass
        if int((coach_snap.get("turn") or {}).get("turn_number") or 0) <= 0:
            return
        mgr = self.coach._ensure_game_plan_mgr()
        if mgr is None:
            return
        try:
            mgr.request_reform(coach_snap, on_updated=self._emit_current_ui_state)
        except Exception as exc:
            logger.debug("GamePlan refresh skipped: %s", exc)

    # ── Gameplay advice & interactive Q&A ──

    def _missing_patreon_key_message(self) -> str | None:
        if (
            self._backend is not None
            and self._backend._is_online
            and not str(self._backend.api_key or "").strip()
        ):
            return _MISSING_PATREON_KEY_MSG
        if not self._explicit_backend:
            try:
                s = get_settings()
                if (
                    str(s.get("provider") or "").strip().lower() == "mtgacoach"
                    and not str(s.get("license_key") or "").strip()
                ):
                    return _MISSING_PATREON_KEY_MSG
            except Exception:
                pass
        return None

    def _spawn_pending_drain(self) -> None:
        threading.Thread(
            target=self._drain_pending_trigger,
            daemon=True,
            name="open-coach-trigger-drain",
        ).start()

    def _drain_pending_trigger(self) -> None:
        with self._lock:
            queued = self._pending_trigger
            self._pending_trigger = None
        if queued is None:
            return
        self.request_advice(
            force=False,
            trigger=queued.get("trigger"),
            threat=queued.get("threat"),
        )

    def _pick_primary_trigger(self, triggers: list[str]) -> str:
        for name in _TRIGGER_PRIORITY:
            if name in triggers:
                return name
        return triggers[0]

    def request_advice(
        self,
        *,
        force: bool = False,
        trigger: str | None = None,
        threat: dict[str, Any] | None = None,
    ) -> str:
        """Generate spoken tactical advice for the current game state."""
        missing_key_msg = self._missing_patreon_key_message()
        if missing_key_msg is not None:
            self._emit_status(missing_key_msg)
            return missing_key_msg

        coach_snap = build_coach_snapshot(self.game_state)
        turn_num = int((coach_snap.get("turn") or {}).get("turn_number") or 0)
        if not force and turn_num <= 0 and not coach_snap.get("pending_decision"):
            return ""
        if turn_num <= 0 and not coach_snap.get("pending_decision") and not coach_snap.get("hand"):
            msg = "Waiting for an active MTG Arena match in Player.log."
            self._emit_status(msg)
            return msg

        if not self._advice_lock.acquire(blocking=force):
            # Another advice call is in flight — queue the latest trigger so it runs
            # immediately on the fresh GameState once the current call finishes.
            if trigger is not None:
                with self._lock:
                    self._pending_trigger = {"trigger": trigger, "threat": copy.deepcopy(threat)}
                if not self._advice_lock.acquire(blocking=False):
                    return ""
                with self._lock:
                    queued = self._pending_trigger
                    self._pending_trigger = None
                if queued is None:
                    self._advice_lock.release()
                    return ""
                trigger = queued.get("trigger")
                threat = queued.get("threat")
            else:
                return ""

        if force:
            with self._lock:
                self._pending_trigger = None

        current_trigger = trigger
        current_threat = threat
        current_forced = force
        is_first_pass = True
        last_clean = ""
        try:
            while True:
                if not is_first_pass:
                    missing_key_msg = self._missing_patreon_key_message()
                    if missing_key_msg is not None:
                        self._emit_status(missing_key_msg)
                        return missing_key_msg
                coach_snap = build_coach_snapshot(self.game_state)
                turn_num = int((coach_snap.get("turn") or {}).get("turn_number") or 0)
                if not current_forced and turn_num <= 0 and not coach_snap.get("pending_decision"):
                    break
                is_first_pass = False

                before_window = self._decision_window(coach_snap)
                backend = self._backend
                cancel_ev: threading.Event | None = None
                if not current_forced:
                    cancel_ev = threading.Event()
                    with self._lock:
                        self._active_advice_window = before_window
                        self._active_advice_cancel = cancel_ev
                    if hasattr(backend, "set_tactical_cancel_event"):
                        backend.set_tactical_cancel_event(cancel_ev)

                started = time.perf_counter()
                fg_ctx = (
                    backend.foreground_priority()
                    if hasattr(backend, "foreground_priority")
                    else contextlib.nullcontext()
                )
                try:
                    self._apply_settings_to_coach()
                    model_label = getattr(backend, "model", "") or "model"
                    self._emit_status(f"Thinking ({model_label})…")
                    style = getattr(self.coach, "advice_style", "quick")
                    # On local single-slot models, omitting full unseen library deck_cards on routine
                    # turn advice avoids dumping 100-card Brawl lists + draw odds (4K+ uncached tokens
                    # per turn) into Ollama; keep deck_cards for library-search/scry/surveil decisions,
                    # Q&A, and hosted Pro.
                    advice_snap = coach_snap
                    if getattr(backend, "prompt_profile", "") == "local_compact" and coach_snap.get(
                        "deck_cards"
                    ):
                        dec_ctx = coach_snap.get("decision_context")
                        if not isinstance(dec_ctx, dict):
                            dec_ctx = {}
                        raw_ctx = dec_ctx.get("context_raw")
                        alt_raw = dec_ctx.get("raw")
                        dec_header = " ".join(
                            str(v or "")
                            for v in (
                                dec_ctx.get("type"),
                                dec_ctx.get("context"),
                                raw_ctx.get("groupContext") if isinstance(raw_ctx, dict) else raw_ctx,
                                alt_raw.get("groupContext") if isinstance(alt_raw, dict) else "",
                                coach_snap.get("pending_decision"),
                            )
                        ).lower()
                        is_library_decision = any(
                            tok in dec_header for tok in ("search", "library", "tutor", "scry", "surveil")
                        )
                        if not is_library_decision:
                            advice_snap = {**coach_snap, "deck_cards": []}
                    with fg_ctx:
                        advice = self.coach.get_advice(
                            advice_snap,
                            trigger=current_trigger,
                            style=style,
                            threat=current_threat,
                            narration_mode="advisor",
                        )
                    elapsed_ms = int((time.perf_counter() - started) * 1000)
                    clean = str(advice or "").strip().removeprefix(LOCAL_FALLBACK_PREFIX).strip()

                    stale_drop = False
                    if not current_forced:
                        live_snap = build_coach_snapshot(self.game_state)
                        stale_drop = bool(
                            (cancel_ev is not None and cancel_ev.is_set())
                            or self._is_advice_window_stale(before_window, live_snap)
                        )
                    if stale_drop:
                        logger.debug(
                            "Dropping stale %s advice (%s -> %s)",
                            current_trigger or "advice",
                            before_window,
                            self._decision_window(live_snap),
                        )
                        last_clean = ""
                    else:
                        self._record_llm_call(
                            kind=current_trigger or ("manual" if current_forced else "advice"),
                            advice=clean,
                            elapsed_ms=elapsed_ms,
                            error=clean if is_backend_error_text(clean) else "",
                        )
                        if clean and not is_backend_error_text(clean):
                            self._emit_advice(clean)
                            self._emit_match_overlay(coach_snap, clean)
                            self._emit_status(f"Ready ({elapsed_ms / 1000:.1f}s)")
                        elif clean:
                            self._emit_status(clean)
                        last_clean = clean
                except Exception as exc:
                    elapsed_ms = int((time.perf_counter() - started) * 1000)
                    if cancel_ev is not None and cancel_ev.is_set():
                        logger.debug("Cancelled stale advice request: %s", exc)
                        last_clean = ""
                    else:
                        err = f"Advice error: {exc}"
                        self._record_llm_call(
                            kind=current_trigger or "advice",
                            advice="",
                            elapsed_ms=elapsed_ms,
                            error=str(exc),
                        )
                        self._emit_status(err)
                        logger.warning("Advice request failed: %s", exc)
                        last_clean = ""
                finally:
                    if cancel_ev is not None:
                        with self._lock:
                            if self._active_advice_cancel is cancel_ev:
                                self._active_advice_cancel = None
                                self._active_advice_window = None
                        if hasattr(backend, "set_tactical_cancel_event"):
                            backend.set_tactical_cancel_event(None)

                with self._lock:
                    queued = self._pending_trigger
                    self._pending_trigger = None
                if queued is None:
                    break
                current_trigger = queued.get("trigger")
                current_threat = queued.get("threat")
                current_forced = False
            return last_clean
        finally:
            self._advice_lock.release()
            with self._lock:
                still_pending = self._pending_trigger is not None
            if still_pending:
                self._spawn_pending_drain()

    def ask_question(self, question: str) -> str:
        """Answer a free-form player question about the current board, deck, or outs."""
        q = str(question or "").strip()
        if not q:
            return ""
        missing_key_msg = self._missing_patreon_key_message()
        if missing_key_msg is not None:
            self._emit_status(missing_key_msg)
            return missing_key_msg
        coach_snap = build_coach_snapshot(self.game_state)
        try:
            with self._advice_lock:
                started = time.perf_counter()
                backend = self._backend
                fg_ctx = (
                    backend.foreground_priority()
                    if hasattr(backend, "foreground_priority")
                    else contextlib.nullcontext()
                )
                try:
                    self._apply_settings_to_coach()
                    model_label = getattr(backend, "model", "") or "model"
                    self._emit_status(f"Thinking ({model_label})…")
                    style = getattr(self.coach, "advice_style", "quick")
                    with fg_ctx:
                        answer = self.coach.get_advice(
                            coach_snap,
                            question=q,
                            style=style,
                            narration_mode="advisor",
                        )
                    elapsed_ms = int((time.perf_counter() - started) * 1000)
                    clean = str(answer or "").strip()
                    self._record_llm_call(
                        kind="question",
                        question=q,
                        advice=clean,
                        elapsed_ms=elapsed_ms,
                        error=clean if is_backend_error_text(clean) else "",
                    )
                    if clean and not is_backend_error_text(clean):
                        self._emit_advice(clean)
                        self._emit_match_overlay(coach_snap, clean)
                        self._emit_status(f"Ready ({elapsed_ms / 1000:.1f}s)")
                    elif clean:
                        self._emit_status(clean)
                    return clean
                except Exception as exc:
                    elapsed_ms = int((time.perf_counter() - started) * 1000)
                    self._record_llm_call(
                        kind="question", question=q, advice="", elapsed_ms=elapsed_ms, error=str(exc)
                    )
                    self._emit_status(f"Question failed: {exc}")
                    return ""
        finally:
            with self._lock:
                still_pending = self._pending_trigger is not None
            if still_pending:
                self._spawn_pending_drain()

    def repeat_last_advice(self) -> str:
        if self._last_advice:
            self._emit_advice(self._last_advice)
        else:
            self._emit_status("No advice yet to repeat.")
        return self._last_advice

    # ── Draft, Sealed, and Bo3 Sideboard coaching ──

    def _get_draft_stats(self) -> Any:
        if self._draft_stats_cache is None:
            from arenamcp.draftstats import DraftStatsCache

            self._draft_stats_cache = DraftStatsCache()
        return self._draft_stats_cache

    def _maybe_handle_draft_updates(self) -> None:
        ds = self.draft_state
        if ds.is_active and ds.cards_in_pack:
            pack_key = (ds.event_name, ds.pack_number, ds.pick_number, tuple(ds.cards_in_pack))
            with self._lock:
                self._was_draft_active = True
                if pack_key == self._last_draft_pack_key:
                    return
                self._last_draft_pack_key = pack_key
            self._clear_limited_build_state()
            pack_snapshot = {
                "event_name": ds.event_name,
                "set_code": ds.set_code,
                "pack_number": ds.pack_number,
                "pick_number": ds.pick_number,
                "picks_per_pack": ds.picks_per_pack,
                "cards_in_pack": list(ds.cards_in_pack),
                "picked_cards": list(ds.picked_cards),
                "pack_key": pack_key,
            }
            threading.Thread(
                target=self._advise_draft_pack,
                args=(pack_snapshot,),
                daemon=True,
                name="open-coach-draft",
            ).start()
            return

        if self._was_draft_active and (not ds.is_active or not ds.cards_in_pack):
            with self._lock:
                self._was_draft_active = False
                self._last_draft_pack_key = None
            self._clear_overlay(only_modes=("draft",))

        if ds.is_sealed and ds.sealed_pool and not ds.sealed_analyzed:
            ds.sealed_analyzed = True
            with self._lock:
                self._was_deckbuilding = True
                build_gen = self._limited_build_generation
            pool_ids = list(ds.sealed_pool)
            set_code = ds.set_code
            event_name = ds.event_name
            threading.Thread(
                target=self._advise_sealed_pool,
                args=(pool_ids, set_code, event_name),
                kwargs={"build_gen": build_gen},
                daemon=True,
                name="open-coach-sealed",
            ).start()
            return

        if not ds.is_active and (ds.is_building or len(ds.last_completed_pool) >= 30):
            pool_ids = list(ds.last_completed_pool or ds.picked_cards)
            if pool_ids:
                pool_key = tuple(pool_ids)
                should_build = False
                build_gen = 0
                with self._lock:
                    if ds.is_building:
                        self._was_deckbuilding = True
                    if pool_key != self._last_completed_pool_key:
                        self._last_completed_pool_key = pool_key
                        should_build = True
                        build_gen = self._limited_build_generation
                if should_build:
                    threading.Thread(
                        target=self._advise_limited_build,
                        args=(pool_ids, ds.set_code, ds.event_name),
                        kwargs={"build_gen": build_gen},
                        daemon=True,
                        name="open-coach-limited-build",
                    ).start()
                    return

        if self._active_limited_build is not None:
            if ds.is_building or ds.is_sealed:
                self._emit_active_deckbuild_overlay()
                return
            if self._was_deckbuilding and self._last_overlay_mode == "deckbuild":
                self._clear_limited_build_state()
                self._clear_overlay(only_modes=("deckbuild",))

    @staticmethod
    def _infer_pool_lane(pool_cards: list[dict[str, Any]]) -> str:
        """Infer a rough 2-color lane from drafted pool once >= 3 colored picks exist."""
        if len(pool_cards) < 3:
            return ""
        counts: Counter[str] = Counter()
        for card in pool_cards:
            raw_colors = card.get("colors") or ()
            for col in raw_colors:
                c = str(col).strip().upper()
                if c in "WUBRG":
                    counts[c] += 1
        if len(counts) < 2:
            return ""
        top_two = [c for c, _ in counts.most_common(2)]
        return "".join(c for c in "WUBRG" if c in top_two)

    @staticmethod
    def _extract_role_tag(info: dict[str, Any]) -> str:
        explicit = info.get("role_tag")
        if isinstance(explicit, str) and explicit.strip():
            return explicit.strip()[:20]
        role_val = info.get("limited_role") or info.get("role")
        if isinstance(role_val, dict):
            # Reviewed limited_roles.with_role() schema:
            # {"roles": [...], "removal": "hard"|"soft"|"none", "archetypes": [{"colors": ..., "role": ...}]}
            roles_list = role_val.get("roles")
            if isinstance(roles_list, (list, tuple)):
                for item in roles_list:
                    text = str(item or "").strip()
                    if text:
                        return text[:20]
            removal = str(role_val.get("removal") or "").strip()
            if removal and removal.lower() not in ("none", "unknown", "false", "n/a"):
                return (removal if "removal" in removal.lower() else f"{removal} removal")[:20]
            archetypes = role_val.get("archetypes")
            if isinstance(archetypes, (list, tuple)):
                for entry in archetypes:
                    if isinstance(entry, dict):
                        arch_role = str(entry.get("role") or "").strip()
                        if arch_role:
                            return arch_role[:20]
            for key in ("role", "tag", "archetype", "category"):
                if role_val.get(key):
                    return str(role_val[key]).strip()[:20]
            return ""
        if isinstance(role_val, str):
            return role_val.strip()[:20]
        return ""

    def _advise_draft_pack(self, pack_snapshot: dict[str, Any]) -> str:
        from arenamcp import draft_guidance
        from arenamcp.card_facts.limited_roles import reviewed_event_set, with_role
        from arenamcp.draft_eval import format_pick_recommendation

        started = time.perf_counter()
        set_code = str(pack_snapshot.get("set_code") or "")
        event_name = str(pack_snapshot.get("event_name") or "")
        pack_number = int(pack_snapshot.get("pack_number") or 1)
        pick_number = int(pack_snapshot.get("pick_number") or 1)
        picks_per_pack = int(pack_snapshot.get("picks_per_pack") or 1)
        pack_ids = list(pack_snapshot.get("cards_in_pack") or [])
        raw_picked = pack_snapshot.get("picked_cards")
        picked_ids = list(raw_picked if raw_picked is not None else self.draft_state.picked_cards)
        pack_key = pack_snapshot.get("pack_key")

        role_set = reviewed_event_set(event_name, set_code)
        draft_stats = self._get_draft_stats()
        grid_layout, custom_bounds = self._overlay_grid_settings()

        def _enrich_draft_card(gid: int) -> dict[str, Any]:
            base = dict(card_lookup.get_card_info(gid) or {})
            if not base.get("type_line") or not base.get("oracle_text"):
                oracle_info = card_lookup.enrich_with_oracle_text(gid) or {}
                for field in (
                    "name",
                    "type_line",
                    "mana_cost",
                    "oracle_text",
                    "colors",
                    "cmc",
                    "related_faces",
                ):
                    if oracle_info.get(field) and not base.get(field):
                        base[field] = oracle_info[field]
            # Avoid a default cmc=0 shadowing an explicit non-zero mana_cost during curve computation.
            raw_cost = str(base.get("mana_cost") or "").strip()
            if base.get("cmc") in (0, 0.0) and raw_cost and raw_cost not in ("{0}", "{X}", "{X}{X}"):
                base.pop("cmc", None)
            enriched = with_role(base, role_set)
            enriched["grp_id"] = gid
            return enriched

        pair_stats: Any = None
        fmt_context: Any = None
        if set_code:
            try:
                pair_stats = draft_stats.get_color_pair_stats(set_code)
                fmt_context = draft_guidance.format_context_from_pair_stats(pair_stats)
            except Exception as exc:
                logger.debug("Color pair stats unavailable: %s", exc)

        def _is_current_draft_pack() -> bool:
            if pack_key is None:
                return True
            with self._lock:
                return self._was_draft_active and self._last_draft_pack_key == pack_key

        # Enrich pack cards in Arena's exact display order and emit instant grid badges
        # BEFORE running LLM advice so grades, GIH WR, synergy, wheels & pool pulse appear at t=0ms.
        pack_infos: list[dict[str, Any]] = []
        pack_stats: list[Any] = []
        for idx, gid in enumerate(pack_ids):
            info = _enrich_draft_card(gid)
            info["pack_index"] = idx
            st = (
                draft_stats.get_draft_rating(info["name"], set_code)
                if set_code and info.get("name")
                else None
            )
            pack_stats.append(st)
            if st is not None:
                st_wr = getattr(st, "gih_wr", None)
                st_grade = getattr(st, "grade", "")
                st_z = getattr(st, "z_score", None)
                resolved_grade, resolved_z = resolve_card_grade(
                    st_wr, explicit_grade=st_grade, explicit_z=st_z
                )
                info["gih_wr"] = st_wr
                info["grade"] = resolved_grade
                info["z_score"] = resolved_z
                info["alsa"] = getattr(st, "alsa", None)
                info["iwd"] = getattr(st, "iwd", None)
            else:
                info.setdefault("grade", "")
            info["role_tag"] = self._extract_role_tag(info)
            pack_infos.append(info)

        pool: list[dict[str, Any]] = []
        pool_stats: list[Any] = []
        for gid in picked_ids:
            p_info = _enrich_draft_card(gid)
            st = (
                draft_stats.get_draft_rating(p_info["name"], set_code)
                if set_code and p_info.get("name")
                else None
            )
            p_info["role_tag"] = self._extract_role_tag(p_info)
            pool.append(p_info)
            pool_stats.append(st)

        initial_lane = self._infer_pool_lane(pool)
        if not _is_current_draft_pack():
            return ""
        initial_frame = build_draft_overlay_frame(
            pack_infos,
            pick_two=picks_per_pack >= 2,
            lane_colors=initial_lane,
            set_code=set_code,
            pack_number=pack_number,
            pick_number=pick_number,
            layout=grid_layout,
            custom_bounds=custom_bounds,
            picked_cards=pool,
            seq=self._next_overlay_seq(),
        )
        self._emit_overlay_frame(initial_frame)

        eval_map: dict[int, Any] = {}
        evaluations: list[Any] = []
        try:
            pool_norm = [
                draft_guidance.normalize_card(p_info, stats=st)
                for p_info, st in zip(pool, pool_stats, strict=False)
            ]
            pack_norm = [
                draft_guidance.normalize_card(c_info, stats=st)
                for c_info, st in zip(pack_infos, pack_stats, strict=False)
            ]
            evaluations = draft_guidance.evaluate_pack(
                pack=pack_norm,
                pool=pool_norm,
                pick_number=pick_number,
                pack_number=pack_number,
                fmt=fmt_context,
            )
            eval_map = {ev.grp_id: ev for ev in evaluations}
        except Exception as exc:
            logger.debug("Draft guidance scoring fallback: %s", exc)

        for info in pack_infos:
            ev = eval_map.get(info["grp_id"])
            if ev is not None:
                if info.get("gih_wr") is None and getattr(ev, "gih_wr_pct", None):
                    info["gih_wr"] = ev.gih_wr_pct / 100.0
                    grade, z_val = resolve_card_grade(info["gih_wr"], explicit_grade=info.get("grade", ""))
                    info["grade"] = grade
                    info["z_score"] = z_val
                info["composite_score"] = ev.score
                info["pick_reason"] = ev.reasons[0] if ev.reasons else ""
                info["all_reasons"] = list(ev.reasons)
                info["tier"] = ev.tier
                info["best_pair"] = ev.lane
                info["wheel_probability"] = ev.wheel_probability

        cards = sorted(
            pack_infos,
            key=lambda c: float(c.get("composite_score") or c.get("gih_wr") or 0.0),
            reverse=True,
        )

        fallback_rows = [
            {
                "grp_id": c["grp_id"],
                "name": c.get("name", f"Card {c['grp_id']}"),
                "score": c.get("composite_score", 0.0),
                "tier": c.get("tier", ""),
                "reason": c.get("pick_reason", ""),
                "reasons": c.get("all_reasons", []),
            }
            for c in cards
        ]
        fallback_result: dict[str, Any] = {
            "picks": [c["grp_id"] for c in cards[:picks_per_pack]],
            "pick_names": [c.get("name", "") for c in cards[:picks_per_pack]],
            "evaluations": fallback_rows,
            "reason": cards[0].get("pick_reason", "") if cards else "",
            "reasoning_source": "heuristic",
        }
        pack_dict = {
            "event_name": event_name,
            "set_code": set_code,
            "pack_number": pack_number,
            "pick_number": pick_number,
            "picks_per_pack": picks_per_pack,
            "cards": cards,
            "picked_cards": pool,
        }

        try:
            rec = self._draft_advisor.recommend(pack_dict, fallback_result)
        except Exception as exc:
            logger.debug("DraftAdvisor failed, using deterministic guidance: %s", exc)
            rec = fallback_result

        # Emit updated draft overlay highlighting Coach's #1 pick (and #2 in PickTwo)
        rec_picks: list[int] = []
        for raw_pick in rec.get("picks") or []:
            try:
                gid_i = int(raw_pick["grp_id"] if isinstance(raw_pick, dict) else raw_pick)
            except (KeyError, TypeError, ValueError):
                continue
            if gid_i > 0:
                rec_picks.append(gid_i)
        if not rec_picks and cards:
            rec_picks = [c["grp_id"] for c in cards[:picks_per_pack]]

        is_pick_two = picks_per_pack >= 2 or len(rec_picks) >= 2
        runner_up_id: int | None = None
        alt_obj = rec.get("alternative")
        if isinstance(alt_obj, dict) and alt_obj.get("grp_id"):
            try:
                runner_up_id = int(alt_obj["grp_id"])
            except (TypeError, ValueError):
                runner_up_id = None
        if runner_up_id is None and not is_pick_two and len(cards) >= 2:
            primary_id = rec_picks[0] if rec_picks else 0
            runner_up_id = next((c["grp_id"] for c in cards if c["grp_id"] != primary_id), None)

        pick_reasons: dict[int, str] = {}
        for item in [*(rec.get("recommendations") or ()), *(rec.get("picks") or ())]:
            if isinstance(item, dict) and item.get("grp_id") and item.get("reason"):
                try:
                    gid_r = int(item["grp_id"])
                    if gid_r > 0 and gid_r not in pick_reasons:
                        pick_reasons[gid_r] = str(item["reason"]).strip()[:80]
                except (TypeError, ValueError):
                    pass
        rec_reason = str(rec.get("reason") or rec.get("summary") or "").strip()
        if rec_picks and rec_reason and rec_picks[0] not in pick_reasons:
            pick_reasons[rec_picks[0]] = rec_reason[:80]
        for c in pack_infos:
            if c["grp_id"] not in pick_reasons and c.get("pick_reason"):
                pick_reasons[c["grp_id"]] = str(c["pick_reason"])[:80]

        final_lane = str(rec.get("lane") or "").strip().upper() or initial_lane
        final_splash = str(rec.get("splash") or "").strip().upper()
        archetype_label = ""
        if final_lane:
            archetype_label = final_lane
            if isinstance(pair_stats, dict):
                ps = pair_stats.get(final_lane)
                ps_wr = getattr(ps, "win_rate", None) if ps is not None else None
                if isinstance(ps_wr, (int, float)) and ps_wr > 0:
                    archetype_label = f"{final_lane} ({ps_wr * 100:.1f}% WR)"

        if not _is_current_draft_pack():
            return ""
        rec_needs_raw = rec.get("needs") if isinstance(rec.get("needs"), (list, tuple)) else None
        clean_rec_needs = [str(n).strip() for n in (rec_needs_raw or ()) if str(n or "").strip()]
        phase2_pulse = (
            build_draft_pool_pulse(pool, lane=final_lane, needs=clean_rec_needs)
            if pool and clean_rec_needs
            else None
        )
        grid_layout, custom_bounds = self._overlay_grid_settings()
        recommended_frame = build_draft_overlay_frame(
            pack_infos,
            recommended_ids=rec_picks,
            runner_up_id=runner_up_id,
            pick_reasons=pick_reasons,
            pick_two=is_pick_two,
            lane_colors=final_lane,
            splash_colors=final_splash,
            archetype_label=archetype_label,
            set_code=set_code,
            pack_number=pack_number,
            pick_number=pick_number,
            layout=grid_layout,
            custom_bounds=custom_bounds,
            picked_cards=pool,
            pool_pulse=phase2_pulse,
            seq=self._next_overlay_seq(),
        )
        self._emit_overlay_frame(recommended_frame)

        spoken = self._format_draft_advice(
            rec,
            cards,
            pack_number,
            pick_number,
            format_pick_recommendation,
            evaluations,
            picks_per_pack=picks_per_pack,
        )
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        self._record_llm_call(
            kind=f"draft_p{pack_number}p{pick_number}", advice=spoken, elapsed_ms=elapsed_ms
        )
        if spoken:
            self._emit_advice(spoken)
        return spoken

    @staticmethod
    def _format_draft_advice(
        rec: dict[str, Any],
        cards: list[dict[str, Any]],
        pack_number: int,
        pick_number: int,
        format_pick_recommendation: Callable[..., str],
        evaluations: list[Any],
        *,
        picks_per_pack: int = 1,
    ) -> str:
        by_id = {c["grp_id"]: c for c in cards}
        picks = rec.get("picks") or []
        pick_labels: list[str] = []
        for raw_pick in picks:
            gid = raw_pick["grp_id"] if isinstance(raw_pick, dict) and "grp_id" in raw_pick else raw_pick
            if gid not in by_id:
                continue
            card = by_id[gid]
            name = str(card.get("name") or gid)
            stat = format_grade_wr(card.get("grade"), card.get("gih_wr"), style="spoken")
            pick_labels.append(f"{name} ({stat})" if stat else name)
        if not pick_labels and rec.get("pick_names"):
            pick_labels = [str(n) for n in rec["pick_names"] if n]
        reason = str(rec.get("reason") or rec.get("summary") or "").strip()
        plan = str(rec.get("plan") or "").strip()
        if pick_labels:
            pick_str = " and ".join(pick_labels)
            parts = [f"Pack {pack_number} Pick {pick_number}: Take {pick_str}."]
            if reason:
                parts.append(reason)
            if plan and plan.lower() not in reason.lower():
                parts.append(plan)
            return " ".join(parts)
        if evaluations:
            try:
                return format_pick_recommendation(evaluations, pack_number, pick_number, picks_per_pack)
            except Exception:
                pass
        return ""

    def _enrich_limited_pool(
        self,
        pool_ids: list[int],
        set_code: str,
        event_name: str,
    ) -> list[dict[str, Any]]:
        from arenamcp.card_facts.limited_roles import reviewed_event_set, with_role

        role_set = reviewed_event_set(event_name, set_code)
        draft_stats = self._get_draft_stats()
        pool: list[dict[str, Any]] = []
        for gid in pool_ids:
            info = with_role(card_lookup.get_card_info(gid), role_set)
            info["grp_id"] = gid
            if set_code and info.get("name"):
                st = draft_stats.get_draft_rating(info["name"], set_code)
                if st is not None:
                    st_wr = getattr(st, "gih_wr", None)
                    grade, z_val = resolve_card_grade(
                        st_wr,
                        explicit_grade=getattr(st, "grade", ""),
                        explicit_z=getattr(st, "z_score", None),
                    )
                    info["gih_wr"] = st_wr
                    info["grade"] = grade
                    info["z_score"] = z_val
                    info["alsa"] = getattr(st, "alsa", None)
                    info["iwd"] = getattr(st, "iwd", None)
            info.setdefault("grade", "")
            pool.append(info)
        return pool

    def _build_sealed_fallback_plan(
        self,
        analysis: Any,
        pool_cards: list[dict[str, Any]],
    ) -> dict[str, Any] | None:
        """Synthesize a 40-card build dict from ``SealedAnalysis`` when ``fallback_deck`` has no candidate."""
        rec_build = getattr(analysis, "recommended_build", None)
        colors = tuple(getattr(rec_build, "colors", ()) or ())
        if not colors:
            return None
        color_set = set(colors)
        on_color: list[dict[str, Any]] = []
        off_color: list[dict[str, Any]] = []
        for card in pool_cards:
            tl = str(card.get("type_line") or "").lower()
            if "basic land" in tl:
                continue
            card_colors = {str(c).upper() for c in (card.get("colors") or ()) if str(c).upper() in "WUBRG"}
            if not card_colors or card_colors.issubset(color_set):
                on_color.append(card)
            else:
                off_color.append(card)
        on_color.sort(key=lambda c: float(c.get("gih_wr") or 0.0), reverse=True)
        chosen = on_color[:23]
        if not chosen:
            return None
        main_counts = Counter(int(c["grp_id"]) for c in chosen)
        land_slots = max(0, 40 - len(chosen))
        basics: dict[str, int] = {}
        if len(colors) == 1:
            basics[colors[0]] = land_slots
        else:
            first_half = (land_slots + 1) // 2
            basics[colors[0]] = first_half
            basics[colors[1]] = land_slots - first_half
        cuts = [
            {"grp_id": int(c["grp_id"]), "reason": "off-color"}
            for c in off_color
            if int(c.get("grp_id") or 0) > 0
        ]
        for extra in on_color[23:]:
            gid = int(extra.get("grp_id") or 0)
            if gid > 0:
                cuts.append({"grp_id": gid, "reason": "lower priority"})
        fallback_options: list[dict[str, Any]] = []
        for ca in (getattr(analysis, "color_analyses", None) or ())[:3]:
            ca_cols = tuple(getattr(ca, "colors", ()) or ())
            if not ca_cols:
                continue
            ca_set = set(ca_cols)
            ca_on_color = [
                c
                for c in pool_cards
                if "basic land" not in str(c.get("type_line") or "").lower()
                and (
                    not {str(col).upper() for col in (c.get("colors") or ()) if str(col).upper() in "WUBRG"}
                    or {str(col).upper() for col in (c.get("colors") or ()) if str(col).upper() in "WUBRG"}
                    <= ca_set
                )
            ]
            ca_on_color.sort(key=lambda c: float(c.get("gih_wr") or 0.0), reverse=True)
            ca_chosen = ca_on_color[:23]
            ca_lands = max(0, 40 - len(ca_chosen))
            ca_basics: dict[str, int] = {}
            if len(ca_cols) == 1:
                ca_basics[ca_cols[0]] = ca_lands
            else:
                half = (ca_lands + 1) // 2
                ca_basics[ca_cols[0]] = half
                ca_basics[ca_cols[1]] = ca_lands - half
            ca_counts = Counter(int(c["grp_id"]) for c in ca_chosen if int(c.get("grp_id") or 0) > 0)
            avg_wr = float(getattr(ca, "avg_win_rate", 0.0) or 0.0)
            fallback_options.append(
                {
                    "main_deck": [{"grp_id": gid, "count": cnt} for gid, cnt in ca_counts.items()],
                    "basic_lands": {col: cnt for col, cnt in ca_basics.items() if cnt > 0},
                    "quality": {
                        "colors": "".join(ca_cols),
                        "archetype": "".join(ca_cols),
                        "avg_gih_wr": avg_wr if avg_wr > 0 else None,
                    },
                }
            )
        return {
            "main_deck": [{"grp_id": gid, "count": cnt} for gid, cnt in main_counts.items()],
            "basic_lands": {col: cnt for col, cnt in basics.items() if cnt > 0},
            "cuts": cuts,
            "quality": {"colors": "".join(colors), "archetype": "".join(colors)},
            "deck_options": fallback_options,
            "plan": f"Play {''.join(colors)} with your highest-impact cards.",
        }

    @classmethod
    def _classify_deckbuild_role(
        cls,
        card: dict[str, Any],
        *,
        grade: str = "",
        gih_wr: float | None = None,
    ) -> str:
        """Return concise ``"Bomb"`` / ``"Removal"`` / ``""`` role tag for deckbuilder sorting."""
        tl = str(card.get("type_line") or "").lower()
        if "land" in tl:
            return ""
        explicit = str(card.get("role_tag") or "").strip()
        if explicit.lower() == "bomb":
            return "Bomb"
        if card.get("bomb") is True or card.get("is_bomb") is True:
            return "Bomb"
        norm_grade = normalize_grade(grade or card.get("grade", ""))
        if norm_grade in ("A+", "A", "A-"):
            return "Bomb"
        wr_val = gih_wr if gih_wr is not None else card.get("gih_wr")
        if isinstance(wr_val, (int, float)) and not isinstance(wr_val, bool):
            wr_norm = float(wr_val) / 100.0 if float(wr_val) > 1.5 else float(wr_val)
            if wr_norm >= 0.60:
                return "Bomb"
        if explicit.lower() == "removal":
            return "Removal"
        extracted = cls._extract_role_tag(card)
        if "removal" in extracted.lower():
            return "Removal"
        try:
            from arenamcp.limited_deck import _role_removal

            if _role_removal(card):
                return "Removal"
        except Exception:
            pass
        return ""

    @staticmethod
    def _normalize_option_wr(raw_wr: Any) -> float | None:
        if raw_wr is None or isinstance(raw_wr, bool):
            return None
        try:
            val = float(raw_wr)
        except (TypeError, ValueError):
            return None
        if val <= 0.0:
            return None
        if val > 1.5:
            val /= 100.0
        return round(val, 4)

    @classmethod
    def _build_archetype_options(
        cls,
        build_result: dict[str, Any],
        *,
        card_roles: dict[int, str],
        card_gih_wr: dict[int, float | None],
        basic_land_grp_ids: dict[int, str],
        pool_type_lines: dict[int, str],
        selected_option: int = 0,
    ) -> tuple[dict[str, Any], ...]:
        """Build up to 3 normalized archetype comparison entries for Sealed/Limited overlays."""
        raw_options = build_result.get("deck_options") or build_result.get("candidates") or []
        if not isinstance(raw_options, (list, tuple)):
            return ()
        options: list[dict[str, Any]] = []
        for idx, opt in enumerate(raw_options[:3]):
            if not isinstance(opt, dict):
                continue
            oq = opt.get("quality") if isinstance(opt.get("quality"), dict) else opt
            o_cols = oq.get("colors")
            o_code = (
                "".join(str(c) for c in o_cols)
                if isinstance(o_cols, (list, tuple))
                else str(o_cols or "").strip()
            )
            o_splash = oq.get("splash")
            splash_code = (
                "".join(str(c) for c in o_splash)
                if isinstance(o_splash, (list, tuple))
                else str(o_splash or "").strip()
            )
            o_arch = str(oq.get("archetype") or "").strip()
            if splash_code and o_code:
                label = f"{o_code} + {splash_code.lower()} Splash"
            elif o_arch and o_code and o_code.lower() not in o_arch.lower():
                label = f"{o_code} {o_arch}"
            else:
                label = o_arch or o_code or f"Build {idx + 1}"

            # Expand option main_deck counts to compute fallback WR/bombs/removal/lands cleanly.
            opt_main_counts: Counter[int] = Counter()
            for entry in opt.get("main_deck") or ():
                if isinstance(entry, dict):
                    gid = int(entry.get("grp_id") or entry.get("id") or 0)
                    cnt = int(entry.get("count") or entry.get("quantity") or 1)
                    if gid > 0 and cnt > 0:
                        opt_main_counts[gid] += cnt
                elif isinstance(entry, int) and entry > 0:
                    opt_main_counts[entry] += 1

            avg_wr = None
            for wr_key in ("avg_gih_wr", "avg_gih"):
                avg_wr = cls._normalize_option_wr(oq.get(wr_key))
                if avg_wr is not None:
                    break
                avg_wr = cls._normalize_option_wr(opt.get(wr_key))
                if avg_wr is not None:
                    break
            if avg_wr is None and opt_main_counts:
                wrs: list[float] = []
                for gid, cnt in opt_main_counts.items():
                    w = cls._normalize_option_wr(card_gih_wr.get(gid))
                    if w is not None:
                        wrs.extend([w] * cnt)
                if wrs:
                    avg_wr = round(sum(wrs) / len(wrs), 4)

            raw_bombs = oq.get("bombs")
            if raw_bombs is None:
                raw_bombs = oq.get("bomb_count", opt.get("bomb_count", opt.get("bombs")))
            if isinstance(raw_bombs, int) and not isinstance(raw_bombs, bool):
                bombs = max(0, raw_bombs)
            else:
                bombs = sum(cnt for gid, cnt in opt_main_counts.items() if card_roles.get(gid) == "Bomb")

            raw_rem = oq.get("removal")
            if raw_rem is None:
                raw_rem = oq.get("removal_count", opt.get("removal_count", opt.get("removal")))
            if isinstance(raw_rem, int) and not isinstance(raw_rem, bool):
                removal = max(0, raw_rem)
            else:
                removal = sum(cnt for gid, cnt in opt_main_counts.items() if card_roles.get(gid) == "Removal")

            basics_sum = sum(
                max(0, int(v or 0))
                for v in (opt.get("basic_lands") or {}).values()
                if not isinstance(v, bool)
            )
            nonbasic_lands = sum(
                cnt
                for gid, cnt in opt_main_counts.items()
                if gid not in basic_land_grp_ids and "land" in pool_type_lines.get(gid, "").lower()
            )
            raw_lands = opt.get("lands", oq.get("lands"))
            if isinstance(raw_lands, int) and not isinstance(raw_lands, bool) and raw_lands > 0:
                lands_total = raw_lands
            else:
                lands_total = basics_sum + nonbasic_lands
                if lands_total == 0 and opt_main_counts:
                    lands_total = max(0, 40 - sum(opt_main_counts.values()))

            options.append(
                {
                    "label": label,
                    "avg_gih_wr": avg_wr,
                    "bombs": bombs,
                    "removal": removal,
                    "lands": lands_total,
                    "selected": idx == selected_option,
                }
            )
        return tuple(options)

    def _activate_limited_build_overlay(
        self,
        build_result: dict[str, Any],
        pool_cards: list[dict[str, Any]],
        *,
        event_name: str,
        set_code: str,
        expected_gen: int | None = None,
    ) -> dict[str, Any] | None:
        raw_main = build_result.get("main_deck")
        if not raw_main:
            return None

        recommended_main: Counter[int] = Counter()
        for entry in raw_main:
            if isinstance(entry, dict):
                gid = int(entry.get("grp_id") or entry.get("id") or 0)
                cnt = int(entry.get("count") or entry.get("quantity") or 1)
                if gid > 0 and cnt > 0:
                    recommended_main[gid] += cnt
            elif isinstance(entry, int) and entry > 0:
                recommended_main[entry] += 1
        if not recommended_main:
            return None

        recommended_lands = {
            str(k): int(v) for k, v in (build_result.get("basic_lands") or {}).items() if v and int(v) > 0
        }
        cut_reasons: dict[int, str] = {}
        for cut in build_result.get("cuts") or []:
            if isinstance(cut, dict) and cut.get("grp_id"):
                gid = int(cut["grp_id"])
                reason = str(cut.get("reason") or "").strip()
                if gid > 0 and reason:
                    cut_reasons[gid] = reason

        card_names: dict[int, str] = {}
        card_grades: dict[int, str] = {}
        card_gih_wr: dict[int, float | None] = {}
        card_roles: dict[int, str] = {}
        basic_land_grp_ids: dict[int, str] = {}
        pool_type_lines: dict[int, str] = {}
        pool_counts: Counter[int] = Counter()

        for card in pool_cards:
            gid = int(card.get("grp_id") or 0)
            if gid <= 0:
                continue
            pool_counts[gid] += 1
            cname = str(card.get("name") or "").strip()
            tl = str(card.get("type_line") or "")
            if tl and gid not in pool_type_lines:
                pool_type_lines[gid] = tl
            if cname:
                card_names[gid] = cname
                bname = normalize_basic_land_name(cname)
                if bname and "basic" in tl.lower():
                    basic_land_grp_ids[gid] = bname
            if card.get("grade"):
                card_grades[gid] = str(card["grade"])
            if card.get("gih_wr") is not None:
                card_gih_wr[gid] = card["gih_wr"]
            if gid not in card_roles:
                role = self._classify_deckbuild_role(
                    card,
                    grade=card_grades.get(gid, ""),
                    gih_wr=card_gih_wr.get(gid),
                )
                if role:
                    card_roles[gid] = role

        quality = build_result.get("quality") if isinstance(build_result.get("quality"), dict) else {}
        raw_arch = str(quality.get("archetype") or "").strip()
        raw_cols = quality.get("colors")
        col_code = (
            "".join(str(c) for c in raw_cols)
            if isinstance(raw_cols, (list, tuple))
            else str(raw_cols or "").strip()
        )
        archetype = raw_arch or col_code or set_code or "Limited"

        option_labels: list[str] = []
        deck_options = build_result.get("deck_options") or []
        for idx, opt in enumerate(deck_options[:3]):
            if not isinstance(opt, dict):
                continue
            oq = opt.get("quality") if isinstance(opt.get("quality"), dict) else {}
            o_cols = oq.get("colors")
            o_code = (
                "".join(str(c) for c in o_cols)
                if isinstance(o_cols, (list, tuple))
                else str(o_cols or "").strip()
            )
            lands_n = sum(int(v or 0) for v in (opt.get("basic_lands") or {}).values())
            prefix = "Recommended" if idx == 0 else f"Alt {idx}"
            label = f"{prefix}: {o_code} ({lands_n} basics)" if o_code else f"{prefix} ({lands_n} basics)"
            option_labels.append(label)

        archetype_options = self._build_archetype_options(
            build_result,
            card_roles=card_roles,
            card_gih_wr=card_gih_wr,
            basic_land_grp_ids=basic_land_grp_ids,
            pool_type_lines=pool_type_lines,
            selected_option=0,
        )

        with self._lock:
            if expected_gen is not None and expected_gen != self._limited_build_generation:
                return None
            self._active_limited_build = {
                "recommended_main": dict(recommended_main),
                "recommended_lands": dict(recommended_lands),
                "pool_counts": dict(pool_counts),
                "card_names": card_names,
                "card_grades": card_grades,
                "card_gih_wr": card_gih_wr,
                "card_roles": card_roles,
                "cut_reasons": cut_reasons,
                "basic_land_grp_ids": basic_land_grp_ids,
                "event": event_name or set_code,
                "archetype": archetype,
                "option_labels": tuple(option_labels),
                "archetype_options": archetype_options,
                "selected_option": 0,
            }
            self._last_deckbuild_signature = None

        return self._emit_active_deckbuild_overlay(force=True, expected_gen=expected_gen)

    def _emit_active_deckbuild_overlay(
        self, *, force: bool = False, expected_gen: int | None = None
    ) -> dict[str, Any] | None:
        with self._lock:
            if expected_gen is not None and expected_gen != self._limited_build_generation:
                return None
            gen = self._limited_build_generation
            state = self._active_limited_build
            if state is None:
                return None
            if self.draft_state.editor_main_deck is not None:
                current_main: Counter[int] = Counter(
                    {int(k): int(v) for k, v in self.draft_state.editor_main_deck.items() if int(v) > 0}
                )
            elif self._logged_limited_main is not None:
                current_main = Counter(self._logged_limited_main)
            else:
                current_main = Counter()

            if self._logged_limited_sideboard is not None:
                current_sideboard: Counter[int] = Counter(self._logged_limited_sideboard)
            else:
                pool_counts = Counter(state["pool_counts"])
                current_sideboard = Counter()
                for gid, total in pool_counts.items():
                    rem = total - current_main.get(gid, 0)
                    if rem > 0:
                        current_sideboard[gid] = rem

            sig = (
                tuple(sorted(current_main.items())),
                tuple(sorted(current_sideboard.items())),
                state["selected_option"],
            )
            if not force and sig == self._last_deckbuild_signature:
                return None
            self._last_deckbuild_signature = sig

            card_names = dict(state["card_names"])
            basic_land_grp_ids = dict(state["basic_land_grp_ids"])
            rec_main = dict(state["recommended_main"])
            rec_lands = dict(state["recommended_lands"])
            card_grades = dict(state["card_grades"])
            card_gih_wr = dict(state["card_gih_wr"])
            card_roles = dict(state.get("card_roles") or {})
            cut_reasons = dict(state["cut_reasons"])
            event = state["event"]
            archetype = state["archetype"]
            option_labels = state["option_labels"]
            archetype_options = tuple(state.get("archetype_options") or ())
            selected_option = state["selected_option"]

        # Resolve any newly-added cards in current_main (especially Arena basic lands)
        # so basic land counts and deck totals stay accurate on live DeckSubmit updates.
        for gid in set(current_main) | set(current_sideboard):
            if gid not in card_names:
                info = card_lookup.enrich_with_oracle_text(gid)
                cname = str(info.get("name") or "").strip()
                if cname:
                    card_names[gid] = cname
                bname = normalize_basic_land_name(cname)
                if bname and (
                    "basic" in str(info.get("type_line") or "").lower() or not info.get("type_line")
                ):
                    basic_land_grp_ids[gid] = bname

        frame = build_deckbuild_overlay_frame(
            recommended_main=rec_main,
            recommended_lands=rec_lands,
            current_main=current_main,
            current_sideboard=current_sideboard,
            card_names=card_names,
            card_grades=card_grades,
            card_gih_wr=card_gih_wr,
            card_roles=card_roles,
            cut_reasons=cut_reasons,
            basic_land_grp_ids=basic_land_grp_ids,
            event=event,
            archetype=archetype,
            target_total=40,
            selected_option=selected_option,
            option_labels=option_labels,
            archetype_options=archetype_options,
            seq=self._next_overlay_seq(),
        )
        with self._lock:
            if gen != self._limited_build_generation or self._active_limited_build is None:
                return None
        return self._emit_overlay_frame(frame)

    def _clear_limited_build_state(self) -> None:
        with self._lock:
            self._limited_build_generation += 1
            self._active_limited_build = None
            self._logged_limited_main = None
            self._logged_limited_sideboard = None
            self._last_deckbuild_signature = None
            self._was_deckbuilding = False

    def _advise_sealed_pool(
        self,
        pool_ids: list[int],
        set_code: str,
        event_name: str = "",
        *,
        build_gen: int | None = None,
    ) -> str:
        from arenamcp.limited_deck import fallback_deck
        from arenamcp.sealed_eval import analyze_sealed_pool, format_sealed_recommendation

        with self._lock:
            effective_gen = self._limited_build_generation if build_gen is None else build_gen

        draft_stats = self._get_draft_stats()
        pool_cards = self._enrich_limited_pool(pool_ids, set_code, event_name)
        analysis = analyze_sealed_pool(pool_cards, set_code, draft_stats)
        spoken = format_sealed_recommendation(analysis)
        with self._lock:
            if effective_gen != self._limited_build_generation:
                return ""
        if spoken:
            self._emit_advice(f"Sealed pool: {spoken}")

        # Build and emit live Deckbuilder Add/Cut Checklist overlay for the Sealed pool.
        pair_win_rates: dict[str, float] | None = None
        if set_code:
            try:
                raw_pairs = draft_stats.get_color_pair_stats(set_code)
                if isinstance(raw_pairs, dict):
                    pair_win_rates = {
                        k: float(v.win_rate)
                        for k, v in raw_pairs.items()
                        if getattr(v, "win_rate", None) is not None
                    }
            except Exception:
                pair_win_rates = None

        build_result: dict[str, Any] | None = None
        try:
            fallback = fallback_deck(pool_cards, pair_win_rates, fmt="sealed")
            if fallback.get("main_deck"):
                enriched_fallback = {
                    **fallback,
                    "pool_cards": pool_cards,
                    "event_name": event_name or f"Sealed_{set_code}",
                    "set_code": set_code,
                }
                try:
                    build_result = self._draft_advisor.recommend_deck(enriched_fallback)
                    if (
                        isinstance(build_result, dict)
                        and fallback.get("deck_options")
                        and not build_result.get("deck_options")
                    ):
                        build_result = {**build_result, "deck_options": fallback["deck_options"]}
                except Exception as exc:
                    logger.debug("Sealed LLM deck review unavailable; keeping fallback build: %s", exc)
                    build_result = fallback
        except Exception as exc:
            logger.debug("Sealed fallback_deck skipped: %s", exc)

        if not build_result or not build_result.get("main_deck"):
            build_result = self._build_sealed_fallback_plan(analysis, pool_cards)
        if build_result:
            self._activate_limited_build_overlay(
                build_result,
                pool_cards,
                event_name=event_name or f"Sealed_{set_code}",
                set_code=set_code,
                expected_gen=effective_gen,
            )
        return spoken

    def _advise_limited_build(
        self,
        pool_ids: list[int],
        set_code: str,
        event_name: str,
        *,
        build_gen: int | None = None,
    ) -> str:
        from arenamcp.limited_deck import fallback_deck

        with self._lock:
            effective_gen = self._limited_build_generation if build_gen is None else build_gen

        draft_stats = self._get_draft_stats()
        pool = self._enrich_limited_pool(pool_ids, set_code, event_name)

        pair_win_rates: dict[str, float] | None = None
        if set_code:
            try:
                raw_pairs = draft_stats.get_color_pair_stats(set_code)
                if isinstance(raw_pairs, dict):
                    pair_win_rates = {
                        k: float(v.win_rate)
                        for k, v in raw_pairs.items()
                        if getattr(v, "win_rate", None) is not None
                    }
            except Exception:
                pair_win_rates = None

        try:
            fallback = fallback_deck(pool, pair_win_rates, fmt="draft")
            if not fallback.get("main_deck"):
                return ""
            enriched_fallback = {
                **fallback,
                "pool_cards": pool,
                "event_name": event_name,
                "set_code": set_code,
            }
            try:
                result = self._draft_advisor.recommend_deck(enriched_fallback)
                if (
                    isinstance(result, dict)
                    and fallback.get("deck_options")
                    and not result.get("deck_options")
                ):
                    result = {**result, "deck_options": fallback["deck_options"]}
            except Exception as exc:
                logger.debug("Limited deck LLM review unavailable; keeping fallback build: %s", exc)
                result = fallback
        except Exception as exc:
            logger.debug("Limited deck recommendation skipped: %s", exc)
            return ""

        with self._lock:
            if effective_gen != self._limited_build_generation:
                return ""

        self._activate_limited_build_overlay(
            result,
            pool,
            event_name=event_name,
            set_code=set_code,
            expected_gen=effective_gen,
        )

        plan = str(result.get("plan") or "").strip()
        basics = result.get("basic_lands") or {}
        land_str = ", ".join(f"{cnt} {col}" for col, cnt in basics.items() if cnt)
        parts = ["Draft complete."]
        if plan:
            parts.append(plan)
        if land_str:
            parts.append(f"Suggested basics: {land_str}.")
        spoken = " ".join(parts)
        if spoken:
            self._emit_advice(spoken)
        return spoken

    @staticmethod
    def _is_sideboard_decision(coach_snap: dict[str, Any]) -> bool:
        pending = str(coach_snap.get("pending_decision") or "").lower()
        dec_type = str((coach_snap.get("decision_context") or {}).get("type") or "").lower()
        return "sideboard" in pending or dec_type in ("sideboard", "submit_deck")

    def _clear_sideboard_overlay_state(self) -> None:
        with self._lock:
            self._sideboard_overlay_gen += 1
            self._active_sideboard_overlay = None
            self._was_sideboarding = False

    @staticmethod
    def _infer_opponent_archetype(opp_cards: list[dict[str, Any]]) -> str:
        """Infer a concise opponent color label (e.g. ``Mono Red`` or ``BR``) from seen cards."""
        color_counts: Counter[str] = Counter()
        for card in opp_cards:
            raw_cols = card.get("colors") or ()
            if not raw_cols and card.get("mana_cost"):
                raw_cols = re.findall(r"\{([WUBRG])", str(card["mana_cost"]).upper())
            for col in raw_cols:
                c = str(col).strip().upper()
                if c in "WUBRG":
                    color_counts[c] += 1
        if not color_counts:
            return ""
        mono_names = {
            "W": "Mono White",
            "U": "Mono Blue",
            "B": "Mono Black",
            "R": "Mono Red",
            "G": "Mono Green",
        }
        top = [c for c, _ in color_counts.most_common(3)]
        if len(top) == 1:
            return mono_names[top[0]]
        return "".join(c for c in "WUBRG" if c in top)

    @staticmethod
    def _parse_sideboard_swaps(
        rec_text: str,
        main_cards: list[dict[str, Any]],
        side_cards: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """Extract ``+IN`` / ``−OUT`` swaps, reasons, and target maindeck from sideboard advice."""
        main_counts: Counter[int] = Counter()
        side_counts: Counter[int] = Counter()
        card_names: dict[int, str] = {}
        basic_land_grp_ids: dict[int, str] = {}
        main_by_name: dict[str, int] = {}
        side_by_name: dict[str, int] = {}

        def _index_pile(
            pile: list[dict[str, Any]],
            counts: Counter[int],
            by_name: dict[str, int],
        ) -> None:
            short_hits: dict[str, list[int]] = {}
            for card in pile:
                gid = int(card.get("grp_id") or 0)
                if gid <= 0:
                    continue
                counts[gid] += 1
                cname = str(card.get("name") or "").strip()
                if not cname:
                    continue
                card_names[gid] = cname
                tl = str(card.get("type_line") or "").lower()
                bname = normalize_basic_land_name(cname)
                if bname and ("basic" in tl or not tl):
                    basic_land_grp_ids[gid] = bname
                low = cname.lower()
                by_name.setdefault(low, gid)
                if " // " in low:
                    for face in low.split(" // "):
                        face = face.strip()
                        if len(face) >= 3:
                            by_name.setdefault(face, gid)
                if "," in low:
                    prefix = low.split(",", 1)[0].strip()
                    if len(prefix) >= 4:
                        short_hits.setdefault(prefix, []).append(gid)
            for prefix, gids in short_hits.items():
                unique_gids = set(gids)
                if len(unique_gids) == 1:
                    by_name.setdefault(prefix, next(iter(unique_gids)))

        _index_pile(main_cards, main_counts, main_by_name)
        _index_pile(side_cards, side_counts, side_by_name)

        main_keys = sorted(main_by_name, key=len, reverse=True)
        side_keys = sorted(side_by_name, key=len, reverse=True)
        all_keys = sorted(set(main_keys) | set(side_keys), key=len, reverse=True)

        in_swaps: Counter[int] = Counter()
        out_swaps: Counter[int] = Counter()
        add_reasons: dict[int, str] = {}
        cut_reasons: dict[int, str] = {}
        plan_lines: list[str] = []

        neg_keep_re = re.compile(
            r"\b(?:don['’]t|do\s+not|never|keep|leave|avoid|no\s+longer)\b",
            re.IGNORECASE,
        )
        paren_re = re.compile(r"\(([^)]*)\)")
        dash_rationale_re = re.compile(r"\s*(?:—|–|--)\s*(.+)$|\s+-\s+(.+)$")
        leading_bullet_re = re.compile(r"^\s*(?:[*•]+|-(?=\s))\s*")
        qty_ahead_re = re.compile(r"^(?:[+−-]\s*)?\d+\s*x?\s+", re.IGNORECASE)
        sep_re = re.compile(r"(?:,\s*and\b\s*|\s*;\s*|,\s*|\s+\band\b\s+)", re.IGNORECASE)

        def _strip_md_emphasis(text: str) -> str:
            return re.sub(r"\*\*|__|``|`", "", text)

        def _strip_rationale(text: str) -> tuple[str, str]:
            """Strip trailing ``(...)`` and dash rationales before card-name matching."""
            cleaned = leading_bullet_re.sub("", _strip_md_emphasis(text).strip())
            reasons: list[str] = []

            # 1. Strip dash rationale outside parentheses first (e.g. "2 Shock — keep Go for the Throat")
            depth = 0
            dash_cut = -1
            dash_reason = ""
            i = 0
            while i < len(cleaned):
                ch = cleaned[i]
                if ch == "(":
                    depth += 1
                elif ch == ")" and depth > 0:
                    depth -= 1
                elif depth == 0:
                    m_dash = dash_rationale_re.match(cleaned[i:])
                    if m_dash and i > 0:
                        dash_cut = i
                        dash_reason = (m_dash.group(1) or m_dash.group(2) or "").strip()
                        break
                i += 1
            if dash_cut >= 0:
                cleaned = cleaned[:dash_cut].strip()
                if dash_reason:
                    reasons.append(dash_reason)

            # 2. Strip parenthetical rationales (e.g. "2 Shock (keep Go for the Throat instead)")
            def _collect_paren(m: re.Match[str]) -> str:
                inner = m.group(1).strip()
                if inner:
                    reasons.insert(0, inner)
                return " "

            head = paren_re.sub(_collect_paren, cleaned)
            head = " ".join(head.split()).strip()
            reason_txt = reasons[0].rstrip(".")[:48].strip() if reasons else ""
            return head, reason_txt

        def _extract_reason_after(text: str, end_pos: int) -> str:
            tail = text[end_pos:].strip()
            m_sep = re.match(r"^(?:—|–|--|-|:)\s*(.+)$", tail)
            if m_sep:
                return m_sep.group(1).strip().rstrip(".")[:48].strip()
            m_par = re.match(r"^\(([^)]{2,60})\)", tail)
            if m_par:
                return m_par.group(1).strip()[:48].strip()
            return ""

        def _extract_qty(text: str, start_pos: int, end_pos: int) -> int:
            prefix = text[:start_pos]
            m = re.search(r"(?:^|[\s,•*\-(+−])(?:\+|−|-)?\s*(\d+)\s*[x×]?\s*$", prefix, re.IGNORECASE)
            if m:
                val = int(m.group(1))
                return 0 if val <= 0 else min(20, val)
            suffix = text[end_pos:]
            m_tail = re.match(r"^\s*[x×]\s*(\d+)\b", suffix, re.IGNORECASE)
            if m_tail:
                val = int(m_tail.group(1))
                return 0 if val <= 0 else min(20, val)
            return 1

        def _find_earliest_card_match(head: str, keys: list[str]) -> tuple[str, int, int] | None:
            """Find the earliest-offset card match in ``head`` (longest tie-break at same start)."""
            low_head = head.lower()
            best: tuple[int, int, str, int] | None = None  # (start, -length, key, end)
            for key in keys:
                m = re.search(rf"(?<![a-z0-9]){re.escape(key)}(?![a-z0-9])", low_head)
                if not m:
                    continue
                s, e = m.span()
                cand = (s, -len(key), key, e)
                if best is None or cand < best:
                    best = cand
            if best is None:
                return None
            return (best[2], best[0], best[3])

        def _split_list_clauses(line: str, keys: list[str]) -> list[str]:
            """Split comma/semicolon/``and`` card lists outside parens and card-name spans."""
            cleaned = leading_bullet_re.sub("", _strip_md_emphasis(line).strip())
            if not cleaned:
                return []

            # Compute protected spans: (...) blocks and known card names (e.g. "Sheoldred, the Apocalypse")
            protected: list[tuple[int, int]] = []
            depth = 0
            p_start = -1
            for idx, ch in enumerate(cleaned):
                if ch == "(":
                    if depth == 0:
                        p_start = idx
                    depth += 1
                elif ch == ")" and depth > 0:
                    depth -= 1
                    if depth == 0 and p_start >= 0:
                        protected.append((p_start, idx + 1))
                        p_start = -1
            low_clean = cleaned.lower()
            for key in keys:
                if "," in key or ";" in key or " and " in key:
                    for km in re.finditer(rf"(?<![a-z0-9]){re.escape(key)}(?![a-z0-9])", low_clean):
                        protected.append(km.span())

            def _in_protected(pos: int) -> bool:
                return any(ps <= pos < pe for ps, pe in protected)

            def _starts_with_card(fragment: str) -> bool:
                frag_low = fragment.lstrip().lower()
                for key in keys:
                    if frag_low.startswith(key):
                        end_k = len(key)
                        if end_k == len(frag_low) or not frag_low[end_k].isalnum():
                            return True
                return False

            parts: list[str] = []
            last = 0
            for sm in sep_re.finditer(cleaned):
                s_idx, e_idx = sm.span()
                if _in_protected(s_idx) or _in_protected(max(s_idx, e_idx - 1)):
                    continue
                tail = cleaned[e_idx:].lstrip()
                if not tail:
                    continue
                if qty_ahead_re.match(tail) or _starts_with_card(tail):
                    chunk = cleaned[last:s_idx].strip()
                    if chunk:
                        parts.append(chunk)
                    last = e_idx
            rem = cleaned[last:].strip()
            if rem:
                parts.append(rem)
            return parts

        def _scan_clause_for_pile(
            clause: str,
            keys: list[str],
            by_name: dict[str, int],
            avail: Counter[int],
            target_swaps: Counter[int],
            reasons_map: dict[int, str],
            *,
            fallback_reason: str = "",
        ) -> bool:
            head, stripped_reason = _strip_rationale(clause)
            if not head:
                return False
            hit = _find_earliest_card_match(head, keys)
            if hit is None:
                return False
            key, s, e = hit
            if neg_keep_re.search(head[:s]):
                return False
            qty = _extract_qty(head, s, e)
            if qty <= 0:
                return False
            gid = by_name[key]
            cap = avail.get(gid, 0)
            if cap <= 0:
                return False
            target_swaps[gid] = min(cap, target_swaps[gid] + qty)
            reason_txt = stripped_reason or _extract_reason_after(head, e) or fallback_reason
            if reason_txt and gid not in reasons_map:
                reasons_map[gid] = reason_txt
            return True

        def _scan_line_for_pile(
            line: str,
            keys: list[str],
            by_name: dict[str, int],
            avail: Counter[int],
            target_swaps: Counter[int],
            reasons_map: dict[int, str],
        ) -> bool:
            # Strip a line-level trailing dash rationale outside parens BEFORE splitting clauses
            # so rationale text (e.g. "— keep 1 Go for the Throat, 1 Duress") never splits into cards.
            cleaned_line = leading_bullet_re.sub("", _strip_md_emphasis(line).strip())
            line_reason = ""
            depth = 0
            for idx, ch in enumerate(cleaned_line):
                if ch == "(":
                    depth += 1
                elif ch == ")" and depth > 0:
                    depth -= 1
                elif depth == 0 and idx > 0:
                    m_dash = dash_rationale_re.match(cleaned_line[idx:])
                    if m_dash:
                        line_reason = (m_dash.group(1) or m_dash.group(2) or "").strip().rstrip(".")[:48]
                        cleaned_line = cleaned_line[:idx].strip()
                        break

            # Skip an entire line led by a negation/keep verb (e.g. "- Leave 2 Stock Up and 1 Shock")
            # unless the line starts directly with a literal card name (e.g. "- Keep Safe").
            if re.match(r"^(?:don['’]t|do\s+not|never|keep|leave|avoid|no\s+longer)\b", cleaned_line, re.I):
                low_cl = cleaned_line.lower()
                starts_literal_card = any(
                    low_cl.startswith(k) and (len(low_cl) == len(k) or not low_cl[len(k)].isalnum())
                    for k in keys
                )
                if not starts_literal_card:
                    return False

            matched_any = False
            for clause in _split_list_clauses(cleaned_line, keys):
                if _scan_clause_for_pile(
                    clause,
                    keys,
                    by_name,
                    avail,
                    target_swaps,
                    reasons_map,
                    fallback_reason=line_reason,
                ):
                    matched_any = True
            return matched_any

        in_hdr_re = re.compile(
            r"^\s*(?:[-*•#]+\s*)?(?:\*\*)?(?:cards?\s+to\s+(?:swap|bring)\s+)?(?:in|bring\s+in|add|board\s+in)(?:\*\*)?\s*:\s*(.*)$",
            re.IGNORECASE,
        )
        out_hdr_re = re.compile(
            r"^\s*(?:[-*•#]+\s*)?(?:\*\*)?(?:cards?\s+to\s+(?:swap|take|cut)\s+)?(?:out|take\s+out|cut|cuts|remove|board\s+out)(?:\*\*)?\s*:\s*(.*)$",
            re.IGNORECASE,
        )
        plan_hdr_re = re.compile(
            r"^\s*(?:[-*•#]+\s*)?(?:\*\*)?(?:plan|rationale|strategy|notes?)(?:\*\*)?\s*:\s*(.*)$",
            re.IGNORECASE,
        )

        section = ""
        found_section_header = False
        for raw_line in str(rec_text or "").splitlines():
            line = raw_line.strip()
            if not line:
                section = ""
                continue
            m_in = in_hdr_re.match(line)
            if m_in:
                section = "in"
                found_section_header = True
                rest = m_in.group(1).strip()
                if rest:
                    _scan_line_for_pile(rest, side_keys, side_by_name, side_counts, in_swaps, add_reasons)
                continue
            m_out = out_hdr_re.match(line)
            if m_out:
                section = "out"
                found_section_header = True
                rest = m_out.group(1).strip()
                if rest:
                    _scan_line_for_pile(rest, main_keys, main_by_name, main_counts, out_swaps, cut_reasons)
                continue
            m_plan = plan_hdr_re.match(line)
            if m_plan:
                section = "plan"
                found_section_header = True
                rest = m_plan.group(1).strip()
                if rest:
                    plan_lines.append(rest)
                continue

            if section == "in":
                _scan_line_for_pile(line, side_keys, side_by_name, side_counts, in_swaps, add_reasons)
            elif section == "out":
                _scan_line_for_pile(line, main_keys, main_by_name, main_counts, out_swaps, cut_reasons)
            elif section == "plan":
                plan_lines.append(line)

        # Fallback for compact inline advice without section headers, e.g.
        # "+2 Cut Down, -2 Stock Up" or "Bring in 2 Cut Down and cut 2 Stock Up".
        if not found_section_header and not in_swaps and not out_swaps:
            text_str = str(rec_text or "")
            signed_re = re.compile(r"([+−-])\s*(\d+)\s*x?\s+([^,;.\n]+)", re.IGNORECASE)
            for m in signed_re.finditer(text_str):
                sign, qty_s, frag = m.group(1), m.group(2), m.group(3)
                qty = int(qty_s)
                if qty <= 0:
                    continue
                qty = min(20, qty)
                # Guard against negated prefix immediately before signed token
                pre_ctx = re.split(r"[.;,\n]", text_str[: m.start()])[-1]
                if neg_keep_re.search(pre_ctx):
                    continue
                head, stripped_reason = _strip_rationale(frag)
                if not head:
                    continue
                if sign == "+":
                    hit = _find_earliest_card_match(head, side_keys)
                    if hit is not None and not neg_keep_re.search(head[: hit[1]]):
                        gid = side_by_name[hit[0]]
                        if side_counts[gid] > 0:
                            in_swaps[gid] = min(side_counts[gid], in_swaps[gid] + qty)
                            if stripped_reason and gid not in add_reasons:
                                add_reasons[gid] = stripped_reason
                else:
                    hit = _find_earliest_card_match(head, main_keys)
                    if hit is not None and not neg_keep_re.search(head[: hit[1]]):
                        gid = main_by_name[hit[0]]
                        if main_counts[gid] > 0:
                            out_swaps[gid] = min(main_counts[gid], out_swaps[gid] + qty)
                            if stripped_reason and gid not in cut_reasons:
                                cut_reasons[gid] = stripped_reason

            if not in_swaps and not out_swaps:
                verb_re = re.compile(
                    r"\b(bring\s+in|board\s+in|add|swap\s+in|take\s+out|board\s+out|cut|trim|remove|swap\s+out)\b",
                    re.IGNORECASE,
                )
                low_text = text_str.lower()
                card_spans: list[tuple[int, int]] = []
                for key in all_keys:
                    for cm in re.finditer(rf"(?<![a-z0-9]){re.escape(key)}(?![a-z0-9])", low_text):
                        card_spans.append(cm.span())
                verb_matches = [
                    m
                    for m in verb_re.finditer(text_str)
                    if not any(cs <= m.start() < ce or cs < m.end() <= ce for cs, ce in card_spans)
                ]
                for idx, m in enumerate(verb_matches):
                    # Skip negated verbs (e.g. "Don't cut 2 Stock Up")
                    clause_prefix = re.split(r"[.;,\n]", text_str[: m.start()])[-1]
                    if neg_keep_re.search(clause_prefix):
                        continue
                    verb = m.group(1).lower()
                    end_idx = verb_matches[idx + 1].start() if idx + 1 < len(verb_matches) else len(text_str)
                    body = re.split(r"[.;\n]", text_str[m.end() : end_idx], maxsplit=1)[0]
                    if any(tok in verb for tok in ("bring", "add", "in")):
                        _scan_line_for_pile(body, side_keys, side_by_name, side_counts, in_swaps, add_reasons)
                    else:
                        _scan_line_for_pile(
                            body, main_keys, main_by_name, main_counts, out_swaps, cut_reasons
                        )

        recommended_main = Counter(main_counts)
        for gid, qty in out_swaps.items():
            rem = recommended_main[gid] - qty
            if rem > 0:
                recommended_main[gid] = rem
            else:
                recommended_main.pop(gid, None)
        for gid, qty in in_swaps.items():
            recommended_main[gid] += qty

        raw_plan = " ".join(plan_lines).strip()
        if not raw_plan and not in_swaps and not out_swaps:
            raw_plan = " ".join(str(rec_text or "").split()).strip()
        reason = raw_plan.split(". ")[0].strip()[:120].strip() if raw_plan else ""

        return {
            "recommended_main": dict(recommended_main),
            "current_main": dict(main_counts),
            "current_sideboard": dict(side_counts),
            "add_reasons": add_reasons,
            "cut_reasons": cut_reasons,
            "card_names": card_names,
            "basic_land_grp_ids": basic_land_grp_ids,
            "reason": reason,
        }

    def _emit_sideboard_overlay_from_state(
        self,
        sb_state: dict[str, Any],
        *,
        current_main: Counter[int],
        current_sideboard: Counter[int],
        expected_gen: int,
    ) -> dict[str, Any] | None:
        card_names = dict(sb_state["card_names"])
        basic_land_grp_ids = dict(sb_state["basic_land_grp_ids"])
        for gid in set(current_main) | set(current_sideboard):
            if gid not in card_names:
                info = card_lookup.enrich_with_oracle_text(gid)
                cname = str(info.get("name") or "").strip()
                if cname:
                    card_names[gid] = cname
                bname = normalize_basic_land_name(cname)
                if bname and (
                    "basic" in str(info.get("type_line") or "").lower() or not info.get("type_line")
                ):
                    basic_land_grp_ids[gid] = bname

        frame = build_sideboard_overlay_frame(
            sb_state["recommended_main"],
            current_main,
            current_sideboard,
            card_names=card_names,
            add_reasons=sb_state.get("add_reasons"),
            cut_reasons=sb_state.get("cut_reasons"),
            basic_land_grp_ids=basic_land_grp_ids,
            opponent_archetype=sb_state.get("opponent_archetype", ""),
            game_number=int(sb_state.get("game_number") or 2),
            play_draw=sb_state.get("play_draw", ""),
            reason=sb_state.get("reason", ""),
            seq=self._next_overlay_seq(),
        )
        with self._lock:
            if expected_gen != self._sideboard_overlay_gen or self._active_sideboard_overlay is None:
                return None
        return self._emit_overlay_frame(frame)

    def _refresh_active_sideboard_overlay(self) -> dict[str, Any] | None:
        with self._lock:
            sb_state = copy.deepcopy(self._active_sideboard_overlay)
            gen = self._sideboard_overlay_gen
        if sb_state is None:
            return None
        with self.game_state._state_lock:
            cur_main = Counter(int(g) for g in (self.game_state.deck_cards or ()) if int(g) > 0)
            cur_side = Counter(int(g) for g in (self.game_state.sideboard_cards or ()) if int(g) > 0)
        return self._emit_sideboard_overlay_from_state(
            sb_state,
            current_main=cur_main,
            current_sideboard=cur_side,
            expected_gen=gen,
        )

    def _maybe_advise_sideboard(self, coach_snap: dict[str, Any]) -> None:
        side_ids = list(coach_snap.get("sideboard_cards") or [])
        deck_ids = list(coach_snap.get("deck_cards") or [])
        if not side_ids or not deck_ids:
            return
        opp_ids = list(
            self.game_state.get_opponent_played_cards()
            or self.game_state.get_last_game_opponent_played_cards()
        )
        skey = (coach_snap.get("match_id"), coach_snap.get("game_number"), tuple(sorted(opp_ids)))
        sb_gen: int | None = None
        has_active_sb = False
        with self._lock:
            if skey == self._last_sideboard_key:
                has_active_sb = self._active_sideboard_overlay is not None
            else:
                self._last_sideboard_key = skey
                self._was_sideboarding = True
                sb_gen = self._sideboard_overlay_gen
        if has_active_sb:
            self._refresh_active_sideboard_overlay()
            return
        if sb_gen is None:
            return

        raw_gn = int(coach_snap.get("game_number") or 0)
        last_res = coach_snap.get("last_game_result")
        if raw_gn <= 1:
            sb_game_number = 2
        elif last_res and raw_gn == 2:
            sb_game_number = 3
        else:
            sb_game_number = min(3, raw_gn)

        play_draw = ""
        if isinstance(last_res, dict):
            winner = last_res.get("winner_seat_id")
            local_seat = coach_snap.get("local_seat_id")
            if winner is not None and local_seat is not None:
                play_draw = "draw" if winner == local_seat else "play"

        def _enrich_sb_card(gid: int) -> dict[str, Any]:
            info = dict(card_lookup.enrich_with_oracle_text(gid) or {})
            info["grp_id"] = gid
            if not info.get("colors"):
                extra = card_lookup.get_card_info(gid) or {}
                if extra.get("colors"):
                    info["colors"] = extra["colors"]
            return info

        def _run_sb() -> None:
            main = [_enrich_sb_card(gid) for gid in deck_ids]
            side = [_enrich_sb_card(gid) for gid in side_ids]
            opp = [_enrich_sb_card(gid) for gid in opp_ids]
            try:
                rec = self.coach.recommend_sideboard(main, side, opp)
            except Exception as exc:
                logger.debug("Sideboard recommendation failed: %s", exc)
                return
            if not rec or is_backend_error_text(rec):
                return
            with self._lock:
                if sb_gen != self._sideboard_overlay_gen:
                    return
            self._emit_advice(f"Sideboard: {rec.strip()}")
            parsed = self._parse_sideboard_swaps(rec, main, side)
            sb_state = {
                **parsed,
                "opponent_archetype": self._infer_opponent_archetype(opp),
                "game_number": sb_game_number,
                "play_draw": play_draw,
            }
            with self._lock:
                if sb_gen != self._sideboard_overlay_gen:
                    return
                self._active_sideboard_overlay = sb_state
            self._emit_sideboard_overlay_from_state(
                sb_state,
                current_main=Counter(parsed["current_main"]),
                current_sideboard=Counter(parsed["current_sideboard"]),
                expected_gen=sb_gen,
            )

        threading.Thread(target=_run_sb, daemon=True, name="open-coach-sideboard").start()

    # ── Diagnostics & callbacks ──

    def _record_llm_call(
        self,
        *,
        kind: str,
        advice: str,
        elapsed_ms: int,
        question: str = "",
        error: str = "",
    ) -> None:
        entry: dict[str, Any] = {
            "timestamp": time.time(),
            "kind": kind,
            "model": getattr(self._backend, "model", ""),
            "provider": getattr(self._backend, "provider_name", ""),
            "elapsed_ms": elapsed_ms,
            "advice": advice,
        }
        if question:
            entry["question"] = question
        if error:
            entry["error"] = error
        with self._lock:
            self._recent_llm_calls.append(entry)

    def get_recent_llm_calls(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._recent_llm_calls)

    def get_ui_snapshot(self) -> dict[str, Any]:
        coach_snap = build_coach_snapshot(self.game_state)
        return build_ui_snapshot(
            coach_snap,
            assessment=self._safe_assess(coach_snap),
            plan_summary=self._compact_plan_summary(coach_snap),
            deck_summary=self._compact_deck_summary(),
        )

    def format_board_summary(self) -> str:
        return format_board_summary(build_coach_snapshot(self.game_state))

    def get_zones_debug_summary(self) -> list[dict[str, Any]]:
        return get_zones_debug_summary(self.game_state)

    def get_overlay_frame(self) -> dict[str, Any]:
        with self._lock:
            return copy.deepcopy(self._last_overlay_frame)

    def _next_overlay_seq(self) -> int:
        with self._lock:
            self._overlay_seq += 1
            return self._overlay_seq

    def _overlay_grid_settings(self) -> tuple[str, tuple[float, float, float, float] | None]:
        try:
            s = get_settings()
            layout = normalize_overlay_grid_layout(s.get("overlay_grid_layout", "deck_right"))
            raw_rect = normalize_overlay_grid_custom_rect(s.get("overlay_grid_custom_rect"))
            custom = tuple(raw_rect) if raw_rect and len(raw_rect) == 4 else None
            return layout, custom
        except Exception:
            return "deck_right", None

    @staticmethod
    def _normalize_match_decision(pending: Any) -> str:
        raw = str(pending or "").strip()
        # Generic priority prompts ("Action Required" / "Actions Available") appear/disappear
        # on benign GRE chunks without representing a turn, phase, or modal decision boundary.
        if raw.lower() in ("action required", "actions available"):
            return ""
        return raw

    @staticmethod
    def _mulligan_signature(coach_snap: dict[str, Any]) -> tuple[Any, ...] | None:
        pending_norm = OpenCoachSession._normalize_match_decision(coach_snap.get("pending_decision"))
        if pending_norm not in ("Mulligan", "Mulligan Bottom"):
            return None
        from arenamcp.mulligan_policy import mulligans_from_state

        hand_keys: list[tuple[int, int, str]] = []
        for card in coach_snap.get("hand") or []:
            if not isinstance(card, dict):
                continue
            iid = int(card.get("instance_id") or 0)
            if iid > 0:
                hand_keys.append((iid, 0, ""))
            else:
                hand_keys.append((0, int(card.get("grp_id") or 0), str(card.get("name") or "")))
        hand_keys.sort()
        return (mulligans_from_state(coach_snap), tuple(hand_keys))

    @staticmethod
    def _decision_window(coach_snap: dict[str, Any]) -> tuple[Any, ...]:
        turn = coach_snap.get("turn") or {}
        return (
            coach_snap.get("match_id"),
            coach_snap.get("game_number"),
            int(turn.get("turn_number") or 0),
            str(turn.get("phase") or ""),
            str(turn.get("step") or ""),
            OpenCoachSession._normalize_match_decision(coach_snap.get("pending_decision")),
            OpenCoachSession._mulligan_signature(coach_snap),
        )

    @staticmethod
    def _is_same_combat_step_decision(step: str, decision: str) -> bool:
        step_low = str(step or "").lower()
        dec_low = str(decision or "").lower()
        if "declareblock" in step_low and "block" in dec_low:
            return True
        if "declareattack" in step_low and "attack" in dec_low:
            return True
        return False

    @classmethod
    def _is_advice_window_stale(
        cls,
        before_window: tuple[Any, ...],
        live_snap: dict[str, Any],
    ) -> bool:
        if len(before_window) >= 7:
            b_match, b_game, b_turn, b_phase, b_step, b_dec, b_mull = before_window[:7]
        else:
            b_match, b_game, b_turn, b_phase, b_step, b_dec = before_window[:6]
            b_mull = None
        a_match, a_game, a_turn, a_phase, a_step, a_dec, a_mull = cls._decision_window(live_snap)
        if live_snap.get("last_game_result") and not a_dec:
            return True
        if (a_match, a_game, a_turn, a_phase, a_step) != (b_match, b_game, b_turn, b_phase, b_step):
            return True
        if b_dec:
            return a_dec != b_dec or a_mull != b_mull
        if a_dec and not cls._is_same_combat_step_decision(a_step, a_dec):
            return True
        return False

    @staticmethod
    def _combat_step_signature(coach_snap: dict[str, Any]) -> tuple[Any, ...]:
        turn = coach_snap.get("turn") or {}
        attackers = tuple(
            sorted(
                (
                    int(c.get("instance_id") or 0),
                    c.get("power"),
                    c.get("toughness"),
                )
                for c in (coach_snap.get("battlefield") or [])
                if isinstance(c, dict) and (c.get("is_attacking") or c.get("attack_state"))
            )
        )
        bf_creatures = tuple(
            sorted(
                (
                    int(c.get("instance_id") or 0),
                    c.get("controller_seat_id"),
                    c.get("power"),
                    c.get("toughness"),
                    bool(c.get("is_tapped")),
                )
                for c in (coach_snap.get("battlefield") or [])
                if isinstance(c, dict)
                and (
                    c.get("power") is not None
                    or c.get("toughness") is not None
                    or "creature" in str(c.get("type_line") or "").lower()
                )
            )
        )
        stack_ids = tuple(
            int(c.get("instance_id") or 0) for c in (coach_snap.get("stack") or []) if isinstance(c, dict)
        )
        return (
            coach_snap.get("match_id"),
            coach_snap.get("game_number"),
            int(turn.get("turn_number") or 0),
            str(turn.get("phase") or ""),
            str(turn.get("step") or ""),
            attackers,
            bf_creatures,
            stack_ids,
        )

    @staticmethod
    def _match_context_key(coach_snap: dict[str, Any]) -> tuple[Any, ...]:
        turn = coach_snap.get("turn") or {}
        hand_ids = tuple(
            sorted(
                int(c.get("instance_id") or 0)
                for c in (coach_snap.get("hand") or [])
                if isinstance(c, dict) and int(c.get("instance_id") or 0) > 0
            )
        )
        bf_ids = tuple(
            sorted(
                int(c.get("instance_id") or 0)
                for c in (coach_snap.get("battlefield") or [])
                if isinstance(c, dict) and int(c.get("instance_id") or 0) > 0
            )
        )
        stack_ids = tuple(
            sorted(
                int(c.get("instance_id") or 0)
                for c in (coach_snap.get("stack") or [])
                if isinstance(c, dict) and int(c.get("instance_id") or 0) > 0
            )
        )
        command_ids = tuple(
            sorted(
                int(c.get("instance_id") or 0)
                for c in (coach_snap.get("command") or [])
                if isinstance(c, dict) and int(c.get("instance_id") or 0) > 0
            )
        )
        return (
            coach_snap.get("match_id"),
            coach_snap.get("game_number"),
            int(turn.get("turn_number") or 0),
            str(turn.get("phase") or ""),
            str(turn.get("step") or ""),
            OpenCoachSession._normalize_match_decision(coach_snap.get("pending_decision")),
            hand_ids,
            bf_ids,
            stack_ids,
            command_ids,
        )

    def _emit_match_overlay(self, coach_snap: dict[str, Any], advice_text: str) -> dict[str, Any] | None:
        live_snap = build_coach_snapshot(self.game_state)
        snap_turn = coach_snap.get("turn") or {}
        live_turn = live_snap.get("turn") or {}
        live_tnum = int(live_turn.get("turn_number") or 0)
        snap_tnum = int(snap_turn.get("turn_number") or 0)
        live_phase = str(live_turn.get("phase") or "")
        snap_phase = str(snap_turn.get("phase") or "")
        live_step = str(live_turn.get("step") or "")
        snap_step = str(snap_turn.get("step") or "")
        if live_snap.get("last_game_result") and not self._normalize_match_decision(
            live_snap.get("pending_decision")
        ):
            return None
        if live_tnum > 0 and snap_tnum > 0:
            if (
                live_snap.get("match_id") != coach_snap.get("match_id")
                or live_tnum != snap_tnum
                or (snap_phase and live_phase and live_phase != snap_phase)
                or (snap_step and live_step and live_step != snap_step)
            ):
                return None
        try:
            frame = build_match_overlay_frame(
                coach_snap,
                advice_text=advice_text,
                source="coach",
                seq=self._next_overlay_seq(),
                expires_at=time.time() + 20.0,
                include_play_banner=True,
            )
            if frame.mode != "match" and str(advice_text or "").strip():
                clean_line = " ".join(str(advice_text).split())
                title = clean_line.split(". ")[0].strip()
                if len(title) > 108:
                    title = title[:105].rstrip() + "…"
                turn = coach_snap.get("turn") or {}
                tnum = int(turn.get("turn_number") or 0)
                phase = str(turn.get("phase") or "").removeprefix("Phase_")
                subtitle = (
                    f"Turn {tnum} · {phase}" if tnum > 0 and phase else (f"Turn {tnum}" if tnum > 0 else "")
                )
                frame = build_match_overlay_frame(
                    coach_snap,
                    advice_text=advice_text,
                    source="coach",
                    seq=self._next_overlay_seq(),
                    expires_at=time.time() + 20.0,
                    banner_title=title,
                    banner_subtitle=subtitle,
                )
        except Exception as exc:
            logger.debug("Match overlay cue extraction failed: %s", exc)
            return None
        if frame.mode != "match":
            return None
        with self._lock:
            self._match_overlay_context = self._match_context_key(coach_snap)
            self._match_overlay_state = copy.deepcopy(coach_snap)
            self._match_overlay_frame = frame
        return self._emit_overlay_frame(frame)

    def _emit_overlay_frame(self, frame: OverlayFrame | dict[str, Any]) -> dict[str, Any]:
        payload = frame.to_dict() if hasattr(frame, "to_dict") else dict(frame)
        mode = str(payload.get("mode") or "none").strip().lower()
        with self._lock:
            self._last_overlay_mode = mode
            self._last_overlay_frame = payload
        if self._on_overlay is not None:
            try:
                self._on_overlay(payload)
            except Exception as exc:
                logger.debug("on_overlay callback failed: %s", exc)
        return payload

    def _clear_overlay(self, *, only_modes: tuple[str, ...] | None = None) -> None:
        with self._lock:
            if only_modes is not None and self._last_overlay_mode not in only_modes:
                return
            if self._last_overlay_mode == "none" and only_modes is not None:
                return
            if only_modes is None or "match" in only_modes:
                self._match_overlay_context = None
                self._match_overlay_state = None
                self._match_overlay_frame = None
        self._emit_overlay_frame(empty_overlay_frame(seq=self._next_overlay_seq()))

    def _emit_advice(self, text: str) -> None:
        self._last_advice = text
        if self._on_advice is not None:
            try:
                self._on_advice(text)
            except Exception as exc:
                logger.debug("on_advice callback failed: %s", exc)

    def _emit_status(self, message: str) -> None:
        if self._on_status is not None:
            try:
                self._on_status(message)
            except Exception as exc:
                logger.debug("on_status callback failed: %s", exc)
