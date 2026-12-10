"""Read-only Player.log coaching session orchestrator for MTGA Coach Open.

Connects MTG Arena's local ``Player.log`` to the full Shared Coaching Core:
- Complete GRE game-state tracking and local MTGA/Scryfall card resolution
- Oracle-grounded Deck Playbooks and live multi-turn GamePlan management
- Deterministic combat math, line search, board assessment, and live Outlook
- Smart GameStateTrigger spoken advice and interactive Q&A
- Deep Draft (17Lands + DraftGuidance + DraftAdvisor), Sealed, and Bo3 Sideboard coaching
"""

from __future__ import annotations

import copy
import logging
import threading
import time
from collections import deque
from collections.abc import Callable
from typing import Any

from arenamcp import card_lookup
from arenamcp.backend_health import LOCAL_FALLBACK_PREFIX, is_backend_error_text
from arenamcp.board_assessment import assess as assess_board
from arenamcp.coach import CoachEngine
from arenamcp.coach_triggers import GameStateTrigger
from arenamcp.draft_advisor import DraftAdvisor
from arenamcp.draftstate import DraftState, create_draft_handler
from arenamcp.gamestate import GameState, create_game_state_handler
from arenamcp.llm_backend import LLMBackend, create_backend
from arenamcp.outlook import outlook as compute_outlook
from arenamcp.parser import LogParser
from arenamcp.player_names import clean_name
from arenamcp.settings import get_settings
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
    "opponent_turn",
    "mulligan",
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
        log_path: str | None = None,
        backend: LLMBackend | None = None,
    ) -> None:
        self._on_advice = on_advice
        self._on_state = on_state
        self._on_status = on_status

        self._lock = threading.RLock()
        self._advice_lock = threading.Lock()
        self._recent_llm_calls: deque[dict[str, Any]] = deque(maxlen=25)
        self._last_advice: str = ""
        self._last_trigger_key: tuple[Any, ...] | None = None
        self._prev_coach_snap: dict[str, Any] = {}
        self._analyzed_deck_identity: str = ""
        self._last_draft_pack_key: tuple[Any, ...] | None = None
        self._last_completed_pool_key: tuple[int, ...] | None = None
        self._last_sideboard_key: tuple[Any, ...] | None = None
        self._draft_stats_cache: Any | None = None
        self._running = False

        self.game_state = GameState()
        self.draft_state = DraftState()
        self.trigger_detector = GameStateTrigger()
        self.parser = LogParser()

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
        self.parser.register_handler("GreToClientEvent", gs_handler)
        self.parser.register_handler("MatchCreated", self._handle_match_room_event)
        self.parser.register_handler("MatchGameRoomStateChangedEvent", self._handle_match_room_event)
        self.parser.register_handler("ClientToMatchServiceMessage", self._handle_match_room_event)
        self.parser.register_handler("EventSetDeckV3", self._handle_deck_event)
        self.parser.set_default_handler(create_draft_handler(self.draft_state))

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
        deck_obj = payload.get("Deck") or payload.get("deck") or payload
        summary = payload.get("Summary") or payload.get("summary") or {}
        if isinstance(summary, dict):
            name = summary.get("Name") or summary.get("name")
            deck_id = summary.get("DeckId") or summary.get("deckId")
            if name:
                self.game_state.deck_name = str(name)
            if deck_id:
                self.game_state.arena_deck_id = str(deck_id)
        if isinstance(deck_obj, dict):
            main = _extract_deck_entries(deck_obj.get("MainDeck") or deck_obj.get("mainDeck"))
            side = _extract_deck_entries(deck_obj.get("Sideboard") or deck_obj.get("sideboard"))
            cmd = _extract_deck_entries(deck_obj.get("CommandZone") or deck_obj.get("commandZone"))
            with self.game_state._state_lock:
                if main:
                    self.game_state.deck_cards = main
                if side:
                    self.game_state.sideboard_cards = side
                if cmd:
                    self.game_state.commander_grp_ids = list(dict.fromkeys(cmd))
                self.game_state._published_snapshot = self.game_state._build_raw_snapshot_locked()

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

        if match_id and self.game_state.match_id != match_id:
            if state_type != "MatchGameRoomStateType_MatchCompleted":
                if self.game_state.match_id is not None:
                    logger.info("New match detected (%s); resetting coaching state.", match_id)
                    self.game_state.reset()
                    self._reset_match_trackers()
                self.game_state.note_game_identity(str(match_id))
                if self.draft_state.is_active:
                    self.draft_state.is_active = False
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
            self._prev_coach_snap = {}
            self._analyzed_deck_identity = ""
            self._last_sideboard_key = None
            if self.coach._game_plan_mgr is not None:
                self.coach._game_plan_mgr.reset()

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

        assessment = self._safe_assess(coach_snap)
        self._emit_ui_state(coach_snap, assessment=assessment)

        # Background Deck Playbook + CardFacts prefetch (once per deck identity)
        self._maybe_start_deck_analysis(coach_snap)

        # Background GamePlan refresh
        self._maybe_refresh_game_plan(coach_snap)

        # Bo3 Sideboarding advice
        if self._is_sideboard_decision(coach_snap):
            self._maybe_advise_sideboard(coach_snap)
            self._prev_coach_snap = coach_snap
            return

        # Smart triggers
        triggers = self.trigger_detector.check_triggers(self._prev_coach_snap, coach_snap)
        self._prev_coach_snap = coach_snap

        if triggers:
            primary = self._pick_primary_trigger(triggers)
            turn = coach_snap.get("turn") or {}
            tkey = (
                coach_snap.get("match_id"),
                turn.get("turn_number"),
                turn.get("priority_player"),
                turn.get("phase"),
                turn.get("step"),
                pending or "",
                primary,
            )
            with self._lock:
                if tkey == self._last_trigger_key:
                    return
                self._last_trigger_key = tkey

            threat = self.trigger_detector._last_threat if primary == "threat_detected" else None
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
        coach_snap = build_coach_snapshot(self.game_state)
        turn_num = int((coach_snap.get("turn") or {}).get("turn_number") or 0)
        if not force and turn_num <= 0 and not coach_snap.get("pending_decision"):
            return ""
        if turn_num <= 0 and not coach_snap.get("pending_decision") and not coach_snap.get("hand"):
            msg = "Waiting for an active MTG Arena match in Player.log."
            self._emit_status(msg)
            return msg

        if not self._advice_lock.acquire(blocking=force):
            return ""
        started = time.perf_counter()
        try:
            self._apply_settings_to_coach()
            style = getattr(self.coach, "advice_style", "quick")
            advice = self.coach.get_advice(
                coach_snap,
                trigger=trigger,
                style=style,
                threat=threat,
                narration_mode="advisor",
            )
            elapsed_ms = int((time.perf_counter() - started) * 1000)
            clean = str(advice or "").strip().removeprefix(LOCAL_FALLBACK_PREFIX).strip()
            self._record_llm_call(
                kind=trigger or ("manual" if force else "advice"),
                advice=clean,
                elapsed_ms=elapsed_ms,
                error=clean if is_backend_error_text(clean) else "",
            )
            if clean and not is_backend_error_text(clean):
                self._emit_advice(clean)
            elif clean:
                self._emit_status(clean)
            return clean
        except Exception as exc:
            elapsed_ms = int((time.perf_counter() - started) * 1000)
            err = f"Advice error: {exc}"
            self._record_llm_call(kind=trigger or "advice", advice="", elapsed_ms=elapsed_ms, error=str(exc))
            self._emit_status(err)
            logger.warning("Advice request failed: %s", exc)
            return ""
        finally:
            self._advice_lock.release()

    def ask_question(self, question: str) -> str:
        """Answer a free-form player question about the current board, deck, or outs."""
        q = str(question or "").strip()
        if not q:
            return ""
        coach_snap = build_coach_snapshot(self.game_state)
        with self._advice_lock:
            started = time.perf_counter()
            try:
                self._apply_settings_to_coach()
                style = getattr(self.coach, "advice_style", "quick")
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
                if pack_key == self._last_draft_pack_key:
                    return
                self._last_draft_pack_key = pack_key
            pack_snapshot = {
                "event_name": ds.event_name,
                "set_code": ds.set_code,
                "pack_number": ds.pack_number,
                "pick_number": ds.pick_number,
                "picks_per_pack": ds.picks_per_pack,
                "cards_in_pack": list(ds.cards_in_pack),
                "picked_cards": list(ds.picked_cards),
            }
            threading.Thread(
                target=self._advise_draft_pack,
                args=(pack_snapshot,),
                daemon=True,
                name="open-coach-draft",
            ).start()
            return

        if ds.is_sealed and ds.sealed_pool and not ds.sealed_analyzed:
            ds.sealed_analyzed = True
            pool_ids = list(ds.sealed_pool)
            set_code = ds.set_code
            threading.Thread(
                target=self._advise_sealed_pool,
                args=(pool_ids, set_code),
                daemon=True,
                name="open-coach-sealed",
            ).start()
            return

        if not ds.is_active and len(ds.last_completed_pool) >= 30:
            pool_key = tuple(ds.last_completed_pool)
            with self._lock:
                if pool_key == self._last_completed_pool_key:
                    return
                self._last_completed_pool_key = pool_key
            threading.Thread(
                target=self._advise_limited_build,
                args=(list(ds.last_completed_pool), ds.set_code, ds.event_name),
                daemon=True,
                name="open-coach-limited-build",
            ).start()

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
        picked_ids = list(pack_snapshot.get("picked_cards") or [])

        role_set = reviewed_event_set(event_name, set_code)
        draft_stats = self._get_draft_stats()

        eval_map: dict[int, Any] = {}
        evaluations: list[Any] = []
        try:
            fmt_context = None
            if set_code:
                pair_stats = draft_stats.get_color_pair_stats(set_code)
                fmt_context = draft_guidance.format_context_from_pair_stats(pair_stats)

            pool_norm = []
            for gid in picked_ids:
                info = with_role(card_lookup.enrich_with_oracle_text(gid), role_set)
                st = (
                    draft_stats.get_draft_rating(info["name"], set_code)
                    if set_code and info.get("name")
                    else None
                )
                pool_norm.append(draft_guidance.normalize_card(info, stats=st))

            pack_norm = []
            for gid in pack_ids:
                info = with_role(card_lookup.enrich_with_oracle_text(gid), role_set)
                st = (
                    draft_stats.get_draft_rating(info["name"], set_code)
                    if set_code and info.get("name")
                    else None
                )
                pack_norm.append(draft_guidance.normalize_card(info, stats=st))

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

        cards: list[dict[str, Any]] = []
        for idx, gid in enumerate(pack_ids):
            info = with_role(card_lookup.enrich_with_oracle_text(gid), role_set)
            info["grp_id"] = gid
            info["pack_index"] = idx
            ev = eval_map.get(gid)
            if ev is not None:
                info["gih_wr"] = ev.gih_wr_pct / 100.0 if ev.gih_wr_pct else None
                info["composite_score"] = ev.score
                info["pick_reason"] = ev.reasons[0] if ev.reasons else ""
                info["all_reasons"] = list(ev.reasons)
                info["tier"] = ev.tier
                info["best_pair"] = ev.lane
                info["wheel_probability"] = ev.wheel_probability
            cards.append(info)
        cards.sort(key=lambda c: float(c.get("composite_score") or c.get("gih_wr") or 0.0), reverse=True)

        pool = [
            {**with_role(card_lookup.enrich_with_oracle_text(gid), role_set), "grp_id": gid}
            for gid in picked_ids
        ]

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

        spoken = self._format_draft_advice(
            rec, cards, pack_number, pick_number, format_pick_recommendation, evaluations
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
    ) -> str:
        by_id = {c["grp_id"]: c for c in cards}
        picks = rec.get("picks") or []
        names = [by_id[gid].get("name", str(gid)) for gid in picks if gid in by_id]
        if not names and rec.get("pick_names"):
            names = [str(n) for n in rec["pick_names"] if n]
        reason = str(rec.get("reason") or rec.get("summary") or "").strip()
        plan = str(rec.get("plan") or "").strip()
        if names:
            pick_str = " and ".join(names)
            parts = [f"Pack {pack_number} Pick {pick_number}: Take {pick_str}."]
            if reason:
                parts.append(reason)
            if plan and plan.lower() not in reason.lower():
                parts.append(plan)
            return " ".join(parts)
        if evaluations:
            try:
                return format_pick_recommendation(evaluations)
            except Exception:
                pass
        return ""

    def _advise_sealed_pool(self, pool_ids: list[int], set_code: str) -> str:
        from arenamcp.sealed_eval import analyze_sealed_pool, format_sealed_recommendation

        draft_stats = self._get_draft_stats()
        pool_cards: list[dict[str, Any]] = []
        for gid in pool_ids:
            info = card_lookup.enrich_with_oracle_text(gid)
            info["grp_id"] = gid
            if set_code and info.get("name"):
                st = draft_stats.get_draft_rating(info["name"], set_code)
                if st is not None:
                    info["gih_wr"] = st.gih_wr
            pool_cards.append(info)

        analysis = analyze_sealed_pool(pool_cards, set_code, draft_stats)
        spoken = format_sealed_recommendation(analysis)
        if spoken:
            self._emit_advice(f"Sealed pool: {spoken}")
        return spoken

    def _advise_limited_build(self, pool_ids: list[int], set_code: str, event_name: str) -> str:
        from arenamcp.card_facts.limited_roles import reviewed_event_set, with_role
        from arenamcp.limited_deck import build_fallback_deck

        role_set = reviewed_event_set(event_name, set_code)
        pool = [
            {**with_role(card_lookup.enrich_with_oracle_text(gid), role_set), "grp_id": gid}
            for gid in pool_ids
        ]
        try:
            fallback = build_fallback_deck(pool)
            result = self._draft_advisor.build_deck(
                pool, fallback, format_kind="draft", event_name=event_name
            )
        except Exception as exc:
            logger.debug("Limited deck recommendation skipped: %s", exc)
            return ""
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
        with self._lock:
            if skey == self._last_sideboard_key:
                return
            self._last_sideboard_key = skey

        def _run_sb() -> None:
            main = [card_lookup.enrich_with_oracle_text(gid) for gid in deck_ids]
            side = [card_lookup.enrich_with_oracle_text(gid) for gid in side_ids]
            opp = [card_lookup.enrich_with_oracle_text(gid) for gid in opp_ids]
            try:
                rec = self.coach.recommend_sideboard(main, side, opp)
            except Exception as exc:
                logger.debug("Sideboard recommendation failed: %s", exc)
                return
            if rec and not is_backend_error_text(rec):
                self._emit_advice(f"Sideboard: {rec.strip()}")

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
