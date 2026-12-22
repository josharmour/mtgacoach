"""MTGA game state tracking from parsed log events.

This module provides the GameState class that maintains a complete
snapshot of the current game state from parsed MTGA log events.

Supporting pieces live in sibling modules (extracted 2026-07-23) and are
re-exported here so the public API is unchanged:
- gamestate_models: ZoneType/GameObjectKind enums, GameObject/Zone/Player/TurnInfo dataclasses
- gamestate_transforms: GRE payload normalization helpers
- gamestate_decisions: GRE decision-message handlers
- gamestate_persistence: match-state save/load/resume helpers
"""

import copy
import logging
import re
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from arenamcp.card_db import is_unknown_card_name
from arenamcp.combat_keywords import ability_keywords
from arenamcp.commentary.events import journal_event
from arenamcp.decision_clock import event_wall_time, timeout_entry, timer_entry
from arenamcp.gamestate_annotations import _GameStateAnnotationsMixin
from arenamcp.gamestate_decisions import (
    _DECISION_RESPONSE_TYPES,
    _KNOWN_REQ_TYPES,
    _auto_clear_stale_decision,
    _build_rules_engine_snapshot,
    _handle_actions_available,
    _handle_decision_message,
    _handle_pay_costs,
    _handle_select_n_req,
    _resolve_request_source_context,
    _set_simple_decision,
)
from arenamcp.gamestate_models import (
    GameObject,
    GameObjectKind,
    Player,
    TurnInfo,
    Zone,
    ZoneType,
    _parse_object_kind,
    _parse_zone_type,
    is_object_visible_to_seat,
)
from arenamcp.gamestate_persistence import (
    MATCH_STATE_MAX_AGE,
    MATCH_STATE_PATH,
    load_match_state,
    mark_match_ended,
    save_match_state,
    validate_log_identity,
)
from arenamcp.gamestate_transforms import (
    _bounded_gre_copy,
    _coerce_int,
    _coerce_optional_int,
    _coerce_str_list,
    _collapse_gre_value,
    _collect_text_fragments,
    _detect_ui_message_kind,
    _ensure_dict_list,
    _ensure_int_list,
    _ensure_list,
    _has_stun_counter,
    _parse_attack_state,
    _parse_attacker_block_state,
    _parse_block_state,
)
from arenamcp.player_names import clean_name, clean_names

if TYPE_CHECKING:
    from arenamcp.match_validator import MatchRecording

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ZoneEvidence:
    """Source and completeness provenance for a single logical game zone."""

    source: str
    observed_state_id: int | None
    complete: bool
    freshness_ms: int
    inferred: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "observed_state_id": self.observed_state_id,
            "complete": self.complete,
            "freshness_ms": self.freshness_ms,
            "inferred": self.inferred,
        }


def summarize_state_reliability(snapshot: dict[str, Any] | None) -> dict[str, Any]:
    """Derive planner-facing reliability flags from snapshot provenance metadata.

    Accepts either a raw/enriched ``GameState`` snapshot carrying
    ``zone_evidence`` + ``state_provenance`` or a legacy snapshot carrying only
    ``hand_coverage`` / ``_log_summarized_at_gsid``.
    """
    snap = snapshot if isinstance(snapshot, dict) else {}
    prov = snap.get("state_provenance") if isinstance(snap.get("state_provenance"), dict) else {}
    ze = snap.get("zone_evidence") if isinstance(snap.get("zone_evidence"), dict) else {}
    hand_ev = ze.get("hand") if isinstance(ze.get("hand"), dict) else {}
    bf_ev = ze.get("battlefield") if isinstance(ze.get("battlefield"), dict) else {}
    stack_ev = ze.get("stack") if isinstance(ze.get("stack"), dict) else {}

    if "complete" in hand_ev:
        hand_complete = bool(hand_ev.get("complete"))
    elif "hand_complete" in prov:
        hand_complete = bool(prov.get("hand_complete"))
    else:
        hand_complete = bool((snap.get("hand_coverage") or {}).get("complete", False))

    if "complete" in bf_ev:
        battlefield_complete = bool(bf_ev.get("complete"))
    elif "battlefield_complete" in prov:
        battlefield_complete = bool(prov.get("battlefield_complete"))
    else:
        battlefield_complete = False

    if "stack_order_known" in prov:
        stack_order_known = bool(prov.get("stack_order_known"))
    elif "complete" in stack_ev:
        stack_order_known = bool(stack_ev.get("complete"))
    else:
        stack_order_known = False

    if "has_legal_request" in prov:
        has_legal_request = bool(prov.get("has_legal_request"))
    else:
        has_legal_request = bool(
            snap.get("pending_decision") or snap.get("legal_actions") or snap.get("legal_actions_raw")
        )

    if "summarized_active" in prov:
        summarized_active = bool(prov.get("summarized_active"))
    else:
        summarized_at = snap.get("_log_summarized_at_gsid", -1)
        summarized_active = isinstance(summarized_at, int) and summarized_at >= 0

    observed_state_id = prov.get("observed_state_id")
    if observed_state_id is None:
        raw_gsid = snap.get("_log_game_state_id", 0)
        observed_state_id = raw_gsid if isinstance(raw_gsid, int) and raw_gsid > 0 else None

    return {
        "source": str(prov.get("source") or "unobserved"),
        "observed_state_id": observed_state_id,
        "hand_complete": hand_complete,
        "battlefield_complete": battlefield_complete,
        "stack_order_known": stack_order_known,
        "has_legal_request": has_legal_request,
        "summarized_active": summarized_active,
        "suppress_no_outs_claim": not hand_complete or not battlefield_complete,
        "suppress_irreversible_conclusions": not battlefield_complete or summarized_active,
        "avoid_stack_sequencing_claims": not stack_order_known,
        "advisory_only": not has_legal_request,
    }


__all__ = [
    "MATCH_STATE_MAX_AGE",
    "MATCH_STATE_PATH",
    "GameObject",
    "GameObjectKind",
    "GameState",
    "Player",
    "TurnInfo",
    "Zone",
    "ZoneType",
    "create_game_state_handler",
    "create_recording_handler",
    "load_match_state",
    "mark_match_ended",
    "result_rows_for_game",
    "save_match_state",
    "validate_log_identity",
    # Re-exported private helpers — tests and sibling modules import these
    # from arenamcp.gamestate, so they must stay importable here.
    "_DECISION_RESPONSE_TYPES",
    "_KNOWN_REQ_TYPES",
    "_auto_clear_stale_decision",
    "_bounded_gre_copy",
    "_build_rules_engine_snapshot",
    "_coerce_int",
    "_coerce_optional_int",
    "_coerce_str_list",
    "_collapse_gre_value",
    "_collect_text_fragments",
    "_detect_ui_message_kind",
    "_ensure_dict_list",
    "_ensure_int_list",
    "_ensure_list",
    "_handle_actions_available",
    "_handle_decision_message",
    "_handle_pay_costs",
    "_handle_select_n_req",
    "_parse_attack_state",
    "_parse_attacker_block_state",
    "_parse_block_state",
    "_parse_object_kind",
    "_parse_zone_type",
    "_resolve_request_source_context",
    "_set_simple_decision",
]

_MANA_COLOR_MAP = {
    "ManaColor_White": "W",
    "ManaColor_Blue": "U",
    "ManaColor_Black": "B",
    "ManaColor_Red": "R",
    "ManaColor_Green": "G",
    "ManaColor_Colorless": "C",
    "ManaColor_Any": "Any",
}


def _same_game(a: tuple | None, b: tuple | None) -> bool:
    """Whether two (match_id, game_number) identities can be the same game.

    An unknown part matches anything: IntermissionReq's reset clears the
    match id, and a payload without gameNumber can't tell games apart.
    """
    if not a or not b:
        return True
    (match_a, game_a), (match_b, game_b) = a, b
    if match_a and match_b and match_a != match_b:
        return False
    return not (game_a and game_b and game_a != game_b)


def result_rows_for_game(results: list, game_number: int | None) -> list[dict]:
    """The result rows that describe game *game_number*, best first.

    Arena lists every finished game of the match (ResultSpec has no game
    number), so the start of a Bo3 game 2 already carries game 1's row and
    game 2's end carries both. The game's own MatchScope_Game row comes first
    and the match-scope rows are a fallback; rows only for earlier games
    describe nothing about this one.
    """
    rows = [row for row in results or [] if isinstance(row, dict)]
    game_rows = [row for row in rows if row.get("scope") == "MatchScope_Game"]
    match_rows = [row for row in rows if row.get("scope") in ("MatchScope_Match", "")]
    if not game_rows:
        return match_rows
    if not game_number:
        return [game_rows[-1], *match_rows]
    if len(game_rows) < game_number:
        return []
    return [game_rows[game_number - 1], *match_rows]


def _door_token_specs(
    text: str, face_name: str | None
) -> list[tuple[str | None, int, int, int, tuple[str, ...], str]]:
    """The creature tokens a Room face's locked door promises (#112).

    Reads only "When you unlock this door, create ..." clauses in ``text``
    (lower-cased; each face's own text — mtgadb has no '---' separator to
    split on). Entries: (face name or None, count, power, toughness,
    keywords, token name).
    """
    from arenamcp.line_search_moves import token_specs

    out: list[tuple[str | None, int, int, int, tuple[str, ...], str]] = []
    for raw_line in (text or "").splitlines():
        low = raw_line.lower()
        idx = low.find("when you unlock this door")
        if idx < 0:
            continue
        for count, power, toughness, keywords, tok_name in token_specs(low[idx:]) or []:
            out.append((face_name, count, power, toughness, keywords, tok_name))
    return out


def _token_matches_door_spec(token: "GameObject", specs: list[tuple]) -> bool:
    """True if a battlefield token's body and type match a door's promised token.

    Used only when Arena sent no ``objectSourceGrpId`` for the token, so the
    creating card can't be read directly.
    """
    subtypes = {str(s).lower() for s in token.subtypes}
    for _face, _count, power, toughness, _keywords, tok_name in specs:
        try:
            if token.power is not None and int(token.power) != power:
                continue
            if token.toughness is not None and int(token.toughness) != toughness:
                continue
        except (TypeError, ValueError):
            continue
        words = {w for w in re.split(r"[\s,]+", (tok_name or "").lower()) if w and w != "token"}
        if words and words & subtypes:
            return True
    return False


_OFF_HAND_LAND_PLAY_RE = re.compile(
    r"\bplay\s+(?:a\s+)?lands?(?:\s+cards?)?(?:\s+and\s+cast\b[^.\n]*)?\s+from\s+"
    r"(?:the\s+top\s+of\s+your\s+library|your\s+graveyard)\b",
    re.IGNORECASE,
)


def _oracle_grants_off_hand_land_play(text: str) -> bool:
    """True when Oracle text has a static/continuous ability allowing land plays from library/graveyard."""
    if not text:
        return False
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        match = _OFF_HAND_LAND_PLAY_RE.search(line)
        if match and ":" not in line[: match.start()]:
            return True
    return False


class GameState(_GameStateAnnotationsMixin):
    """Maintains complete game state from parsed MTGA log events.

    This class tracks zones, game objects, players, and turn information
    as they are updated via GameStateMessage events from the log parser.

    #112: Room doors whose promised token has already appeared
    (``room_door_token_seen``) and the per-grp_id door-facts cache
    (``_room_door_facts``) are set by ``_apply_field_defaults``.

    Snapshot architecture
    ---------------------
    There is a single canonical snapshot pipeline:

    1. **_published_snapshot** -- An immutable ``dict`` rebuilt (under
       ``_state_lock``) every time mutable state changes.  All readers
       go through ``get_published_snapshot()`` which returns either a
       deep-copy or a read-only reference.

    2. **get_snapshot()** -- A convenience layer on top of (1) that
       enriches game-object dicts with card names (for the TUI).

    3. **_game_end_data** -- When a game ends, ``prepare_for_game_end()``
       atomically captures the result and a copy of ``_published_snapshot``
       into this single dict, then sets ``game_ended_event``.  The coaching
       loop calls ``consume_game_end()`` to retrieve and clear it in one
       step.
    """

    # Fields that are reset when a new match starts.  Grouped here so that
    # ``__init__`` and ``reset()`` stay in sync automatically.
    # Entries whose value is a *type* (``dict``, ``list``, ``set``) get a
    # fresh instance; everything else is used as a literal default.
    # Set by _apply_field_defaults from _RESETTABLE_DEFAULTS below.
    room_door_token_seen: set[int]
    _room_door_facts: dict[int, tuple[bool, list[tuple]]]

    _RESETTABLE_DEFAULTS: dict[str, Any] = {
        # Core game data
        "zones": dict,
        "game_objects": dict,
        "players": dict,
        # Local player tracking
        "local_seat_id": None,
        "_seat_source": 0,
        # Opponent card history
        "played_cards": dict,
        "_seen_instances": set,
        # Combat step tracking
        "_pending_combat_steps": list,
        "_last_combat_step_time": 0,
        # Stack update tracking
        "_last_stack_update_time": 0,
        # Untap prevention
        "_untap_prevention": set,
        "_in_untap_step": False,
        # Persistent AnnotationType_Attachment records: annotation id ->
        # (aura/equipment instance id, the object it is attached to). The log
        # has no attachedToId on objects; this is how log mode learns that our
        # Pacifism sits on their Serra Angel (bridge mode reads AttachedToId).
        "_attachments": dict,
        # Persistent loss-of-all annotations and the native GRE abilities they
        # masked, until a newer explicit ability list supersedes that evidence.
        "_ability_loss_targets": dict,
        "_masked_hexproof_targets": dict,
        "_masked_ability_ids": dict,
        # Persistent player-targeted AnnotationType_AddAbility records:
        # annotation id -> (sorted seat_ids, sorted ability_grp_ids). Cleared on
        # GameStateType_Full and popped on diffDeletedPersistentAnnotationIds.
        "_player_ability_annotations": dict,
        # Id-less / direct player-targeted ability grants (seat_id -> set[int]).
        "_player_direct_abilities": dict,
        # Per-grp_id cache for static top-of-library/graveyard land-play effects.
        "_off_hand_land_play_cache": dict,
        # Each blocker's attackerInstanceIds from this turn's DeclareBlockersReqs
        # ({"turn": n, "options": {blocker: [attackers]}}, gamestate_decisions).
        "_blocker_options": dict,
        # Decision tracking
        "pending_decision": None,
        "decision_seat_id": None,
        "decision_context": None,
        "decision_timestamp": 0,
        "last_cleared_decision": None,
        "legal_actions": list,
        "legal_actions_raw": list,
        # Match tracking
        "match_id": None,
        # gameInfo.gameNumber: 1, 2, 3 in a best-of-three (they share match_id)
        "game_number": None,
        "log_game_state_id": 0,
        "log_summarized_at_gsid": -1,
        "_hand_invalidated_by_summary": False,
        "_battlefield_invalidated_by_summary": False,
        "_stack_invalidated_by_summary": False,
        "_graveyard_invalidated_by_summary": False,
        "_exile_invalidated_by_summary": False,
        "_library_invalidated_by_summary": False,
        # Per-zone provenance metadata keyed by zone_id
        "_zone_provenance_meta": dict,
        "_last_state_source": "unobserved",
        "_last_state_observed_mono": None,
        "_last_full_state_id": None,
        "_last_full_state_mono": None,
        "opponent_name": "",
        "player_names": dict,
        "_player_names_match_id": None,
        "format_name": "",
        "event_id": "",
        "deck_name": "",
        "arena_deck_id": "",
        # Deck list
        "deck_cards": list,
        "_draw_inventory": None,
        # Connection deck provenance. ConnectResp can precede the room ID,
        # including between two known matches, and carries no match ID itself.
        "_connection_deck_metadata": None,
        "_awaiting_connection_match_id": None,
        # Annotation-derived event tracking
        "recent_events": list,
        "raw_gre_events": list,
        "damage_taken": dict,
        "revealed_cards": dict,
        # Per-instance reveal records: instance id -> {grp_id, name, owner,
        # zone at reveal time, retired}. A card revealed into a hidden hand is
        # a GameObjectType_RevealedCard stand-in whose zoneId is that hand; the
        # GRE retires it with AnnotationType_RevealedCardDeleted.
        "revealed_instances": dict,
        # ── Phase 1 turbo-charge state ──
        # Designations: seat_id -> set of active designations (monarch, initiative, city's blessing, day/night)
        "designations": dict,
        # Dungeon status: seat_id -> {"dungeon": name, "room": room_name}
        "dungeon_status": dict,
        # Action history: rolling buffer of recent player actions
        "action_history": list,
        # ModifiedLife annotation ids already counted into life gained
        "_life_annotation_ids": set,
        "_player_counter_annotation_ids": set,
        "_terminal_life_annotation_ids": set,
        # Timer state from GRE
        "timer_state": dict,
        # Latest report of each GRE timer, timerId -> (timer, wall time, turn),
        # and timerId -> seat (decision_clock.seat_entry builds timer_state).
        "gre_timers": dict,
        "gre_timer_seats": dict,
        # Temporary engine-busy signals from obscure GRE annotations
        "engine_busy_flags": dict,
        "engine_busy_until": 0.0,
        # Sideboard cards (populated between BO3 games from SubmitDeckReq)
        "sideboard_cards": list,
        # Pre-warmed card name cache (grp_id -> name)
        "_card_name_cache": dict,
        # Room doors (#112): battlefield Room instance ids whose promised door
        # token ("When you unlock this door, create ...") has already appeared.
        # Sticky for the game: the Demon that later dies must not read as an
        # incoming threat again. Paired with the per-grp_id door-facts cache.
        "room_door_token_seen": set,
        "_room_door_facts": dict,
        # Commander & Format tracking
        "commander_grp_ids": list,
        "commander_casts": dict,
        "format_profile": None,
    }

    # A fresh board within one BO3 room retains the seat and submitted deck.
    _ROOM_FIELDS = frozenset(
        {
            "match_id",
            "local_seat_id",
            "_seat_source",
            "player_names",
            "_player_names_match_id",
            "opponent_name",
            "format_name",
            "event_id",
            "deck_name",
            "arena_deck_id",
            "format_profile",
            "deck_cards",
            "sideboard_cards",
            "commander_grp_ids",
            "_connection_deck_metadata",
            "_awaiting_connection_match_id",
            "_card_name_cache",
        }
    )

    def _apply_field_defaults(self, *, keep_room: bool = False) -> None:
        """Set every resettable field to its default value.

        For entries whose value is a *type* (``dict``, ``list``, ``set``),
        a fresh instance is created.  For everything else the value is
        used directly.
        """
        for attr, default in self._RESETTABLE_DEFAULTS.items():
            if keep_room and attr in self._ROOM_FIELDS:
                continue
            if isinstance(default, type):
                setattr(self, attr, default())
            else:
                setattr(self, attr, default)

    def __init__(self) -> None:
        """Initialize empty game state."""
        # Apply all resettable field defaults
        self._apply_field_defaults()

        # Non-resettable fields (survive across matches)
        self.turn_info: TurnInfo = TurnInfo()
        self._max_recent_events: int = 50
        self._max_raw_gre_events: int = 40
        self._max_snapshot_raw_gre_events: int = 20
        self._raw_gre_sequence: int = 0
        self._commentary_journal: list[dict] = []
        self._commentary_event_number = 0

        # Persists across reset() so the coaching loop can read it after
        # match ends.  Cleared by take_game_end(), and when another game
        # starts (see _note_game_identity_locked).
        self.last_game_result: str | None = None  # "win", "loss", "draw", or None
        # The game last_game_result belongs to: (match_id, game_number).
        # 2026-10-19: a result the loop never took rode into the next games
        # (prepare_for_game_end reused a stale "win", finalMatchResult was
        # skipped, the live game read as finished). It never outlives its game.
        self._result_game: tuple[str | None, int | None] | None = None

        # ── Cross-thread game-end signaling ──
        # The parser thread calls prepare_for_game_end() which atomically
        # stores the ended game's match id, game number, result and final
        # snapshot into _game_end_data and sets game_ended_event.  The
        # coaching loop calls take_game_end() to retrieve and clear it, once.
        self.game_ended_event: threading.Event = threading.Event()
        self._game_end_data: dict[str, Any] | None = None
        # The most recent game end ({match_id, game_number, result, taken}),
        # kept after the loop takes the signal and cleared when another game
        # starts: game_over_signalled() and finalMatchResult read it.
        self._ended_game: dict[str, Any] | None = None

        # Backward-compatible alias -- standalone.py and server.py read
        # _pre_reset_snapshot directly in a few places.
        self._pre_reset_snapshot: dict | None = None

        # Last-game stash for Bo3 sideboarding: the IntermissionReq handler
        # calls reset() between games, wiping played_cards/players BEFORE the
        # sideboard screen. prepare_for_game_end() refreshes this stash right
        # before that reset; bounded to the last completed game only.
        self._last_game_played_cards: dict[int, list[int]] = {}
        self._last_game_opponent_seat: int | None = None

        # Log facts collected by registered annotation observers (e.g. damage,
        # combat deaths, zone transfers). Kept across reset(); each fact carries
        # its match id, game number, turn and the time it was seen.
        self._observer_facts: dict[str, deque] = {}
        self._observer_fact_seqs: dict[str, int] = {}
        self._opponent_emotes: deque = deque(maxlen=32)
        self._emote_seq = 0

        # Published immutable snapshot for lock-safe readers
        self._state_lock = threading.RLock()
        self._published_snapshot: dict[str, Any] = {}
        self.publish_snapshot()

    def reset(self, *, keep_room: bool = False) -> None:
        """Reset for a new game, optionally keeping the existing room and deck.

        Clears all per-game fields via ``_apply_field_defaults()``.
        Fields that must survive across matches (``last_game_result``,
        ``game_ended_event``, ``_game_end_data``, ``_ended_game``,
        ``_pre_reset_snapshot``) are intentionally preserved -- they are
        consumed by the coaching loop after the reset.
        """
        logger.info("Resetting GameState (keep room: %s)", keep_room)
        self._apply_field_defaults(keep_room=keep_room)
        self.log_game_state_id = 0  # gameStateIds restart every game
        self.log_summarized_at_gsid = -1
        self.turn_info = TurnInfo()
        self._raw_gre_sequence = 0
        self._commentary_journal = []
        self._commentary_event_number = 0
        self.publish_snapshot()

    def capture_connection_deck(self) -> None:
        """Remember fresh GRE deck metadata until its match identity is known.

        A preceding room event consumes the connection immediately. Otherwise
        only the next new room or authoritative gameInfo can associate it; no
        elapsed-time guess or prior deck contents establishes ownership.
        """
        self._draw_inventory = None
        bound_match = self._awaiting_connection_match_id
        self._connection_deck_metadata = {
            "match_id": bound_match,
            "unbound": bound_match is None,
            "deck_cards": list(self.deck_cards),
            "sideboard_cards": list(self.sideboard_cards),
            "commander_grp_ids": list(self.commander_grp_ids),
            "format_profile": self.format_profile,
            "local_seat_id": self.local_seat_id,
            "seat_source": self._seat_source,
            "card_name_cache": dict(self._card_name_cache),
        }
        self._awaiting_connection_match_id = None

    def connection_deck_for_match(self, match_id: str) -> dict | None:
        """Return only fresh or explicitly associated metadata for a boundary."""
        metadata = self._connection_deck_metadata
        if metadata and (
            metadata.get("unbound")
            or metadata.get("match_id") == match_id
            or (self.match_id is None and metadata.get("match_id") is None)
        ):
            return dict(metadata)
        return None

    def restore_connection_deck(self, metadata: dict, match_id: str) -> None:
        """Restore this connection's deck facts after clearing the previous game."""
        self.deck_cards = list(metadata["deck_cards"])
        self.sideboard_cards = list(metadata["sideboard_cards"])
        self.commander_grp_ids = list(metadata["commander_grp_ids"])
        self.format_profile = metadata["format_profile"]
        self._card_name_cache = dict(metadata["card_name_cache"])
        if metadata.get("local_seat_id") is not None:
            self.local_seat_id = metadata["local_seat_id"]
            self._seat_source = metadata["seat_source"]
        self._connection_deck_metadata = dict(metadata, match_id=match_id, unbound=False)
        self._awaiting_connection_match_id = None

    def prepare_for_game_end(self) -> None:
        """Capture final state and infer result BEFORE reset().

        Called by the IntermissionReq handler (parser thread) right before
        ``reset()`` wipes the board.  Atomically stores the ended game's
        match id and game number, its result and a copy of the current
        published snapshot into ``_game_end_data``, then sets
        ``game_ended_event`` so the coaching loop detects it immediately.
        The record names its game so the loop never applies it to another
        one (2026-10-19: an untaken "win" was applied to the next match).
        """
        with self._state_lock:
            match_id, game_number = self.match_id, self.game_number
            ended = self._ended_game
            if match_id is None and ended is not None:
                # After the reset the match id is gone: still the ended game.
                match_id = ended.get("match_id")
                game_number = game_number or ended.get("game_number")
            # Called again for a game already ended and reset (the log's
            # IntermissionReq after the bridge ended it): its board is gone.
            repeat = (
                ended is not None
                and not self.played_cards
                and not self.game_objects
                and _same_game((ended.get("match_id"), ended.get("game_number")), (match_id, game_number))
            )

            # 1. Infer game result from the strongest available end-state signal
            result = self._current_result_locked()
            if not result:
                inferred = (
                    self._infer_result_from_player_status_locked()
                    or self._infer_result_from_life_totals_locked()
                )
                result = self._record_match_result_locked(inferred, "prepare_for_game_end")

            # 2. Capture the published snapshot (already built, no enrichment
            #    overhead).  Deep-copy so it is immune to the upcoming reset().
            final_snapshot = copy.deepcopy(self._published_snapshot)

            # 3. Bundle identity + result + snapshot atomically. A repeat for
            #    a game whose record is still pending keeps the first
            #    snapshot: after the reset the board is empty.
            pending = self._game_end_data
            if pending is not None and _same_game(
                (pending.get("match_id"), pending.get("game_number")), (match_id, game_number)
            ):
                pending["match_id"] = pending.get("match_id") or match_id
                pending["game_number"] = pending.get("game_number") or game_number
                pending["result"] = result or pending.get("result")
                final_snapshot = pending.get("snapshot") or final_snapshot
                pending["snapshot"] = final_snapshot
            else:
                if pending is not None:
                    # Only a log catch-up ends two games between loop polls.
                    logger.info(
                        "Replacing the untaken game end of match %s game %s",
                        pending.get("match_id"),
                        pending.get("game_number"),
                    )
                self._game_end_data = {
                    "match_id": match_id,
                    "game_number": game_number,
                    "result": result,
                    "snapshot": final_snapshot,
                    "source": "game end",
                }
                # The loop already took this game's end (the bridge's, before
                # the log had the result): this one's result supersedes it.
                if (
                    ended is not None
                    and ended.get("taken")
                    and result
                    and result != ended.get("result")
                    and _same_game((ended.get("match_id"), ended.get("game_number")), (match_id, game_number))
                ):
                    self._game_end_data["correction"] = True
            self._ended_game = {
                "match_id": match_id,
                "game_number": game_number,
                "result": self._game_end_data.get("result"),
                "taken": False,
                # A delayed finalMatchResult still needs this game's identity
                # after reset() and take_game_end() discard the full snapshot.
                "local_seat_id": (
                    ended.get("local_seat_id")
                    if repeat and ended.get("local_seat_id") is not None
                    else self.local_seat_id
                ),
                "local_team_id": (
                    ended.get("local_team_id")
                    if repeat and ended.get("local_team_id") is not None
                    else self._get_local_team_id_locked()
                ),
            }
            if not repeat:
                # Keep backward-compatible alias for external readers
                self._pre_reset_snapshot = final_snapshot

                # 3b. Stash opponent play history for between-games sideboarding:
                # the upcoming reset() wipes played_cards and players, and the
                # sideboard screen only appears after that reset. Overwritten on
                # every game end so it stays bounded to the last game.
                self._last_game_played_cards = {
                    seat_id: list(cards) for seat_id, cards in self.played_cards.items()
                }
                self._last_game_opponent_seat = self.opponent_seat_id

        # 4. Signal the coaching loop (Event.set is thread-safe on its own)
        self.game_ended_event.set()
        logger.info(
            f"Game-end prepared: result={self._ended_game.get('result')}, "
            f"match={match_id} game={game_number}, snapshot={'yes' if final_snapshot else 'no'}"
        )

    def take_game_end(self) -> dict[str, Any] | None:
        """Take the pending game-end record, exactly once.

        Called by the coaching loop after detecting ``game_ended_event``.
        Returns ``{"match_id", "game_number", "result", "snapshot", "source"}``
        (plus ``"correction": True`` when finalMatchResult overrides a result
        the loop already took), or None. Clears the event and the pending
        fields; the ended game's identity stays for ``game_over_signalled()``
        and finalMatchResult until another game starts.
        """
        with self._state_lock:
            record = self._game_end_data
            if record is None and (self.last_game_result or self._pre_reset_snapshot):
                # Fallback: a caller set the legacy fields individually.
                record = {
                    "match_id": None,
                    "game_number": None,
                    "result": self.last_game_result,
                    "snapshot": self._pre_reset_snapshot,
                    "source": "legacy",
                }

            # Clear all game-end state
            self._game_end_data = None
            self._pre_reset_snapshot = None
            self.last_game_result = None
            self._result_game = None
            if self._ended_game is not None:
                self._ended_game["taken"] = True

        self.game_ended_event.clear()
        return dict(record) if record else None

    def consume_game_end(self) -> tuple[str | None, dict | None]:
        """Consume the game-end signal and return (result, snapshot).

        Older form of ``take_game_end()`` without the game's identity.

        Returns:
            Tuple of (result, final_snapshot) where result is "win",
            "loss", or None, and final_snapshot is the board state dict
            captured before reset().
        """
        record = self.take_game_end() or {}
        return record.get("result"), record.get("snapshot")

    def game_over_signalled(self) -> bool:
        """A game ended and no other game has started since.

        Scoped to that game: the next game's gameInfo (or a new match) clears
        it. 2026-10-19: the bare event, never consumed under tactical coaching, stayed
        set through the following games, so concede and Oops read every later
        game as already over.
        """
        with self._state_lock:
            return self._ended_game is not None

    def last_ended_game(self) -> dict[str, Any] | None:
        """The most recent game end ({match_id, game_number, result, taken}), or None."""
        with self._state_lock:
            return dict(self._ended_game) if self._ended_game is not None else None

    def apply_final_match_result(
        self, match_id: str | None, result: str | None, source: str = "finalMatchResult"
    ) -> str:
        """Attach MatchCompleted's authoritative result to that match's game end.

        Returns what happened: "updated"/"unchanged" (the pending record took
        it), "corrected" (the loop already took this game's end with another
        result: a correction record for the same game is signalled),
        "signalled" (no game end was seen for this match: one is signalled and
        the loop decides whether it watched that game) or "none".
        """
        if not result:
            return "none"

        def for_match(record: dict | None) -> bool:
            return record is not None and (match_id is None or record.get("match_id") in (None, match_id))

        signal = False
        with self._state_lock:
            ended = self._ended_game
            pending = self._game_end_data
            if for_match(pending):
                previous = pending.get("result")
                pending["result"] = result
                pending["source"] = source
                pending["match_id"] = pending.get("match_id") or match_id
                if for_match(ended):
                    ended["result"] = result
                self.last_game_result = result
                self._result_game = (pending["match_id"], pending.get("game_number"))
                outcome = "unchanged" if previous == result else "updated"
            elif for_match(ended):
                previous = ended.get("result")
                if previous == result:
                    outcome = "unchanged"
                else:
                    self._game_end_data = {
                        "match_id": ended.get("match_id") or match_id,
                        "game_number": ended.get("game_number"),
                        "result": result,
                        "snapshot": None,
                        "source": source,
                        "correction": True,
                    }
                    ended["result"] = result
                    outcome = "corrected"
                    signal = True
            else:
                if pending is not None:
                    logger.info(
                        "Replacing the untaken game end of match %s with match %s's (%s)",
                        pending.get("match_id"),
                        match_id,
                        source,
                    )
                previous = None
                snapshot = self._pre_reset_snapshot
                if not isinstance(snapshot, dict) or snapshot.get("match_id") != match_id:
                    live_snapshot = self._published_snapshot
                    if (
                        match_id is not None
                        and isinstance(live_snapshot, dict)
                        and live_snapshot.get("match_id") == match_id
                    ):
                        snapshot = copy.deepcopy(live_snapshot)
                    else:
                        snapshot = None
                game_number = snapshot.get("game_number") if isinstance(snapshot, dict) else None
                self._game_end_data = {
                    "match_id": match_id,
                    "game_number": game_number,
                    "result": result,
                    "snapshot": snapshot,
                    "source": source,
                }
                self._ended_game = {
                    "match_id": match_id,
                    "game_number": game_number,
                    "result": result,
                    "taken": False,
                }
                self.last_game_result = result
                self._result_game = (match_id, game_number)
                outcome = "signalled"
                signal = True
        if previous and previous != result:
            logger.info("Updated game result: %s -> %s (%s)", previous, result, source)
        if signal:
            self.game_ended_event.set()
        return outcome

    def record_player_names(self, match_id, participants):
        """Bind public room names to seats, including the local player."""
        if not match_id or match_id != self.match_id:
            return
        with self._state_lock:
            if self._player_names_match_id != match_id:
                self.player_names = {}
                self._player_names_match_id = match_id
            for participant in participants:
                if not isinstance(participant, dict):
                    continue
                seat = participant.get("systemSeatId")
                raw = (
                    participant.get("playerName")
                    or participant.get("screenName")
                    or participant.get("userName")
                )
                self.player_names.update(
                    clean_names({seat: clean_name(raw)}) if isinstance(seat, (int, str)) else {}
                )
            self.publish_snapshot()

    def note_game_identity(self, match_id: str | None, game_number: int | None = None) -> None:
        """A game was seen starting (a new match room): forget other games' results and ends."""
        with self._state_lock:
            self._note_game_identity_locked(match_id, game_number)

    def _note_game_identity_locked(self, match_id: str | None, game_number: int | None) -> None:
        identity = (match_id, game_number)
        if match_id and self._player_names_match_id not in (None, match_id):
            self.player_names = {}
            self._player_names_match_id = None
        if self.last_game_result and not _same_game(self._result_game, identity):
            logger.info(
                "Cleared the previous game's result %s (game %s): game %s is in play",
                self.last_game_result,
                self._result_game,
                identity,
            )
            self.last_game_result = None
            self._result_game = None
        ended = self._ended_game
        if ended is not None and not _same_game((ended.get("match_id"), ended.get("game_number")), identity):
            self._ended_game = None

    def _current_result_locked(self) -> str | None:
        """``last_game_result`` when it belongs to the game being tracked, else None."""
        if self.last_game_result and _same_game(self._result_game, (self.match_id, self.game_number)):
            return self.last_game_result
        return None

    def export_checkpoint(self) -> dict[str, Any]:
        """Export mutable game state needed to resume mid-match.

        The checkpoint stores canonical parser state, not just the public
        snapshot, so subsequent GRE diff messages have a coherent base to
        apply against after a restart.
        """
        with self._state_lock:
            return {
                "schema_version": 1,
                "match_id": self.match_id,
                "game_number": self.game_number,
                # The match-room event arrives once per match; a mid-game
                # restart never sees it again (2026-10-06 18:50:40 restart left
                # event_id empty for the rest of the game).
                "event_id": self.event_id,
                "format_name": self.format_name,
                "deck_name": self.deck_name,
                "arena_deck_id": self.arena_deck_id,
                # Named by the same room event (2026-10-19 match 115944ce: the
                # 11:14:23 restart saved its packet with opponent_name None).
                "opponent_name": self.opponent_name,
                "player_names": dict(self.player_names)
                if self._player_names_match_id == self.match_id
                else {},
                "local_seat_id": self.local_seat_id,
                "seat_source": self._seat_source,
                "turn_info": self.turn_info.to_dict(),
                "players": [player.to_dict() for player in self.players.values()],
                "player_counter_annotation_ids": sorted(self._player_counter_annotation_ids),
                "zones": [zone.to_dict() for zone in self.zones.values()],
                "game_objects": [obj.to_dict() for obj in self.game_objects.values()],
                "played_cards": {str(seat_id): list(cards) for seat_id, cards in self.played_cards.items()},
                "seen_instances": sorted(int(instance_id) for instance_id in self._seen_instances),
                "pending_combat_steps": copy.deepcopy(self._pending_combat_steps),
                "last_combat_step_time": float(self._last_combat_step_time or 0.0),
                "last_stack_update_time": float(self._last_stack_update_time or 0.0),
                "untap_prevention": sorted(int(instance_id) for instance_id in self._untap_prevention),
                "attachments": {
                    str(annotation_id): [int(source), int(target)]
                    for annotation_id, (source, target) in self._attachments.items()
                },
                "ability_loss_targets": {str(k): list(v) for k, v in self._ability_loss_targets.items()},
                "masked_hexproof_targets": {
                    str(k): list(v) for k, v in self._masked_hexproof_targets.items()
                },
                "masked_ability_ids": {str(k): list(v) for k, v in self._masked_ability_ids.items()},
                "player_ability_annotations": {
                    str(annotation_id): [list(seats), list(gids)]
                    for annotation_id, (seats, gids) in self._player_ability_annotations.items()
                },
                "player_direct_abilities": {
                    str(seat_id): sorted(int(gid) for gid in gids)
                    for seat_id, gids in self._player_direct_abilities.items()
                    if gids
                },
                "in_untap_step": bool(self._in_untap_step),
                "pending_decision": self.pending_decision,
                "decision_seat_id": self.decision_seat_id,
                "decision_context": copy.deepcopy(self.decision_context),
                "decision_timestamp": float(self.decision_timestamp or 0.0),
                "last_cleared_decision": self.last_cleared_decision,
                "legal_actions": list(self.legal_actions),
                "legal_actions_raw": copy.deepcopy(self.legal_actions_raw),
                "recent_events": copy.deepcopy(self.recent_events),
                "raw_gre_events": copy.deepcopy(self.raw_gre_events),
                "raw_gre_sequence": int(self._raw_gre_sequence),
                "damage_taken": {str(seat_id): int(amount) for seat_id, amount in self.damage_taken.items()},
                "revealed_cards": {
                    str(seat_id): sorted(int(grp_id) for grp_id in grp_ids)
                    for seat_id, grp_ids in self.revealed_cards.items()
                },
                "revealed_instances": {
                    str(instance_id): dict(record) for instance_id, record in self.revealed_instances.items()
                },
                "deck_cards": list(self.deck_cards),
                "designations": {
                    str(seat_id): sorted(str(designation) for designation in desigs)
                    for seat_id, desigs in self.designations.items()
                },
                "dungeon_status": {
                    str(seat_id): copy.deepcopy(status) for seat_id, status in self.dungeon_status.items()
                },
                "timer_state": {
                    str(player_id): copy.deepcopy(timer) for player_id, timer in self.timer_state.items()
                },
                "engine_busy_flags": copy.deepcopy(self.engine_busy_flags),
                "engine_busy_until": float(self.engine_busy_until or 0.0),
                "action_history": copy.deepcopy(self.action_history),
                "sideboard_cards": list(self.sideboard_cards),
                "last_game_result": self.last_game_result,
                "commander_grp_ids": list(self.commander_grp_ids),
                "commander_casts": dict(self.commander_casts),
            }

    def restore_checkpoint(self, checkpoint: dict[str, Any]) -> bool:
        """Restore mutable parser state from a saved checkpoint."""
        if not isinstance(checkpoint, dict):
            return False
        schema_version = int(checkpoint.get("schema_version", 0) or 0)
        if schema_version != 1:
            logger.info("Skipping unsupported checkpoint schema version: %s", schema_version)
            return False

        try:
            with self._state_lock:
                self._apply_field_defaults()
                self.commander_grp_ids = [
                    _coerce_int(gid, 0)
                    for gid in checkpoint.get("commander_grp_ids", [])
                    if _coerce_int(gid, 0)
                ]
                self.commander_casts = {
                    _coerce_int(gid, 0): _coerce_int(casts, 0)
                    for gid, casts in (checkpoint.get("commander_casts") or {}).items()
                    if _coerce_int(gid, 0)
                }
                self.turn_info = TurnInfo()
                self._raw_gre_sequence = 0
                self.last_game_result = checkpoint.get("last_game_result")

                self.match_id = checkpoint.get("match_id")
                self.game_number = _coerce_optional_int(checkpoint.get("game_number"))
                self._result_game = (self.match_id, self.game_number) if self.last_game_result else None
                self.event_id = str(checkpoint.get("event_id") or "")
                self.format_name = str(checkpoint.get("format_name") or "")
                self.deck_name = str(checkpoint.get("deck_name") or "")
                self.arena_deck_id = str(checkpoint.get("arena_deck_id") or "")
                self.opponent_name = str(checkpoint.get("opponent_name") or "")
                self.player_names = clean_names(checkpoint.get("player_names"))
                self._player_names_match_id = self.match_id if self.player_names else None
                self.local_seat_id = _coerce_optional_int(checkpoint.get("local_seat_id"))
                self._seat_source = _coerce_int(checkpoint.get("seat_source", 0), 0)

                turn_info = checkpoint.get("turn_info") or {}
                if isinstance(turn_info, dict):
                    self.turn_info = TurnInfo(
                        turn_number=_coerce_int(turn_info.get("turn_number", 0), 0),
                        active_player=_coerce_int(turn_info.get("active_player", 0), 0),
                        priority_player=_coerce_int(turn_info.get("priority_player", 0), 0),
                        phase=str(turn_info.get("phase", "") or ""),
                        step=str(turn_info.get("step", "") or ""),
                        decision_player=_coerce_int(turn_info.get("decision_player", 0), 0),
                    )

                self._player_counter_annotation_ids = {
                    (int(row[0]), int(row[1]), str(row[2]))
                    for row in checkpoint.get("player_counter_annotation_ids") or []
                    if isinstance(row, (list, tuple)) and len(row) == 3
                }
                self.players = {}
                for player_data in checkpoint.get("players") or []:
                    if not isinstance(player_data, dict):
                        continue
                    seat_id = _coerce_int(player_data.get("seat_id", 0), 0)
                    if not seat_id:
                        continue
                    mana_pool_raw = player_data.get("mana_pool") or {}
                    mana_pool = (
                        {str(color): _coerce_int(count, 0) for color, count in mana_pool_raw.items()}
                        if isinstance(mana_pool_raw, dict)
                        else {}
                    )
                    raw_mull = _coerce_optional_int(player_data.get("mulligan_count"))
                    self.players[seat_id] = Player(
                        seat_id=seat_id,
                        life_total=_coerce_int(player_data.get("life_total", 20), 20),
                        lands_played=_coerce_int(player_data.get("lands_played", 0), 0),
                        mana_pool=mana_pool,
                        has_enduring_story=player_data.get("has_enduring_story"),
                        team_id=_coerce_optional_int(player_data.get("team_id")),
                        status=str(player_data.get("status", "") or ""),
                        controller_seat_id=_coerce_optional_int(player_data.get("controller_seat_id")),
                        life_gained_this_turn=_coerce_int(player_data.get("life_gained_this_turn", 0), 0),
                        life_gained_this_game=_coerce_int(player_data.get("life_gained_this_game", 0), 0),
                        counters={
                            str(k): _coerce_int(v, 0) for k, v in (player_data.get("counters") or {}).items()
                        }
                        if isinstance(player_data.get("counters"), dict)
                        else {},
                        ability_grp_ids=sorted(
                            {
                                _coerce_int(item, 0)
                                for item in player_data.get("ability_grp_ids", [])
                                if _coerce_int(item, 0) > 0
                            }
                        ),
                        mulligan_count=max(0, raw_mull) if raw_mull is not None else None,
                    )

                self.game_objects = {}
                for obj_data in checkpoint.get("game_objects") or []:
                    if not isinstance(obj_data, dict):
                        continue
                    instance_id = _coerce_int(obj_data.get("instance_id", 0), 0)
                    if not instance_id:
                        continue
                    game_object = GameObject(
                        instance_id=instance_id,
                        grp_id=_coerce_int(obj_data.get("grp_id", 0), 0),
                        zone_id=_coerce_int(obj_data.get("zone_id", 0), 0),
                        owner_seat_id=_coerce_int(obj_data.get("owner_seat_id", 0), 0),
                        controller_seat_id=_coerce_optional_int(obj_data.get("controller_seat_id")),
                        visibility=(
                            None
                            if obj_data.get("visibility") in (None, "")
                            else str(obj_data.get("visibility"))
                        ),
                        viewers=[v for v in _ensure_int_list(obj_data.get("viewers", [])) if v > 0],
                        card_types=[str(item) for item in obj_data.get("card_types", []) if item is not None],
                        super_types=_coerce_str_list(obj_data["super_types"])
                        if "super_types" in obj_data
                        else None,
                        subtypes=[str(item) for item in obj_data.get("subtypes", []) if item is not None],
                        power=_coerce_optional_int(obj_data.get("power")),
                        toughness=_coerce_optional_int(obj_data.get("toughness")),
                        is_tapped=bool(obj_data.get("is_tapped", False)),
                        parent_instance_id=_coerce_optional_int(obj_data.get("parent_instance_id")),
                        turn_entered_battlefield=_coerce_int(
                            obj_data.get("turn_entered_battlefield", -1), -1
                        ),
                        entered_via_play_land=bool(obj_data.get("entered_via_play_land", False)),
                        entered_from_cast=(
                            bool(obj_data["entered_from_cast"])
                            if obj_data.get("entered_from_cast") is not None
                            else None
                        ),
                        is_attacking=bool(obj_data.get("is_attacking", False)),
                        is_blocking=bool(obj_data.get("is_blocking", False)),
                        attack_target_id=_coerce_optional_int(obj_data.get("attack_target_id")),
                        summoning_sickness=bool(obj_data.get("summoning_sickness", False)),
                        object_kind=_parse_object_kind(obj_data.get("object_kind")),
                        counters=(
                            {
                                str(counter_type): _coerce_int(count, 0)
                                for counter_type, count in (obj_data.get("counters") or {}).items()
                            }
                            if isinstance(obj_data.get("counters"), dict)
                            else {}
                        ),
                        modified_power=_coerce_optional_int(obj_data.get("modified_power")),
                        modified_toughness=_coerce_optional_int(obj_data.get("modified_toughness")),
                        modified_cost=(
                            None
                            if obj_data.get("modified_cost") in (None, "")
                            else str(obj_data.get("modified_cost"))
                        ),
                        modified_colors=[
                            str(item) for item in obj_data.get("modified_colors", []) if item is not None
                        ]
                        or None,
                        modified_types=[
                            str(item) for item in obj_data.get("modified_types", []) if item is not None
                        ]
                        or None,
                        modified_name=(
                            None
                            if obj_data.get("modified_name") in (None, "")
                            else str(obj_data.get("modified_name"))
                        ),
                        granted_abilities=[
                            str(item) for item in obj_data.get("granted_abilities", []) if item is not None
                        ],
                        removed_abilities=[
                            str(item) for item in obj_data.get("removed_abilities", []) if item is not None
                        ],
                        damaged_this_turn=bool(obj_data.get("damaged_this_turn", False))
                        or (_coerce_int(obj_data.get("damage", 0), 0) > 0),
                        damage=_coerce_int(obj_data.get("damage", 0), 0),
                        crewed_this_turn=bool(obj_data.get("crewed_this_turn", False)),
                        saddled_this_turn=bool(obj_data.get("saddled_this_turn", False)),
                        is_phased_out=bool(obj_data.get("is_phased_out", False)),
                        class_level=_coerce_optional_int(obj_data.get("class_level")),
                        copied_from_grp_id=_coerce_optional_int(obj_data.get("copied_from_grp_id")),
                        targeting=[
                            _coerce_int(item, 0)
                            for item in obj_data.get("targeting", [])
                            if _coerce_int(item, 0)
                        ],
                        color_production=[
                            str(item) for item in obj_data.get("color_production", []) if item is not None
                        ],
                        keywords=[str(item) for item in obj_data.get("keywords", []) if item],
                        native_abilities_incomplete=bool(obj_data.get("native_abilities_incomplete")),
                        ability_grp_ids=[
                            _coerce_int(item, 0)
                            for item in obj_data.get("ability_grp_ids", [])
                            if _coerce_int(item, 0)
                        ],
                        chosen_player_links={
                            _coerce_int(ability, 0): _coerce_int(player, 0)
                            for ability, player in (obj_data.get("chosen_player_links") or {}).items()
                            if _coerce_int(ability, 0) and _coerce_int(player, 0) > 0
                        },
                        face_down=bool(obj_data.get("face_down", False)),
                        face_down_reason=_coerce_optional_int(obj_data.get("face_down_reason")),
                        token_source_grp_id=_coerce_optional_int(obj_data.get("token_source_grp_id")),
                        token_creator_ability_grp_id=_coerce_optional_int(
                            obj_data.get("token_creator_ability_grp_id")
                        ),
                        token_creator_id=_coerce_optional_int(obj_data.get("token_creator_id")),
                    )
                    self.game_objects[instance_id] = game_object

                self.zones = {}
                for zone_data in checkpoint.get("zones") or []:
                    if not isinstance(zone_data, dict):
                        continue
                    zone_id = _coerce_int(zone_data.get("zone_id", 0), 0)
                    if not zone_id:
                        continue
                    self.zones[zone_id] = Zone(
                        zone_id=zone_id,
                        zone_type=_parse_zone_type(zone_data.get("zone_type")),
                        owner_seat_id=_coerce_optional_int(zone_data.get("owner_seat_id")),
                        object_instance_ids=[
                            _coerce_int(item, 0)
                            for item in zone_data.get("object_instance_ids", [])
                            if _coerce_int(item, 0)
                        ],
                        object_ids_known=bool(
                            zone_data.get("object_ids_known", bool(zone_data.get("object_instance_ids")))
                        ),
                    )

                played_cards = checkpoint.get("played_cards") or {}
                if isinstance(played_cards, dict):
                    self.played_cards = {
                        _coerce_int(seat_id, 0): [
                            _coerce_int(card, 0) for card in cards if _coerce_int(card, 0)
                        ]
                        for seat_id, cards in played_cards.items()
                        if _coerce_int(seat_id, 0)
                    }

                self._seen_instances = {
                    _coerce_int(instance_id, 0)
                    for instance_id in checkpoint.get("seen_instances", [])
                    if _coerce_int(instance_id, 0)
                }
                self._pending_combat_steps = copy.deepcopy(checkpoint.get("pending_combat_steps") or [])
                self._last_combat_step_time = float(checkpoint.get("last_combat_step_time", 0.0) or 0.0)
                self._last_stack_update_time = float(checkpoint.get("last_stack_update_time", 0.0) or 0.0)
                self._untap_prevention = {
                    _coerce_int(instance_id, 0)
                    for instance_id in checkpoint.get("untap_prevention", [])
                    if _coerce_int(instance_id, 0)
                }
                self._attachments = {}
                attachments = checkpoint.get("attachments") or {}
                if isinstance(attachments, dict):
                    for annotation_id, pair in attachments.items():
                        if isinstance(pair, (list, tuple)) and len(pair) == 2:
                            source, target = _coerce_int(pair[0], 0), _coerce_int(pair[1], 0)
                            if _coerce_int(annotation_id, 0) and source and target:
                                self._attachments[_coerce_int(annotation_id, 0)] = (source, target)
                for key in ("ability_loss_targets", "masked_ability_ids", "masked_hexproof_targets"):
                    saved = checkpoint.get(key)
                    values = {}
                    if isinstance(saved, dict):
                        for identity, ids in saved.items():
                            if (number := _coerce_int(identity, 0)) > 0:
                                values[number] = [i for i in _ensure_int_list(ids) if i > 0]
                    setattr(self, "_" + key, values)
                self._player_ability_annotations = {}
                player_ability_annotations = checkpoint.get("player_ability_annotations") or {}
                if isinstance(player_ability_annotations, dict):
                    for annotation_id, entry in player_ability_annotations.items():
                        aid = _coerce_int(annotation_id, 0)
                        if aid > 0 and isinstance(entry, (list, tuple)) and len(entry) == 2:
                            seats = sorted({s for s in _ensure_int_list(entry[0]) if s > 0})
                            gids = sorted({g for g in _ensure_int_list(entry[1]) if g > 0})
                            if seats and gids:
                                self._player_ability_annotations[aid] = (seats, gids)
                self._player_direct_abilities = {}
                player_direct = checkpoint.get("player_direct_abilities") or {}
                if isinstance(player_direct, dict):
                    for seat_key, gids in player_direct.items():
                        seat_id = _coerce_int(seat_key, 0)
                        parsed_gids = {g for g in _ensure_int_list(gids) if g > 0}
                        if seat_id > 0 and parsed_gids:
                            self._player_direct_abilities[seat_id] = parsed_gids
                self._in_untap_step = bool(checkpoint.get("in_untap_step", False))

                self.pending_decision = checkpoint.get("pending_decision")
                self.decision_seat_id = _coerce_optional_int(checkpoint.get("decision_seat_id"))
                self.decision_context = copy.deepcopy(checkpoint.get("decision_context"))
                self.decision_timestamp = float(checkpoint.get("decision_timestamp", 0.0) or 0.0)
                self.last_cleared_decision = checkpoint.get("last_cleared_decision")
                self.legal_actions = [
                    str(item) for item in checkpoint.get("legal_actions", []) if item is not None
                ]
                self.legal_actions_raw = copy.deepcopy(checkpoint.get("legal_actions_raw") or [])
                self.recent_events = copy.deepcopy(checkpoint.get("recent_events") or [])
                self.raw_gre_events = copy.deepcopy(checkpoint.get("raw_gre_events") or [])
                self._raw_gre_sequence = _coerce_int(
                    checkpoint.get("raw_gre_sequence", len(self.raw_gre_events)),
                    len(self.raw_gre_events),
                )

                damage_taken = checkpoint.get("damage_taken") or {}
                if isinstance(damage_taken, dict):
                    self.damage_taken = {
                        _coerce_int(seat_id, 0): _coerce_int(amount, 0)
                        for seat_id, amount in damage_taken.items()
                        if _coerce_int(seat_id, 0)
                    }

                revealed_cards = checkpoint.get("revealed_cards") or {}
                if isinstance(revealed_cards, dict):
                    self.revealed_cards = {
                        _coerce_int(seat_id, 0): {
                            _coerce_int(grp_id, 0) for grp_id in grp_ids if _coerce_int(grp_id, 0)
                        }
                        for seat_id, grp_ids in revealed_cards.items()
                        if _coerce_int(seat_id, 0)
                    }

                revealed_instances = checkpoint.get("revealed_instances") or {}
                if isinstance(revealed_instances, dict):
                    for instance_key, record in revealed_instances.items():
                        instance_id = _coerce_int(instance_key, 0)
                        if not instance_id or not isinstance(record, dict):
                            continue
                        self.revealed_instances[instance_id] = {
                            "instance_id": instance_id,
                            "grp_id": _coerce_int(record.get("grp_id", 0), 0),
                            "name": str(record.get("name") or ""),
                            "owner_seat_id": _coerce_optional_int(record.get("owner_seat_id")),
                            "zone_id": _coerce_optional_int(record.get("zone_id")),
                            "zone_type": str(record.get("zone_type") or ""),
                            "retired": bool(record.get("retired", False)),
                        }

                self.deck_cards = [
                    _coerce_int(card, 0) for card in checkpoint.get("deck_cards", []) if _coerce_int(card, 0)
                ]

                designations = checkpoint.get("designations") or {}
                if isinstance(designations, dict):
                    self.designations = {
                        _coerce_int(seat_id, 0): {
                            str(designation) for designation in desigs if designation not in (None, "")
                        }
                        for seat_id, desigs in designations.items()
                        if _coerce_int(seat_id, 0)
                    }

                dungeon_status = checkpoint.get("dungeon_status") or {}
                if isinstance(dungeon_status, dict):
                    self.dungeon_status = {
                        _coerce_int(seat_id, 0): copy.deepcopy(status)
                        for seat_id, status in dungeon_status.items()
                        if _coerce_int(seat_id, 0) and isinstance(status, dict)
                    }

                timer_state = checkpoint.get("timer_state") or {}
                if isinstance(timer_state, dict):
                    self.timer_state = {
                        _coerce_int(player_id, 0): copy.deepcopy(timer)
                        for player_id, timer in timer_state.items()
                        if _coerce_int(player_id, 0) and isinstance(timer, dict)
                    }

                self.engine_busy_flags = copy.deepcopy(checkpoint.get("engine_busy_flags") or {})
                self.engine_busy_until = float(checkpoint.get("engine_busy_until", 0.0) or 0.0)
                self.action_history = copy.deepcopy(checkpoint.get("action_history") or [])
                self.sideboard_cards = [
                    _coerce_int(card, 0)
                    for card in checkpoint.get("sideboard_cards", [])
                    if _coerce_int(card, 0)
                ]
                now_mono = time.monotonic()
                self._last_state_source = "checkpoint_restored"
                self._last_state_observed_mono = now_mono
                raw_gsid = getattr(self, "log_game_state_id", 0)
                restored_gsid = raw_gsid if isinstance(raw_gsid, int) and raw_gsid > 0 else None
                self._zone_provenance_meta = {
                    z.zone_id: {
                        "source": "checkpoint_restored",
                        "observed_state_id": restored_gsid,
                        "observed_mono": now_mono,
                        "inferred": not bool(z.object_ids_known),
                    }
                    for z in self.zones.values()
                }

                self.publish_snapshot()
            logger.info(
                "Restored GameState checkpoint: match=%s turn=%s objects=%s zones=%s players=%s",
                self.match_id,
                self.turn_info.turn_number,
                len(self.game_objects),
                len(self.zones),
                len(self.players),
            )
            return True
        except Exception as e:
            logger.warning(f"Failed to restore game-state checkpoint: {e}")
            self.reset()
            return False

    # Backward compatibility for _seat_manually_set
    @property
    def _seat_manually_set(self) -> bool:
        return self._seat_source == 3

    @property
    def opponent_seat_id(self) -> int | None:
        """Get the opponent's seat ID (the seat that isn't local player)."""
        if self.local_seat_id is None:
            return None
        # In 2-player games, opponent is the other seat
        for seat_id in self.players:
            if seat_id != self.local_seat_id:
                return seat_id
        return None

    def _get_local_team_id_locked(self) -> int | None:
        """Return the local player's team ID, if known."""
        if self.local_seat_id is None:
            return None
        player = self.players.get(self.local_seat_id)
        if player is None:
            return None
        return player.team_id

    def get_local_team_id(self) -> int | None:
        """Thread-safe accessor for the local player's team ID."""
        with self._state_lock:
            return self._get_local_team_id_locked()

    def _record_match_result_locked(self, result: str | None, source: str) -> str | None:
        """Persist a concrete game result for the current game under the state lock."""
        if not result:
            return None
        current = self._current_result_locked()
        if result != current:
            if current is None:
                logger.info("Detected game result: %s (%s)", result, source)
            else:
                logger.info(
                    "Updated game result: %s -> %s (%s)",
                    current,
                    result,
                    source,
                )
        self.last_game_result = result
        self._result_game = (self.match_id, self.game_number)
        return result

    def _infer_result_from_life_totals_locked(self) -> str | None:
        """Infer win/loss from lethal life totals when seat identities are known."""
        if self.local_seat_id is None:
            return None
        for seat_id, player in self.players.items():
            if player.life_total <= 0:
                if seat_id == self.local_seat_id:
                    logger.info(
                        "Inferred game result from life totals: loss (seat %s life=%s)",
                        seat_id,
                        player.life_total,
                    )
                    return "loss"
                logger.info(
                    "Inferred game result from life totals: win (opponent seat %s life=%s)",
                    seat_id,
                    player.life_total,
                )
                return "win"
        return None

    def _infer_result_from_player_status_locked(self) -> str | None:
        """Infer win/loss from terminal player statuses."""
        if self.local_seat_id is None:
            return None

        local_player = self.players.get(self.local_seat_id)
        if local_player and ("Loss" in local_player.status or "Defeat" in local_player.status):
            logger.info(
                "Inferred game result from player status: loss (seat %s status=%s)",
                self.local_seat_id,
                local_player.status,
            )
            return "loss"

        for seat_id, player in self.players.items():
            if seat_id == self.local_seat_id:
                continue
            if "Loss" in player.status or "Defeat" in player.status:
                logger.info(
                    "Inferred game result from player status: win (seat %s status=%s)",
                    seat_id,
                    player.status,
                )
                return "win"
        return None

    def _resolve_scope_result_locked(self, result_data: dict) -> str | None:
        """Resolve MTGA result payloads into win/loss/draw for the local player."""
        result_str = str(result_data.get("result", "") or "")
        winning_team_id = result_data.get("winningTeamId")
        seat_id = result_data.get("seatId")

        if "Draw" in result_str:
            return "draw"

        if winning_team_id is not None:
            local_team_id = self._get_local_team_id_locked()
            if local_team_id is not None:
                return "win" if winning_team_id == local_team_id else "loss"

        if seat_id is not None and self.local_seat_id is not None:
            if "Loss" in result_str:
                return "loss" if seat_id == self.local_seat_id else "win"
            if "Win" in result_str:
                return "win" if seat_id == self.local_seat_id else "loss"

        if "Loss" in result_str and seat_id is None and winning_team_id is None:
            return "loss"
        if "Win" in result_str and seat_id is None and winning_team_id is None:
            return "win"
        return None

    def set_result_from_payload(self, result_data: dict | None, source: str) -> str | None:
        """Resolve and persist an MTGA result payload."""
        if not result_data:
            return None
        with self._state_lock:
            result = self._resolve_scope_result_locked(result_data)
            return self._record_match_result_locked(result, source)

    def _resolve_end_annotation_locked(
        self,
        ann_type: str,
        affected_ids: list[int],
    ) -> str | None:
        """Resolve win/loss annotations relative to the local seat/team."""
        local_seat_id = self.local_seat_id
        local_team_id = self._get_local_team_id_locked()
        other_team_ids = {
            player.team_id
            for player in self.players.values()
            if player.team_id is not None and player.team_id != local_team_id
        }

        if ann_type == "AnnotationType_LossOfGame":
            if local_seat_id is not None and local_seat_id in affected_ids:
                return "loss"
            if local_team_id is not None and local_team_id in affected_ids:
                return "loss"
            if self.opponent_seat_id is not None and self.opponent_seat_id in affected_ids:
                return "win"
            if other_team_ids.intersection(affected_ids):
                return "win"
        elif ann_type == "AnnotationType_WinTheGame":
            if local_seat_id is not None and local_seat_id in affected_ids:
                return "win"
            if local_team_id is not None and local_team_id in affected_ids:
                return "win"
            if self.opponent_seat_id is not None and self.opponent_seat_id in affected_ids:
                return "loss"
            if other_team_ids.intersection(affected_ids):
                return "loss"

        if not affected_ids:
            return "loss" if "Loss" in ann_type else "win"
        return None

    def _process_game_info(self, game_info: dict) -> None:
        """Consume gameInfo metadata that can signal terminal state."""
        match_id = game_info.get("matchID") or game_info.get("matchId")
        if match_id and self.match_id is None:
            self.match_id = match_id
        game_number = _coerce_optional_int(game_info.get("gameNumber"))
        if game_number:
            self.game_number = game_number
        # A new game's first gameInfo retires the previous game's result and end.
        self._note_game_identity_locked(match_id or self.match_id, self.game_number)

        results = game_info.get("results", [])
        if results:
            # Only this game's row: game 2 of a Bo3 starts with game 1's
            # (2026-10-06 13:53:35 "Detected game result: loss" at game 2's start).
            for row in result_rows_for_game(results, self.game_number):
                scope = row.get("scope", "")
                result = self._resolve_scope_result_locked(row)
                if self._record_match_result_locked(result, f"gameInfo.{scope or 'unknown'}"):
                    break

        if not self._current_result_locked():
            inferred = self._infer_result_from_player_status_locked()
            self._record_match_result_locked(inferred, "gameInfo.player_status")

    def get_objects_in_zone(self, zone_type: ZoneType, owner: int | None = None) -> list[GameObject]:
        """Get all game objects in zones of a specific type.

        Args:
            zone_type: The type of zone to query.
            owner: Optional seat ID to filter by owner.

        Returns:
            List of GameObjects in matching zones.
        """
        result = []
        for zone in self.zones.values():
            if zone.zone_type != zone_type:
                continue
            if owner is not None and zone.owner_seat_id != owner:
                continue
            for instance_id in zone.object_instance_ids:
                if instance_id in self.game_objects:
                    obj = self.game_objects[instance_id]
                    # Cross-check: object's zone_id must match this zone.
                    # Arena diff updates may update the object's zone_id before
                    # the zone's member list, causing stale entries (e.g. resolved
                    # spells appearing on both stack and battlefield).
                    if obj.zone_id == zone.zone_id:
                        result.append(obj)
        return result

    def get_zone_card_count(self, zone_type: ZoneType, owner: int) -> int | None:
        """Count complete GRE zone membership, including hidden card IDs.

        Hidden library cards need not have materialized GameObjects. An absent
        zone or an unobserved member list provides no evidence of an empty deck.
        """
        zones = [
            zone
            for zone in self.zones.values()
            if zone.zone_type == zone_type and zone.owner_seat_id == owner
        ]
        if not zones or any(not z.object_ids_known for z in zones):
            return None
        return len({instance_id for zone in zones for instance_id in zone.object_instance_ids})

    def get_player_objects(self, seat_id: int) -> list[GameObject]:
        """Get all game objects owned by a specific player.

        Args:
            seat_id: The player's seat ID.

        Returns:
            List of GameObjects owned by the player.
        """
        return [obj for obj in self.game_objects.values() if obj.owner_seat_id == seat_id]

    # Grace period (seconds) before clearing the stack on phase transitions.
    # If the stack was modified very recently, the entries might be real
    # (delayed log flush), not stale ghosts.
    _STACK_CLEAR_GRACE_S = 2.0

    def _clear_stale_stack(self, force: bool = False) -> None:
        """Clear the stack zone on turn/phase boundaries.

        In Magic, the stack is always empty when a new turn begins.
        MTGA often doesn't send zone updates for resolved triggered/activated
        abilities, leaving ghost entries that cause the formatter to show
        Legal: NONE (can't cast at sorcery speed with non-empty stack).

        Args:
            force: If True, clear immediately (turn boundaries). If False,
                   respect grace period for recently-updated stacks (phase transitions).
        """
        for zone in self.zones.values():
            if zone.zone_type == ZoneType.STACK and zone.object_instance_ids:
                # On phase transitions (not turn boundaries), defer clearing
                # if the stack was just updated — likely real, not stale.
                if not force and self._last_stack_update_time:
                    age = time.time() - self._last_stack_update_time
                    if age < self._STACK_CLEAR_GRACE_S:
                        logger.debug(
                            f"Deferring stack clear — last update {age:.1f}s ago "
                            f"(grace={self._STACK_CLEAR_GRACE_S}s)"
                        )
                        return

                count = len(zone.object_instance_ids)
                zone.object_instance_ids = []
                logger.info(
                    f"Cleared {count} stale stack entries ({'forced' if force else 'phase transition'})"
                )

    def _cleanup_stale_objects(self) -> None:
        """Remove game objects that are no longer in any zone.

        This prevents memory accumulation during long games where many
        tokens are created and destroyed.
        """
        # Collect all instance IDs currently in zones
        live_ids: set[int] = set()
        for zone in self.zones.values():
            live_ids.update(zone.object_instance_ids)

        # Find and remove stale objects
        stale_ids = [oid for oid in self.game_objects if oid not in live_ids]
        for oid in stale_ids:
            del self.game_objects[oid]

        if stale_ids:
            logger.debug(f"Cleaned up {len(stale_ids)} stale game objects")

    @property
    def battlefield(self) -> list[GameObject]:
        """Get all objects on the battlefield."""
        return self.get_objects_in_zone(ZoneType.BATTLEFIELD)

    @property
    def hand(self) -> list[GameObject]:
        """Get objects in all hands (filtered by local player if set)."""
        if self.local_seat_id is not None:
            # First try zone-based filter
            result = self.get_objects_in_zone(ZoneType.HAND, self.local_seat_id)
            if result:
                return result
            # Fallback: get all hand cards where the card's owner matches local player
            # (handles case where zone.owner_seat_id is None but card has owner set)
            all_hand = self.get_objects_in_zone(ZoneType.HAND)
            return [obj for obj in all_hand if obj.owner_seat_id == self.local_seat_id]
        return self.get_objects_in_zone(ZoneType.HAND)

    @property
    def graveyard(self) -> list[GameObject]:
        """Get all objects in graveyards."""
        return self.get_objects_in_zone(ZoneType.GRAVEYARD)

    @property
    def stack(self) -> list[GameObject]:
        """Get all objects on the stack."""
        return self.get_objects_in_zone(ZoneType.STACK)

    @property
    def command(self) -> list[GameObject]:
        """Get all objects in the command zone."""
        return self.get_objects_in_zone(ZoneType.COMMAND)

    def get_opponent_played_cards(self) -> list[int]:
        """Get list of grp_ids of cards opponent has revealed.

        Returns:
            List of grp_ids (arena card IDs) that opponent has played.
        """
        if self.opponent_seat_id is None:
            return []
        return self.played_cards.get(self.opponent_seat_id, [])

    def get_last_game_opponent_played_cards(self) -> list[int]:
        """Get the opponent's revealed cards from the last completed game.

        Captured by ``prepare_for_game_end()`` right before the
        IntermissionReq reset() wipes ``played_cards``, so Bo3 sideboarding
        (which happens after that reset) can still see what the opponent
        played. Bounded to the last game only -- each game end overwrites
        the stash.

        Returns:
            List of grp_ids the opponent revealed last game, or [] if no
            game has ended yet.
        """
        with self._state_lock:
            seat_id = self._last_game_opponent_seat
            if seat_id is None:
                return []
            return list(self._last_game_played_cards.get(seat_id, []))

    def get_pending_combat_steps(self) -> list[dict]:
        """Get combat steps that occurred since last check.

        Returns list of dicts with 'step', 'active_player', 'turn' keys.
        This allows catching fast combat phases that happen between polls.
        """
        snap = self.get_published_snapshot(deep_copy=False)
        return list(snap.get("pending_combat_steps", []))

    def _prune_engine_busy_locked(self) -> None:
        """Drop expired engine-busy markers.

        Must be called with ``self._state_lock`` held.
        """
        if not self.engine_busy_flags:
            self.engine_busy_until = 0.0
            return

        now = time.time()
        remaining: dict[str, dict[str, Any]] = {}
        next_expiry = 0.0
        for key, payload in self.engine_busy_flags.items():
            if not isinstance(payload, dict):
                continue
            expires_at = float(payload.get("expires_at", 0.0) or 0.0)
            if expires_at > now:
                remaining[key] = payload
                if expires_at > next_expiry:
                    next_expiry = expires_at

        self.engine_busy_flags = remaining
        self.engine_busy_until = next_expiry

    def _mark_engine_busy(
        self,
        busy_type: str,
        detail_map: dict[str, Any],
        affected_ids: list[int],
        *,
        duration: float,
    ) -> None:
        """Mark the game engine as briefly busy resolving internal work."""
        now = time.time()
        expires_at = now + max(duration, 0.1)
        self.engine_busy_flags[busy_type] = {
            "details": copy.deepcopy(detail_map),
            "affected_ids": list(affected_ids),
            "seen_at": now,
            "expires_at": expires_at,
        }
        self.engine_busy_until = max(self.engine_busy_until, expires_at)
        self._add_event(
            {
                "type": "engine_busy",
                "busy_type": busy_type,
                "affected_ids": affected_ids,
                "details": detail_map,
            }
        )

    def _opponent_hand_count_locked(self, opponent_seat: int | None) -> int:
        """Opponent hand size from GRE zone membership (hidden ids included)."""
        if not opponent_seat:
            return 0
        counted = self.get_zone_card_count(ZoneType.HAND, opponent_seat)
        if counted is not None:
            return counted
        # Opponent private hand cards never arrive as GameObjects, so falling
        # back to get_objects_in_zone() alone reports 0 whenever membership was
        # marked unconfirmed (e.g. after a summarized mass-bounce or draw-7).
        # Preserve the last-known zone membership count until a fresh zone diff
        # arrives, bounded below by any materialized hand objects.
        hand_zones = [
            zone
            for zone in self.zones.values()
            if zone.zone_type == ZoneType.HAND and zone.owner_seat_id == opponent_seat
        ]
        last_known = len({iid for zone in hand_zones for iid in zone.object_instance_ids})
        materialized = len(self.get_objects_in_zone(ZoneType.HAND, opponent_seat))
        return max(last_known, materialized)

    def _revealed_in_opponent_hand_locked(self, opponent_seat: int | None) -> list[dict]:
        """Opponent hand cards whose identity the log has revealed to us.

        Their hand cards never arrive as GameObjects. A card revealed into that
        hand (bounced from the battlefield, fetched with "reveal it") gets a
        GameObjectType_RevealedCard stand-in whose zoneId is the hand; the GRE
        retires it with AnnotationType_RevealedCardDeleted once the real card
        leaves (Player.log 2026-10-06). A real card revealed in place counts
        while its instance id is still listed in the hand.
        """
        if not opponent_seat:
            return []
        revealed: list[dict] = []
        for instance_id, record in self.revealed_instances.items():
            if record.get("retired") or not record.get("grp_id"):
                continue
            zone = self.zones.get(record.get("zone_id"))
            if zone is None or zone.zone_type != ZoneType.HAND or zone.owner_seat_id != opponent_seat:
                continue
            obj = self.game_objects.get(instance_id)
            standing_proxy = (
                obj is not None
                and obj.object_kind == GameObjectKind.REVEALED_CARD
                and obj.zone_id == zone.zone_id
            )
            if instance_id not in zone.object_instance_ids and not standing_proxy:
                continue
            revealed.append(
                {
                    "instance_id": instance_id,
                    "grp_id": record["grp_id"],
                    "name": record.get("name") or "",
                    "zone": "hand",
                }
            )
        # A missed retirement must never claim more cards than the hand holds;
        # keep the most recent reveals.
        hand_count = self.get_zone_card_count(ZoneType.HAND, opponent_seat)
        if hand_count is not None and len(revealed) > hand_count:
            revealed = revealed[len(revealed) - hand_count :]
        return revealed

    def _hand_coverage_locked(self) -> dict:
        count = self.get_zone_card_count(ZoneType.HAND, self.local_seat_id) if self.local_seat_id else None
        known = [obj for obj in self.hand if obj.grp_id and obj.instance_id]
        complete = count is not None and len(known) == count
        return {"complete": complete, "known_count": len(known), "total_count": count}

    def _summarize_zone_group_meta_locked(
        self,
        zones: list[Zone],
        *,
        now_mono: float,
        invalidated_by_summary: bool = False,
    ) -> tuple[str, int | None, int, bool]:
        """Aggregate source, observed_state_id, freshness_ms, and inferred flag across matching zones."""
        meta_map = getattr(self, "_zone_provenance_meta", {}) or {}
        best_meta: dict[str, Any] | None = None
        any_inferred = False
        any_summarized = False
        for z in zones:
            zmeta = meta_map.get(z.zone_id)
            if not isinstance(zmeta, dict):
                continue
            if zmeta.get("inferred"):
                any_inferred = True
            if zmeta.get("source") == "gre_summarized":
                any_summarized = True
            if best_meta is None:
                best_meta = zmeta
            else:
                prev_mono = best_meta.get("observed_mono")
                cur_mono = zmeta.get("observed_mono")
                if isinstance(cur_mono, (int, float)) and (
                    not isinstance(prev_mono, (int, float)) or cur_mono >= prev_mono
                ):
                    best_meta = zmeta

        eff_summarized = bool(invalidated_by_summary or any_summarized)
        if best_meta is None:
            source = "gre_summarized" if eff_summarized else "unobserved"
            obs_gsid = (
                self.log_game_state_id
                if eff_summarized and getattr(self, "log_game_state_id", 0) > 0
                else None
            )
            obs_mono = getattr(self, "_last_state_observed_mono", None) if eff_summarized else None
        else:
            source = "gre_summarized" if eff_summarized else str(best_meta.get("source") or "unobserved")
            raw_gsid = best_meta.get("observed_state_id")
            obs_gsid = raw_gsid if isinstance(raw_gsid, int) and raw_gsid > 0 else None
            obs_mono = best_meta.get("observed_mono")

        freshness_ms = (
            max(0, int((now_mono - float(obs_mono)) * 1000)) if isinstance(obs_mono, (int, float)) else -1
        )
        return source, obs_gsid, freshness_ms, any_inferred

    def _build_zone_evidence_locked(self, now_mono: float | None = None) -> dict[str, ZoneEvidence]:
        """Compute per-zone source and completeness evidence under ``self._state_lock``."""
        now = time.monotonic() if now_mono is None else float(now_mono)
        local_seat = self.local_seat_id
        opponent_seat = self.opponent_seat_id

        hand_zones = [
            z
            for z in self.zones.values()
            if z.zone_type == ZoneType.HAND and local_seat is not None and z.owner_seat_id == local_seat
        ]
        opp_hand_zones = [
            z
            for z in self.zones.values()
            if z.zone_type == ZoneType.HAND and opponent_seat is not None and z.owner_seat_id == opponent_seat
        ]
        bf_zones = [z for z in self.zones.values() if z.zone_type == ZoneType.BATTLEFIELD]
        stack_zones = [z for z in self.zones.values() if z.zone_type == ZoneType.STACK]
        gy_zones = [z for z in self.zones.values() if z.zone_type == ZoneType.GRAVEYARD]
        exile_zones = [z for z in self.zones.values() if z.zone_type == ZoneType.EXILE]
        cmd_zones = [z for z in self.zones.values() if z.zone_type == ZoneType.COMMAND]
        lib_zones = [
            z
            for z in self.zones.values()
            if z.zone_type == ZoneType.LIBRARY and local_seat is not None and z.owner_seat_id == local_seat
        ]
        opp_lib_zones = [
            z
            for z in self.zones.values()
            if z.zone_type == ZoneType.LIBRARY
            and opponent_seat is not None
            and z.owner_seat_id == opponent_seat
        ]

        hand_cov = self._hand_coverage_locked()
        hand_inv = bool(getattr(self, "_hand_invalidated_by_summary", False))
        bf_inv = bool(getattr(self, "_battlefield_invalidated_by_summary", False))
        stack_inv = bool(getattr(self, "_stack_invalidated_by_summary", False))
        gy_inv = bool(getattr(self, "_graveyard_invalidated_by_summary", False))
        exile_inv = bool(getattr(self, "_exile_invalidated_by_summary", False))
        lib_inv = bool(getattr(self, "_library_invalidated_by_summary", False))

        # Local hand
        h_src, h_gsid, h_fresh, h_meta_inf = self._summarize_zone_group_meta_locked(
            hand_zones, now_mono=now, invalidated_by_summary=hand_inv
        )
        h_complete = bool(hand_cov.get("complete")) and not hand_inv and h_src != "gre_summarized"
        h_inferred = (not h_complete) and (int(hand_cov.get("known_count") or 0) > 0 or h_meta_inf)

        def _public_zone_evidence(
            zones: list[Zone],
            objects_present: int,
            *,
            invalidated: bool,
        ) -> ZoneEvidence:
            src, gsid, fresh, meta_inf = self._summarize_zone_group_meta_locked(
                zones, now_mono=now, invalidated_by_summary=invalidated
            )
            ids_known = bool(zones) and all(z.object_ids_known for z in zones)
            # get_objects_in_zone omits moved objects. An incomplete public
            # list must not certify the next visible item as the stack top.
            missing_objs = objects_present != sum(len(z.object_instance_ids) for z in zones)
            zone_summarized = invalidated or src == "gre_summarized"
            complete = ids_known and not missing_objs and not zone_summarized
            inferred = (not ids_known and objects_present > 0) or missing_objs or (not complete and meta_inf)
            return ZoneEvidence(
                source=src,
                observed_state_id=gsid,
                complete=complete,
                freshness_ms=fresh,
                inferred=inferred,
            )

        bf_ev = _public_zone_evidence(bf_zones, len(self.battlefield), invalidated=bf_inv)
        stack_ev = _public_zone_evidence(stack_zones, len(self.stack), invalidated=stack_inv)
        gy_ev = _public_zone_evidence(gy_zones, len(self.graveyard), invalidated=gy_inv)
        exile_ev = _public_zone_evidence(
            exile_zones, len(self.get_objects_in_zone(ZoneType.EXILE)), invalidated=exile_inv
        )
        cmd_ev = _public_zone_evidence(cmd_zones, len(self.command), invalidated=False)

        # Local library (card identities hidden unless empty or all revealed)
        l_src, l_gsid, l_fresh, _l_meta_inf = self._summarize_zone_group_meta_locked(
            lib_zones, now_mono=now, invalidated_by_summary=lib_inv
        )
        lib_count = self.get_zone_card_count(ZoneType.LIBRARY, local_seat) if local_seat else None
        lib_visible = len(self.get_objects_in_zone(ZoneType.LIBRARY, local_seat)) if local_seat else 0
        lib_complete = (
            lib_count is not None
            and not lib_inv
            and l_src != "gre_summarized"
            and (lib_count == 0 or lib_visible >= lib_count)
        )

        # Opponent hand (hidden unless empty or all cards revealed)
        oh_src, oh_gsid, oh_fresh, _oh_meta_inf = self._summarize_zone_group_meta_locked(
            opp_hand_zones, now_mono=now, invalidated_by_summary=False
        )
        opp_hand_count = self._opponent_hand_count_locked(opponent_seat)
        opp_revealed = len(self._revealed_in_opponent_hand_locked(opponent_seat))
        opp_hand_complete = (
            opp_hand_count is not None
            and oh_src != "gre_summarized"
            and (opp_hand_count == 0 or opp_revealed >= opp_hand_count)
        )

        # Opponent library
        ol_src, ol_gsid, ol_fresh, _ol_meta_inf = self._summarize_zone_group_meta_locked(
            opp_lib_zones, now_mono=now, invalidated_by_summary=lib_inv
        )
        opp_lib_count = self.get_zone_card_count(ZoneType.LIBRARY, opponent_seat) if opponent_seat else None
        opp_lib_complete = opp_lib_count == 0 and not lib_inv and ol_src != "gre_summarized"

        return {
            "hand": ZoneEvidence(
                source=h_src,
                observed_state_id=h_gsid,
                complete=h_complete,
                freshness_ms=h_fresh,
                inferred=h_inferred,
            ),
            "battlefield": bf_ev,
            "stack": stack_ev,
            "graveyard": gy_ev,
            "exile": exile_ev,
            "command": cmd_ev,
            "library": ZoneEvidence(
                source=l_src,
                observed_state_id=l_gsid,
                complete=lib_complete,
                freshness_ms=l_fresh,
                inferred=False,
            ),
            "opponent_hand": ZoneEvidence(
                source=oh_src,
                observed_state_id=oh_gsid,
                complete=opp_hand_complete,
                freshness_ms=oh_fresh,
                inferred=False,
            ),
            "opponent_library": ZoneEvidence(
                source=ol_src,
                observed_state_id=ol_gsid,
                complete=opp_lib_complete,
                freshness_ms=ol_fresh,
                inferred=False,
            ),
        }

    def get_zone_evidence(self) -> dict[str, ZoneEvidence]:
        """Return typed per-zone ``ZoneEvidence`` provenance for the current state."""
        with self._state_lock:
            return self._build_zone_evidence_locked()

    def _build_raw_snapshot_locked(self) -> dict:
        """Build a complete serializable snapshot from mutable state.

        Must be called with ``self._state_lock`` held.
        """
        self._prune_engine_busy_locked()
        opponent_seat = self.opponent_seat_id
        library_count = (
            self.get_zone_card_count(ZoneType.LIBRARY, self.local_seat_id) if self.local_seat_id else None
        )

        players_list = []
        for p in self.players.values():
            p_dict = p.to_dict()
            p_dict["is_local"] = p.seat_id == self.local_seat_id
            players_list.append(p_dict)

        revealed = {}
        for seat_id, grp_ids in self.revealed_cards.items():
            revealed[seat_id] = list(grp_ids)

        now_mono = time.monotonic()
        zone_evidence_objs = self._build_zone_evidence_locked(now_mono=now_mono)
        zone_evidence = {name: ev.to_dict() for name, ev in zone_evidence_objs.items()}
        state_obs_mono = getattr(self, "_last_state_observed_mono", None)
        state_freshness_ms = (
            max(0, int((now_mono - float(state_obs_mono)) * 1000))
            if isinstance(state_obs_mono, (int, float))
            else -1
        )
        log_gsid = getattr(self, "log_game_state_id", 0)
        summarized_gsid = getattr(self, "log_summarized_at_gsid", -1)
        state_provenance = {
            "source": str(getattr(self, "_last_state_source", "unobserved") or "unobserved"),
            "observed_state_id": log_gsid if isinstance(log_gsid, int) and log_gsid > 0 else None,
            "last_full_state_id": getattr(self, "_last_full_state_id", None),
            "summarized_at_state_id": (
                summarized_gsid if isinstance(summarized_gsid, int) and summarized_gsid >= 0 else None
            ),
            "summarized_active": isinstance(summarized_gsid, int) and summarized_gsid >= 0,
            "freshness_ms": state_freshness_ms,
            "hand_complete": zone_evidence_objs["hand"].complete,
            "battlefield_complete": zone_evidence_objs["battlefield"].complete,
            "stack_order_known": zone_evidence_objs["stack"].complete,
            "has_legal_request": bool(self.pending_decision or self.legal_actions or self.legal_actions_raw),
            "zones_complete": bool(
                zone_evidence_objs["hand"].complete
                and zone_evidence_objs["battlefield"].complete
                and zone_evidence_objs["stack"].complete
            ),
        }

        return {
            "match_id": self.match_id,
            "game_number": self.game_number,
            "opponent_name": self.opponent_name,
            "player_names": dict(self.player_names) if self._player_names_match_id == self.match_id else {},
            "format_name": self.format_name,
            "event_id": self.event_id,
            "deck_name": self.deck_name,
            "arena_deck_id": self.arena_deck_id,
            "local_seat_id": self.local_seat_id,
            "opponent_seat_id": opponent_seat,
            "turn_info": self.turn_info.to_dict(),
            "players": players_list,
            "zones": {
                "battlefield": self._battlefield_dicts_locked(),
                "my_hand": [obj.to_dict() for obj in self.hand] if self.local_seat_id else [],
                # Zone membership, not materialized objects: the opponent's
                # private hand cards never arrive as GameObjects, so counting
                # objects always reported 0 (2026-10-06 FRA games).
                "opponent_hand_count": self._opponent_hand_count_locked(opponent_seat),
                # Hidden library ids are listed in the zone; None (not 0) when
                # the zone or its member list has not been observed.
                "opponent_library_count": (
                    self.get_zone_card_count(ZoneType.LIBRARY, opponent_seat) if opponent_seat else None
                ),
                # Top-first: the Stack zone's own id order (arenamcp.stack_order).
                "stack": [obj.to_dict() for obj in self.stack],
                "graveyard": [obj.to_dict() for obj in self.graveyard],
                "exile": [obj.to_dict() for obj in self.get_objects_in_zone(ZoneType.EXILE)],
                "command": [
                    dict(obj.to_dict(), commander_casts=self.commander_casts.get(obj.grp_id, 0))
                    for obj in self.command
                ],
                "library_count": library_count if library_count is not None else "?",
                "library_count_source": "log_zone_membership" if library_count is not None else "unknown",
                # Our library cards the GRE has materialized for us (a search
                # reveals its candidates as private objects with us as viewer;
                # hidden cards never arrive as GameObjects). 2026-10-21 21:07:
                # Fblthp's SearchFromGroups offered six library ids nothing
                # could name.
                "library_visible": (
                    [obj.to_dict() for obj in self.get_objects_in_zone(ZoneType.LIBRARY, self.local_seat_id)]
                    if self.local_seat_id
                    else []
                ),
            },
            "hand_coverage": self._hand_coverage_locked(),
            "zone_evidence": zone_evidence,
            "state_provenance": state_provenance,
            "pending_decision": self.pending_decision,
            "_log_game_state_id": getattr(self, "log_game_state_id", 0),
            "_log_summarized_at_gsid": getattr(self, "log_summarized_at_gsid", -1),
            "decision_seat_id": self.decision_seat_id,
            # Offered triggers can still be in Arena's pending-ability zone,
            # before they belong to the stack (#313). Expose only the current
            # request's known offered objects (never the whole object cache),
            # including cards privately revealed to our seat via GRE viewers.
            "pending_selection_objects": [
                {
                    **obj.to_dict(),
                    "selection_source_grp_id": (
                        self.game_objects[obj.parent_instance_id].grp_id
                        if obj.parent_instance_id in self.game_objects
                        else 0
                    ),
                }
                for iid in (self.decision_context or {}).get("option_ids", [])
                if (obj := self.game_objects.get(iid)) is not None
                and (
                    (
                        (self.decision_context or {}).get("context_raw")
                        == "SelectionContext_TriggeredAbility"
                        and obj.object_kind == GameObjectKind.ABILITY
                    )
                    or (
                        (self.decision_context or {}).get("context_raw")
                        != "SelectionContext_TriggeredAbility"
                        and (self.decision_context or {}).get("id_type") == "IdType_InstanceId"
                        and is_object_visible_to_seat(obj, self.local_seat_id)
                    )
                )
            ],
            "decision_context": self.decision_context,
            "last_cleared_decision": self.last_cleared_decision,
            "legal_actions": list(self.legal_actions),
            "legal_actions_raw": copy.deepcopy(self.legal_actions_raw),
            "pending_combat_steps": self._pending_combat_steps.copy(),
            "recent_events": list(self.recent_events),
            "raw_gre_events": copy.deepcopy(self.raw_gre_events[-self._max_snapshot_raw_gre_events :]),
            "raw_gre_event_count": len(self.raw_gre_events),
            "commentary_events": list(self._commentary_journal),
            "commentary_source_sequence": self._raw_gre_sequence,
            "damage_taken": dict(self.damage_taken),
            "revealed_cards": revealed,
            # [{instance_id, grp_id, name, zone}] still in the opponent's hand;
            # server.get_game_state publishes it as "revealed_cards".
            "revealed_in_opponent_hand": self._revealed_in_opponent_hand_locked(opponent_seat),
            "last_game_result": self.last_game_result,
            "deck_cards": list(self.deck_cards),
            # ── Phase 1 turbo-charge fields ──
            "designations": {seat: list(desigs) for seat, desigs in self.designations.items()}
            if self.designations
            else {},
            "dungeon_status": dict(self.dungeon_status) if self.dungeon_status else {},
            "timer_state": copy.deepcopy(self.timer_state) if self.timer_state else {},
            "game_engine_busy": self.engine_busy_until > time.time(),
            "engine_busy": copy.deepcopy(self.engine_busy_flags) if self.engine_busy_flags else {},
            # Everything kept (50): mana activations crowd the window, and the
            # concede check must see every spell we cast this turn.
            "action_history": list(self.action_history) if self.action_history else [],
            "sideboard_cards": list(self.sideboard_cards) if self.sideboard_cards else [],
            "commander_grp_ids": list(self.commander_grp_ids),
            "commander_casts": dict(self.commander_casts),
            "format": self.format_profile.format_summary() if getattr(self, "format_profile", None) else "",
            "format_profile": self.format_profile.__dict__ if getattr(self, "format_profile", None) else None,
        }

    def publish_snapshot(self) -> None:
        """Publish a consistent immutable snapshot for readers."""
        with self._state_lock:
            self._published_snapshot = self._build_raw_snapshot_locked()

    def get_published_snapshot(self, deep_copy: bool = True) -> dict:
        """Return the latest published snapshot.

        Args:
            deep_copy: When True (default), return a deep copy suitable for
                callers that may mutate data. When False, return a read-only
                reference for fast internal reads.
        """
        with self._state_lock:
            if self.engine_busy_flags and self.engine_busy_until <= time.time():
                self._published_snapshot = self._build_raw_snapshot_locked()
            if deep_copy:
                return copy.deepcopy(self._published_snapshot)
            return self._published_snapshot

    def get_snapshot(self) -> dict:
        """Get a TUI-friendly snapshot with lazy card-name enrichment.

        Reads only from the published immutable snapshot to avoid mixed-frame
        reads while parser updates are in flight.
        """
        raw = self.get_published_snapshot()

        def enrich_obj(data: dict) -> dict:
            enriched = dict(data)
            grp_id = int(enriched.get("grp_id", 0) or 0)
            if grp_id:
                try:
                    from arenamcp import card_lookup

                    is_ability = enriched.get("object_kind") == "ABILITY"
                    # An ability id read through the card table can name an unrelated card,
                    # and a face-down card read through the ability table resolves wrongly.
                    if is_ability:
                        card_info = card_lookup.enrich_ability(grp_id)
                    else:
                        card_info = card_lookup.card_object_info(enriched)
                    enriched["name"] = card_info.get("name", f"Unknown ({grp_id})")
                    enriched["type_line"] = card_info.get("type_line", "")
                    enriched["mana_cost"] = card_info.get("mana_cost", "")
                    enriched["oracle_text"] = card_info.get("oracle_text", "")

                    parent_instance_id = enriched.get("parent_instance_id")
                    if parent_instance_id is not None:
                        parent_obj = self.game_objects.get(int(parent_instance_id))
                        if parent_obj is not None:
                            source_info = card_lookup.enrich_with_oracle_text(parent_obj.grp_id)
                            source_name = source_info.get("name", "") or f"Card#{parent_obj.grp_id}"
                            enriched["source_card"] = {
                                "instance_id": parent_obj.instance_id,
                                "grp_id": parent_obj.grp_id,
                                "name": source_name,
                                "oracle_text": source_info.get("oracle_text", ""),
                            }
                            if enriched.get("type_line") == "Ability" and enriched.get("name", "").startswith(
                                "Ability (ID:"
                            ):
                                enriched["name"] = f"{source_name} ability"
                                enriched["oracle_text"] = enriched["oracle_text"] or source_info.get(
                                    "oracle_text", ""
                                )
                except Exception as e:
                    logger.debug(f"Card info lookup failed for grp_id={grp_id}: {e}")
                    enriched["name"] = f"Unknown ({grp_id})"
                    enriched["type_line"] = ""
                    enriched.setdefault("oracle_text", "")
            else:
                enriched.setdefault("name", "Unknown")
            if "commander_casts" in data:
                enriched["commander_casts"] = data["commander_casts"]
            elif hasattr(self, "commander_grp_ids") and grp_id in self.commander_grp_ids:
                enriched["commander_casts"] = getattr(self, "commander_casts", {}).get(grp_id, 0)
            elif hasattr(self, "commander_casts") and grp_id in self.commander_casts:
                enriched["commander_casts"] = self.commander_casts[grp_id]
            return enriched

        zones = raw.get("zones", {})
        raw["zones"] = {
            "battlefield": [enrich_obj(o) for o in zones.get("battlefield", [])],
            "my_hand": [enrich_obj(o) for o in zones.get("my_hand", [])],
            "opponent_hand_count": zones.get("opponent_hand_count", 0),
            "opponent_library_count": zones.get("opponent_library_count"),
            "stack": [enrich_obj(o) for o in zones.get("stack", [])],
            "graveyard": [enrich_obj(o) for o in zones.get("graveyard", [])],
            "exile": [enrich_obj(o) for o in zones.get("exile", [])],
            "command": [enrich_obj(o) for o in zones.get("command", [])],
            "library_count": zones.get("library_count", "?"),
            "library_count_source": zones.get("library_count_source", "unknown"),
            "library_visible": [enrich_obj(o) for o in zones.get("library_visible", [])],
        }
        return raw

    def clear_pending_combat_steps(self) -> None:
        """Clear the pending combat steps after processing."""
        with self._state_lock:
            self._pending_combat_steps.clear()
            self._published_snapshot = self._build_raw_snapshot_locked()

    def _clear_action_window(self, reason: str) -> None:
        """Clear stale local action/priority state for a new game window."""
        ctx_type = (self.decision_context or {}).get("type", "")
        if (
            ctx_type
            in {
                "actions_available",
                "declare_attackers",
                "declare_blockers",
                "assign_damage",
                "order_combat_damage",
            }
            and self.pending_decision
        ):
            logger.info("Clearing stale decision '%s' (%s)", self.pending_decision, reason)
            self.last_cleared_decision = self.pending_decision
            self.pending_decision = None
            self.decision_seat_id = None
            self.decision_context = None
            self.decision_timestamp = 0

        if self.legal_actions or self.legal_actions_raw:
            logger.info(
                "Clearing stale legal actions (%d summarized, %d raw) (%s)",
                len(self.legal_actions),
                len(self.legal_actions_raw),
                reason,
            )
            self.legal_actions = []
            self.legal_actions_raw = []

    def get_seat_source_name(self) -> str:
        """Get human-readable name of the seat ID source."""
        if self._seat_source == 0:
            return "None"
        if self._seat_source == 1:
            return "Inferred"
        if self._seat_source == 2:
            return "System"
        if self._seat_source == 3:
            return "User"
        return "Unknown"

    def _set_local_seat_id_locked(self, seat_id: int, source: int = 2) -> bool:
        """Update local_seat_id under ``self._state_lock`` without publishing."""
        if source >= self._seat_source:
            changed = self.local_seat_id != seat_id or self._seat_source != source
            self.local_seat_id = seat_id
            self._seat_source = source
            source_name = self.get_seat_source_name()
            logger.info(f"Set local_seat_id to {seat_id} (Source: {source_name})")
            return changed
        logger.info(f"Ignored seat update to {seat_id} (Source {source} < Current {self._seat_source})")
        return False

    def set_local_seat_id(self, seat_id: int, source: int = 2) -> None:
        """Explicitly set the local player's seat ID if source priority allows.

        Source levels:
        1: Inferred (from hand visibility)
        2: System (from MatchCreated events)
        3: User (Manual override via F8)

        Args:
            seat_id: The local player's seat ID.
            source: Priority level (default 2=System).
        """
        with self._state_lock:
            self._set_local_seat_id_locked(seat_id, source=source)
            self._published_snapshot = self._build_raw_snapshot_locked()

    def reset_local_player(self, force: bool = False) -> None:
        """Reset local_seat_id logic.

        Args:
            force: If True, reset EVERYTHING (used for full restart).
                   If False, only reset INFERRED (1) sources.
                   System (2) and User (3) are preserved across game resets (e.g. BO3).
        """
        with self._state_lock:
            if force or self._seat_source <= 1:
                self.local_seat_id = None
                self._seat_source = 0
                logger.info("Reset local_seat_id (cleared)")
            else:
                logger.info(
                    f"Preserving local_seat_id={self.local_seat_id} (Source: {self.get_seat_source_name()})"
                )
            self._published_snapshot = self._build_raw_snapshot_locked()

    def ensure_local_seat_id(self) -> None:
        """Ensure local_seat_id is set by inferring from existing data.

        Called by server before returning game state to ensure is_local
        is correctly determined. Uses hand zone with cards that have
        known grp_ids (you can see your own cards but not opponent's).
        """
        if self.local_seat_id is not None:
            return  # Already set

        # Try to infer from hand zones that have cards with VISIBLE grp_ids
        # Opponent's hand zone may have instance_ids but grp_id=0 (hidden)
        for zone in self.zones.values():
            if zone.zone_type != ZoneType.HAND:
                continue
            if zone.owner_seat_id is None:
                continue
            if not zone.object_instance_ids:
                continue

            # Check if ANY card in this hand has a known grp_id (not 0)
            has_visible_card = False
            for instance_id in zone.object_instance_ids:
                obj = self.game_objects.get(instance_id)
                if obj and obj.grp_id != 0:
                    has_visible_card = True
                    break

            if has_visible_card:
                # Use source=1 (Inferred)
                self.set_local_seat_id(zone.owner_seat_id, source=1)
                return

        # Fallback: log that we couldn't determine local player
        logger.debug("Could not infer local_seat_id - no hand zone with visible grp_ids found")

    def _reconcile_local_hand_objects_locked(self, raw_game_objects: list[dict]) -> None:
        """Surface object diffs targeting an unconfirmed local hand zone.

        Leaves ``zone.object_ids_known`` as ``False`` so hand coverage stays
        incomplete until an explicit ``ZoneType_Hand`` membership list arrives.
        """
        local_hand_zones = {
            zone.zone_id: zone
            for zone in self.zones.values()
            if zone.zone_type == ZoneType.HAND and zone.owner_seat_id == self.local_seat_id
        }
        if not local_hand_zones:
            return
        for obj_data in raw_game_objects:
            iid = _coerce_int(obj_data.get("instanceId", 0), 0)
            if iid <= 0:
                continue
            obj = self.game_objects.get(iid)
            if obj is None:
                continue
            target_zone = local_hand_zones.get(obj.zone_id)
            if target_zone is not None:
                if (
                    not target_zone.object_ids_known
                    and obj.object_kind != GameObjectKind.REVEALED_CARD
                    and obj.owner_seat_id in (None, self.local_seat_id)
                    and iid not in target_zone.object_instance_ids
                ):
                    target_zone.object_instance_ids.append(iid)
                    zmeta = self._zone_provenance_meta.setdefault(target_zone.zone_id, {})
                    zmeta.setdefault(
                        "source", str(getattr(self, "_last_state_source", "gre_diff") or "gre_diff")
                    )
                    zmeta["observed_state_id"] = (
                        self.log_game_state_id
                        if getattr(self, "log_game_state_id", 0) > 0
                        else zmeta.get("observed_state_id")
                    )
                    zmeta["observed_mono"] = time.monotonic()
                    zmeta["inferred"] = True
            else:
                for hand_zone in local_hand_zones.values():
                    if not hand_zone.object_ids_known and iid in hand_zone.object_instance_ids:
                        hand_zone.object_instance_ids = [
                            existing_id for existing_id in hand_zone.object_instance_ids if existing_id != iid
                        ]

    def _local_has_off_hand_land_play_locked(self, local_seat: int) -> bool:
        """True when the local player controls a static top-of-library or graveyard land-play effect."""
        candidates = list(self.battlefield) + [
            obj for obj in self.command if obj.object_kind == GameObjectKind.EMBLEM
        ]
        for obj in candidates:
            if obj.is_phased_out or obj.face_down:
                continue
            controller = obj.controller_seat_id if obj.controller_seat_id is not None else obj.owner_seat_id
            if controller != local_seat:
                continue
            removed = {str(r).strip().lower() for r in obj.removed_abilities}
            if "all abilities" in removed or "all" in removed:
                continue
            if any(_oracle_grants_off_hand_land_play(str(g)) for g in obj.granted_abilities):
                return True
            if obj.grp_id <= 4:
                continue
            cached = self._off_hand_land_play_cache.get(obj.grp_id)
            if cached is None:
                info: dict[str, Any] = {}
                try:
                    from arenamcp import card_lookup

                    info = card_lookup.enrich_with_oracle_text(obj.grp_id) or {}
                except Exception as exc:
                    logger.debug("Off-hand land play lookup failed for grp_id=%s: %s", obj.grp_id, exc)
                texts = [str(info.get("oracle_text") or "")]
                for face in info.get("related_faces") or ():
                    if isinstance(face, dict):
                        texts.append(str(face.get("oracle_text") or ""))
                cached = any(_oracle_grants_off_hand_land_play(text) for text in texts)
                self._off_hand_land_play_cache[obj.grp_id] = cached
            if cached:
                return True
        return False

    def _backfill_local_hand_from_actions(self, msg: dict) -> bool:
        """Backfill missing local hand cards revealed by an ActionsAvailableReq.

        After a summarized event (e.g. mass bounce or draw-7), newly created
        hand cards may be absent from ``game_objects`` even when Arena lists
        their ``instanceId`` in the local hand zone or offers to cast/play them.

        Two strictly guarded paths avoid fabricating non-hand cards:
        1. Authoritative membership: ``instanceId`` is already listed in the
           local hand zone's ``object_instance_ids`` and is missing from
           ``game_objects`` (or has ``grp_id <= 4`` in that zone). Safe for
           Cast, Play, and hand-zone Activate (e.g. Cycling).
        2. Unconfirmed post-summary hand: local hand membership was invalidated
           by a hand-affecting summary and has not yet been refreshed. Only a
           plain Cast/Play action with no off-hand markers (``sourceId``,
           ``abilityGrpId``, ``alternativeGrpId``, ``alternativeSourceZcid``,
           ``disqualifyingSourceId``), absent from ``game_objects`` and all
           other zones, and not a known commander, is appended while keeping
           ``object_ids_known = False``.
        """
        local_seat = self.local_seat_id
        if local_seat is None:
            return False

        # Never backfill into local hand while deciding for another player
        # (e.g. controlling opponent's turn via Mindslaver / Emrakul).
        if self.turn_info.decision_player not in (0, local_seat):
            return False
        priority_player = self.turn_info.priority_player
        controlled_opp = self.players.get(priority_player) if priority_player not in (0, local_seat) else None
        if controlled_opp is not None and controlled_opp.controller_seat_id == local_seat:
            return False

        seat_hint = _coerce_optional_int(msg.get("systemSeatId"))
        seat_ids = _ensure_int_list(msg.get("systemSeatIds", []))
        if seat_hint is not None and seat_hint != local_seat:
            return False
        if seat_ids and local_seat not in seat_ids:
            return False

        local_hand_zones = [
            zone
            for zone in self.zones.values()
            if zone.zone_type == ZoneType.HAND and zone.owner_seat_id == local_seat
        ]
        if not local_hand_zones:
            return False

        req = msg.get("actionsAvailableReq")
        if not isinstance(req, dict):
            return False
        active_actions = _ensure_dict_list(req.get("actions", []))
        inactive_actions = _ensure_dict_list(req.get("inactiveActions", []))
        if not active_actions and not inactive_actions:
            return False

        from arenamcp.mana import LAND_PLAY_ACTION_TYPES, SPELL_CAST_TYPES

        primary_types = frozenset(
            {
                "ActionType_Cast",
                "ActionType_Play",
                "ActionType_CastLeft",
                "ActionType_CastMdfc",
                "ActionType_CastMDFC",
                "ActionType_CastPrototype",
            }
        )

        def _action_bucket(action: dict) -> int:
            atype = str(action.get("actionType") or "")
            if atype in primary_types:
                return 0
            if atype in LAND_PLAY_ACTION_TYPES or atype.removeprefix("ActionType_") in SPELL_CAST_TYPES:
                return 1
            if atype == "ActionType_Activate":
                return 2
            return 3

        ordered_actions: list[dict] = []
        for bucket in (0, 1, 2):
            for source in (active_actions, inactive_actions):
                for action in source:
                    if _action_bucket(action) == bucket:
                        ordered_actions.append(action)
        if not ordered_actions:
            return False

        local_hand_zone_ids = {z.zone_id for z in local_hand_zones}
        non_hand_member_ids: set[int] = set()
        for zone in self.zones.values():
            if zone.zone_id in local_hand_zone_ids or zone.zone_type == ZoneType.REVEALED:
                continue
            non_hand_member_ids.update(zone.object_instance_ids)

        unconfirmed_hand_zone = next((z for z in local_hand_zones if not z.object_ids_known), None)
        allow_unconfirmed = unconfirmed_hand_zone is not None and bool(
            getattr(self, "_hand_invalidated_by_summary", False)
        )
        commander_ids = set(self.commander_grp_ids)
        skip_unconfirmed_land_play: bool | None = None
        backfilled = False

        for action in ordered_actions:
            atype = str(action.get("actionType") or "")
            is_cast = atype.removeprefix("ActionType_") in SPELL_CAST_TYPES
            is_play = atype in LAND_PLAY_ACTION_TYPES
            is_activate = atype == "ActionType_Activate"
            if not (is_cast or is_play or is_activate):
                continue

            iid = _coerce_int(action.get("instanceId", 0), 0)
            gid = _coerce_int(action.get("grpId", 0), 0)
            if iid <= 0 or gid <= 4:
                continue
            if iid in non_hand_member_ids:
                continue

            member_zone = next((z for z in local_hand_zones if iid in z.object_instance_ids), None)
            existing = self.game_objects.get(iid)

            if existing is not None:
                if existing.zone_id not in {z.zone_id for z in local_hand_zones}:
                    continue
                if member_zone is not None:
                    if existing.grp_id <= 4:
                        existing.grp_id = gid
                        backfilled = True
                    continue
                if (
                    allow_unconfirmed
                    and unconfirmed_hand_zone is not None
                    and existing.zone_id == unconfirmed_hand_zone.zone_id
                    and existing.object_kind != GameObjectKind.REVEALED_CARD
                    and existing.owner_seat_id in (None, local_seat)
                ):
                    unconfirmed_hand_zone.object_instance_ids.append(iid)
                    if existing.grp_id <= 4:
                        existing.grp_id = gid
                    backfilled = True
                continue

            if member_zone is not None:
                obj = GameObject(
                    instance_id=iid,
                    grp_id=gid,
                    zone_id=member_zone.zone_id,
                    owner_seat_id=local_seat,
                    controller_seat_id=local_seat,
                    visibility="Visibility_Private",
                    object_kind=GameObjectKind.CARD,
                )
                self.game_objects[iid] = obj
                self._track_played_card(obj)
                backfilled = True
                continue

            if not allow_unconfirmed or unconfirmed_hand_zone is None:
                continue
            if not (is_cast or is_play):
                continue
            if (
                action.get("sourceId")
                or action.get("abilityGrpId")
                or action.get("alternativeGrpId")
                or action.get("alternativeSourceZcid")
                or action.get("disqualifyingSourceId")
                or gid in commander_ids
            ):
                continue
            if is_play:
                if skip_unconfirmed_land_play is None:
                    skip_unconfirmed_land_play = self._local_has_off_hand_land_play_locked(local_seat)
                if skip_unconfirmed_land_play:
                    continue

            unconfirmed_hand_zone.object_instance_ids.append(iid)
            obj = GameObject(
                instance_id=iid,
                grp_id=gid,
                zone_id=unconfirmed_hand_zone.zone_id,
                owner_seat_id=local_seat,
                controller_seat_id=local_seat,
                visibility="Visibility_Private",
                object_kind=GameObjectKind.CARD,
            )
            self.game_objects[iid] = obj
            self._track_played_card(obj)
            backfilled = True

        return backfilled

    def update_from_message(self, message: dict) -> None:
        """Update game state from a GameStateMessage payload.

        Handles both full and incremental (diff) updates from the game.
        All updates are treated as upserts (create or update).

        Args:
            message: The GameStateMessage dict from parsed log event.
        """
        with self._state_lock:
            self._apply_message_locked(message)
            self._published_snapshot = self._build_raw_snapshot_locked()

    def _apply_message_locked(self, message: dict) -> None:
        """Apply a GameStateMessage payload under ``self._state_lock`` without publishing."""
        msg_type = message.get("type", "Unknown")
        logger.debug(f"Processing GameStateMessage type: {msg_type}")

        # Between BO3 games, late sideboard diffs can restore the previous
        # turn after IntermissionReq reset us. Arena starts the next game
        # with a full pregame board whose turnInfo omits turnNumber. Clear
        # the old game *before* applying that board and its opening draw.
        info = message.get("gameInfo") or {}
        if (
            msg_type == "GameStateType_Full"
            and info.get("stage") == "GameStage_Start"
            and self.turn_info.turn_number > 0
        ):
            match_id = info.get("matchID") or info.get("matchId")
            same_room = match_id and self.match_id in (None, match_id)
            self.reset(keep_room=bool(same_room))

        # Newest gameStateId this log has applied.
        now_mono = time.monotonic()
        is_full_state = msg_type == "GameStateType_Full"
        frame_source = "gre_full" if is_full_state else "gre_diff"
        gsid = message.get("gameStateId")
        if isinstance(gsid, int) and gsid > getattr(self, "log_game_state_id", 0):
            self.log_game_state_id = gsid
        frame_gsid = (
            gsid
            if isinstance(gsid, int) and gsid > 0
            else (self.log_game_state_id if getattr(self, "log_game_state_id", 0) > 0 else None)
        )
        self._last_state_source = frame_source
        self._last_state_observed_mono = now_mono
        if is_full_state:
            self._last_full_state_id = frame_gsid
            self._last_full_state_mono = now_mono

        # A subsequent full frame restores authoritative ground truth across
        # zones, clearing any superseded summarized-log marker.
        if is_full_state and getattr(self, "log_summarized_at_gsid", -1) >= 0:
            if (
                info.get("stage") == "GameStage_Start"
                or (isinstance(gsid, int) and gsid > self.log_summarized_at_gsid)
                or (gsid is None and bool(message.get("zones")))
            ):
                self.log_summarized_at_gsid = -1
                self._hand_invalidated_by_summary = False
                self._battlefield_invalidated_by_summary = False
                self._stack_invalidated_by_summary = False
                self._graveyard_invalidated_by_summary = False
                self._exile_invalidated_by_summary = False
                self._library_invalidated_by_summary = False

        # Update turn info FIRST so that zone updates use the correct turn number
        turn_info = message.get("turnInfo")
        if turn_info:
            self._update_turn_info(turn_info)

        # Update game objects
        game_objects = _ensure_dict_list(message.get("gameObjects", []))
        for obj_data in game_objects:
            self._update_game_object(obj_data)

        # Update zones
        zones = _ensure_dict_list(message.get("zones", []))
        for zone_data in zones:
            self._update_zone(
                zone_data,
                is_full=is_full_state,
                source=frame_source,
                observed_state_id=frame_gsid,
                observed_mono=now_mono,
            )

        # When local hand membership is unconfirmed, surface any objects
        # explicitly placed into the local hand zone without claiming full
        # hand membership is known.
        if game_objects and self.local_seat_id is not None:
            self._reconcile_local_hand_objects_locked(game_objects)

        # Update players
        players = _ensure_dict_list(message.get("players", []))
        players = self._reconcile_terminal_life(players, message.get("annotations", []))
        for player_data in players:
            self._update_player(player_data)

        # ConnectResp often omits commanderGrpIds. Learn physical cards
        # from our command zone once, retaining their identity after they
        # move to the stack/battlefield. Emblems and abilities also live
        # here, but are not commanders or part of the submitted deck.
        if self.local_seat_id is not None:
            for card in self.command:
                if (
                    card.owner_seat_id == self.local_seat_id
                    and card.object_kind in (GameObjectKind.CARD, GameObjectKind.UNKNOWN)
                    and card.grp_id > 4
                    and card.grp_id not in self.commander_grp_ids
                ):
                    self.commander_grp_ids.append(card.grp_id)
            if self._connection_deck_metadata is not None:
                self._connection_deck_metadata["commander_grp_ids"] = list(self.commander_grp_ids)

        # Process gameInfo after players so team/status data is available.
        game_info = message.get("gameInfo")
        metadata = self._connection_deck_metadata
        if metadata and metadata.get("match_id") is None:
            observed_match = (game_info or {}).get("matchID") or (game_info or {}).get("matchId")
            if observed_match:
                metadata["match_id"] = observed_match
            # Gameplay consumed this connection. Without an explicit ID,
            # retain its deck for this game but never carry it speculatively
            # across a later match boundary.
            metadata["unbound"] = False
        if game_info:
            self._process_game_info(game_info)

        # Process annotations (damage, counters, zone transfers, reveals, etc.)
        player_abilities_dirty = self._prepare_player_abilities_for_message(message)
        persistent_annotations = _ensure_list(message.get("persistentAnnotations", []))
        self._track_ability_losses(message, persistent_annotations, game_objects)
        annotations = _ensure_list(message.get("annotations", []))
        if annotations:
            self._process_annotations(annotations)
            self._record_observer_facts(annotations)
        self._track_attachments(message, persistent_annotations)
        if persistent_annotations:
            self._process_annotations(persistent_annotations)
        if player_abilities_dirty:
            self._sync_player_abilities_locked()

        # Ensure lands_played is correct even when Arena omits player data.
        # After the annotations: their PlayLand zone transfer is what marks a
        # land entered_via_play_land, and the GSM that plays a land never
        # carries player data. Run before them, the drop counted one GSM
        # late (2026-10-19 T6, match abde2a07: the line search planned a
        # second Mountain with the land already played).
        self._infer_lands_played()

        # Clear untap step flag after processing all objects in this message
        self._in_untap_step = False

        # MEMORY OPTIMIZATION: Periodically clean up stale objects
        # Objects can accumulate when tokens die or cards are exiled from exile
        if len(self.game_objects) > 200:  # Only cleanup when dict gets large
            self._cleanup_stale_objects()

        # After the annotations, which may still name a deleted object (ResolutionComplete).
        self._apply_deleted_instance_ids(message)
        self._update_draw_inventory(message)

        # #112: a Room door's promised token may have arrived with this message.
        self._refresh_room_door_facts()

    def _update_draw_inventory(self, message: dict) -> None:
        from arenamcp.commentary.library_inventory import DrawInventory

        try:
            if message.get("type") == "GameStateType_Full":
                connection = self._connection_deck_metadata
                self._draw_inventory = None
                if connection and not connection.get("draw_opening_consumed"):
                    self._draw_inventory = DrawInventory.start(message, connection)
                    connection["draw_opening_consumed"] = True
            elif self._draw_inventory and not self._draw_inventory.advance(message):
                self._draw_inventory = None
        except (ValueError, KeyError, TypeError, AttributeError):
            # Malformed optional GRE evidence must not affect normal gameplay.
            self._draw_inventory = None

    def commentary_library_counts(self, match_id, game_number, seat, state_id, *, allow_private, battlefield):
        """Copy current proven grp-id counts for local commentary only, never to a shared snapshot."""
        census = self.commentary_removal_census(
            match_id, game_number, seat, state_id, allow_private=allow_private, battlefield=battlefield
        )
        return census[0] if census is not None else None

    def commentary_removal_census(self, match_id, game_number, seat, state_id, *, allow_private, battlefield):
        """Return the private inventory and a verified local Plains count from one GRE frame."""
        from arenamcp.combat_keywords import printed_combat_keywords

        with self._state_lock:
            proof = self._draw_inventory
            if (
                allow_private is not True
                or proof is None
                or type(game_number) is not int
                or game_number != 1
                or self.game_number != game_number
                or proof.match != match_id
                or self.match_id != match_id
                or type(seat) is not int
                or proof.seat != seat
                or self.local_seat_id != seat
                or type(state_id) is not int
                or proof.state_id != state_id
                or self.log_game_state_id != state_id
                or getattr(self, "log_summarized_at_gsid", -1) >= 0
                or self.get_zone_card_count(ZoneType.LIBRARY, seat) != sum(proof.remaining.values())
            ):
                return None
            # The bridge's projection may omit visibility; prove every announced
            # board identity against the same GRE frame and its explicit members.
            zones = [z for z in self.zones.values() if z.zone_type == ZoneType.BATTLEFIELD]
            if not zones or any(not z.object_ids_known for z in zones):
                return None
            members = {iid for z in zones for iid in z.object_instance_ids}
            objects = self.get_objects_in_zone(ZoneType.BATTLEFIELD)
            if len(members) != len(objects) or any(
                obj.visibility != "Visibility_Public" or obj.face_down for obj in objects
            ):
                return None
            if (
                not isinstance(battlefield, dict)
                or set(battlefield) != members
                or self._current_result_locked()
            ):
                return None
            if any(source in members and target in members for source, target in self._attachments.values()):
                return None
            local_plains = 0
            for obj in objects:
                row = battlefield[obj.instance_id]
                if (row.get("grp_id"), row.get("controller_seat_id")) != (obj.grp_id, obj.controller_seat_id):
                    return None
                # A bridge row or serializer may omit zero-valued modifiers.
                # Do not count against a weaker/tappable/unprotected version
                # of the same id or rely on printed types after a type change.
                if (
                    obj.modified_types
                    or obj.granted_abilities
                    or obj.removed_abilities
                    or obj.chosen_player_links
                    or obj.is_phased_out
                    or obj.copied_from_grp_id
                    or obj.modified_name
                    or obj.counters
                    or row.get("damage", 0) != obj.damage
                    or row.get("is_tapped", False) != obj.is_tapped
                ):
                    return None
                for key in ("modified_power", "modified_toughness"):
                    if row.get(key) != getattr(obj, key):
                        return None
                for key in ("power", "toughness"):
                    value = getattr(obj, key)
                    if value is not None and row.get(key) != value:
                        return None
                printed_keywords = printed_combat_keywords(row.get("oracle_text") or "")
                current_keywords = {str(k).lower() for k in (row.get("keywords") or ())}
                raw_keywords = {str(k).lower() for k in obj.keywords}
                if current_keywords - (raw_keywords | printed_keywords) or raw_keywords - current_keywords:
                    return None
                if obj.native_abilities_incomplete or set(obj.ability_grp_ids) != set(
                    row.get("ability_grp_ids") or ()
                ):
                    return None
                printed_types = row["type_line"].split(" — ")[0].split()
                if any(str(t).removeprefix("CardType_") not in printed_types for t in obj.card_types):
                    return None
                if obj.controller_seat_id != seat and "Creature" in printed_types:
                    permanent_types = {
                        "Artifact",
                        "Battle",
                        "Creature",
                        "Enchantment",
                        "Land",
                        "Planeswalker",
                    }
                    printed = permanent_types.intersection(printed_types)
                    current = {str(t).removeprefix("CardType_") for t in obj.card_types}
                    # Known types can disappear as well as be added. Multitype eligibility
                    # needs affirmative native evidence for each printed permanent type.
                    if (current or len(printed) > 1) and current.intersection(permanent_types) != printed:
                        return None
                if obj.controller_seat_id == seat and local_plains is not None:
                    raw_land = any(str(t).removeprefix("CardType_") == "Land" for t in obj.card_types)
                    printed_subtypes = row["type_line"].partition(" — ")[2].split()
                    if raw_land != ("Land" in printed_types):
                        local_plains = None
                    elif raw_land:
                        # Cross-check live subtypes with the qualified print. A missing
                        # or conflicting subtype should only withhold this conditional out.
                        if set(obj.subtypes) != set(printed_subtypes):
                            local_plains = None
                        elif "Plains" in obj.subtypes:
                            local_plains += 1
                if {"Legendary", "SuperType_Legendary"}.intersection(
                    obj.super_types or ()
                ) and "Legendary" not in printed_types:
                    return None
            return dict(proof.remaining), local_plains

    def _apply_deleted_instance_ids(self, message: dict) -> None:
        """Forget the objects a GameStateMessage lists in ``diffDeletedInstanceIds``.

        Arena sends a zone whose last object left without ``objectInstanceIds``
        (``_update_zone`` keeps the old list then) and names the gone object
        here instead. Ledger #89 (2026-10-19 c8ea2b6c): gsid 440 resolved
        Essence Channeler's trigger 406, sent the stack zone without ids and
        ``diffDeletedInstanceIds: [406]``, and 406 stayed on the coach's stack
        to the end of the game. A deleted id never comes back (a card
        that changes zones gets a new id through ObjectIdChanged and its old id
        is deleted from Limbo later), so it leaves every zone and the object map.
        """
        deleted = set(_ensure_int_list(message.get("diffDeletedInstanceIds", [])))
        if not deleted:
            return
        for zone in self.zones.values():
            if any(iid in deleted for iid in zone.object_instance_ids):
                zone.object_instance_ids = [iid for iid in zone.object_instance_ids if iid not in deleted]
        for iid in deleted:
            self.game_objects.pop(iid, None)

    def _record_observer_facts(self, annotations: list) -> None:
        """Dispatch parsed GRE annotations to any registered annotation observers."""
        try:
            from arenamcp.coaching_hooks import get_annotation_observers

            observers = get_annotation_observers()
            if not observers:
                return

            def describe(instance_id: int) -> dict | None:
                obj = self.game_objects.get(instance_id)
                if obj is None:
                    return None
                card = obj
                if obj.object_kind == GameObjectKind.ABILITY and obj.parent_instance_id:
                    card = self.game_objects.get(obj.parent_instance_id) or obj
                controller = (
                    obj.controller_seat_id if obj.controller_seat_id is not None else obj.owner_seat_id
                )
                return {"controller": controller, "grp_id": card.grp_id, "types": list(obj.card_types or [])}

            stores = getattr(self, "_observer_facts", None)
            if stores is None:
                stores = self._observer_facts = {}
            seqs = getattr(self, "_observer_fact_seqs", None)
            if seqs is None:
                seqs = self._observer_fact_seqs = {}

            now = time.monotonic()
            for name, extractor in observers.items():
                facts = extractor(
                    annotations,
                    describe=describe,
                    name_of=self._resolve_card_name,
                    local_seat=self.local_seat_id,
                    seats=list(self.players),
                    match_id=self.match_id,
                    game_number=getattr(self, "game_number", None),
                    turn=self.turn_info.turn_number,
                    phase=self.turn_info.phase,
                    step=self.turn_info.step,
                    active_player=self.turn_info.active_player,
                )
                if not facts:
                    continue
                store = stores.setdefault(name, deque(maxlen=64))
                seq = seqs.get(name, 0)
                for fact in facts:
                    seq += 1
                    fact["seq"] = seq
                    fact["at"] = now
                    store.append(fact)
                    if fact.get("kind") == "self_harm":
                        logger.info(
                            "Log fact: our %s killed our own %s (%s)",
                            fact.get("source_name"),
                            fact.get("target_name"),
                            fact.get("category"),
                        )
                seqs[name] = seq
        except Exception as exc:  # observation must never break parsing
            logger.debug("Annotation observer failed: %s", exc)

    def annotation_facts_since(self, name: str, seq: int) -> tuple[list[dict], int]:
        """Observer facts under ``name`` newer than ``seq``, and the newest sequence number."""
        with self._state_lock:
            stores = getattr(self, "_observer_facts", None) or {}
            seqs = getattr(self, "_observer_fact_seqs", None) or {}
            store = stores.get(name) or ()
            facts = [dict(fact) for fact in store if fact.get("seq", 0) > seq]
            return facts, int(seqs.get(name, 0))

    def _sync_player_abilities_locked(self) -> None:
        """Recompute each Player's ability_grp_ids from tracked player-ability annotations."""
        by_seat: dict[int, set[int]] = {}
        for seats, grp_ids in self._player_ability_annotations.values():
            for seat in seats:
                by_seat.setdefault(seat, set()).update(grp_ids)
        for seat, grp_ids in self._player_direct_abilities.items():
            if grp_ids:
                by_seat.setdefault(seat, set()).update(grp_ids)
        for seat_id, player in self.players.items():
            player.ability_grp_ids = sorted(by_seat.get(seat_id, ()))

    def _prepare_player_abilities_for_message(self, message: dict) -> bool:
        """Clear or prune tracked player-ability annotations for a GameStateMessage."""
        dirty = False
        if str(message.get("type") or "") == "GameStateType_Full":
            self._player_ability_annotations.clear()
            self._player_direct_abilities.clear()
            dirty = True
        for annotation_id in _ensure_list(message.get("diffDeletedPersistentAnnotationIds", [])):
            ann_id = _coerce_int(annotation_id, 0)
            if ann_id and self._player_ability_annotations.pop(ann_id, None) is not None:
                dirty = True
        return dirty

    def _track_attachments(self, message: dict, persistent_annotations: list) -> None:
        """Follow AnnotationType_Attachment (aura/equipment -> what it is attached to).

        Persistent annotations arrive once and stay until a later diff lists
        their id in ``diffDeletedPersistentAnnotationIds``; a full game state
        message carries the complete set.
        """
        if str(message.get("type") or "") == "GameStateType_Full":
            self._attachments.clear()
        for annotation_id in _ensure_list(message.get("diffDeletedPersistentAnnotationIds", [])):
            self._attachments.pop(_coerce_int(annotation_id, 0), None)
        for annotation in _ensure_dict_list(persistent_annotations):
            types = [str(t) for t in _ensure_list(annotation.get("type", [])) if t is not None]
            if "AnnotationType_Attachment" not in types:
                continue
            annotation_id = _coerce_int(annotation.get("id"), 0)
            source = _coerce_int(annotation.get("affectorId"), 0)
            targets = _ensure_int_list(annotation.get("affectedIds", []))
            if annotation_id and source and targets:
                self._attachments[annotation_id] = (source, targets[0])

    def _room_door_facts_for(self, grp_id: int) -> tuple[bool, list[tuple]]:
        """Whether ``grp_id`` is a Room and the tokens its locked doors promise (#112).

        Cached per grp_id (one card-database read per distinct card). The faces'
        own texts decide — mtgadb has no '---' separator, so the card's text is
        never split on one and an unlocked half is never named locked. Each
        spec: (face name or None, count, power, toughness, keywords, token name).
        """
        cached = self._room_door_facts.get(grp_id)
        if cached is not None:
            return cached
        info: dict[str, Any] = {}
        try:
            from arenamcp import card_lookup

            info = card_lookup.enrich_with_oracle_text(grp_id) or {}
        except Exception as e:  # no database: the type line decides nothing
            logger.debug(f"Room door facts lookup failed for grp_id={grp_id}: {e}")
        specs: list[tuple] = []
        for face in info.get("related_faces") or []:
            specs.extend(
                _door_token_specs(str(face.get("oracle_text") or ""), str(face.get("name") or "") or None)
            )
        if not specs:
            specs.extend(_door_token_specs(str(info.get("oracle_text") or ""), None))
        facts = ("room" in str(info.get("type_line") or "").lower(), specs)
        self._room_door_facts[grp_id] = facts
        return facts

    def _refresh_room_door_facts(self) -> None:
        """Record which battlefield Rooms have already made their door token (#112).

        A locked Room door hides the creature it promises. Once that token has
        appeared — attributed by the token's ``objectSourceGrpId`` (the creating
        card, ledger #185), or by body and type when Arena omits it — the promise
        is spent for good: the record is sticky, so a Demon that later dies does
        not read as an incoming threat again.
        """
        on_battlefield = self.battlefield
        if not on_battlefield:
            return
        tokens = [obj for obj in on_battlefield if obj.object_kind == GameObjectKind.TOKEN]
        for room in on_battlefield:
            # Creatures and lands can't be Rooms; spare them the card-database read.
            if "CardType_Creature" in room.card_types or "CardType_Land" in room.card_types:
                continue
            is_room, specs = self._room_door_facts_for(room.grp_id)
            if not is_room and not any("room" in str(s).lower() for s in room.subtypes):
                continue
            if room.instance_id in self.room_door_token_seen or not specs:
                continue
            for token in tokens:
                if token.controller_seat_id != room.controller_seat_id:
                    continue
                if token.token_source_grp_id == room.grp_id or (
                    token.token_source_grp_id is None and _token_matches_door_spec(token, specs)
                ):
                    self.room_door_token_seen.add(room.instance_id)
                    logger.debug(
                        f"Room {room.instance_id} (grpId={room.grp_id}): door token seen "
                        f"(token {token.instance_id})"
                    )
                    break

    def _battlefield_dicts_locked(self) -> list[dict]:
        """Battlefield objects; an attached aura/equipment also carries ``attached_to_id``."""
        objects = self.battlefield
        on_battlefield = {obj.instance_id for obj in objects}
        attached_to = {
            source: target
            for source, target in self._attachments.values()
            if source in on_battlefield and target in on_battlefield
        }
        result = []
        for obj in objects:
            data = obj.to_dict()
            target = attached_to.get(obj.instance_id)
            if target is not None:
                data["attached_to_id"] = target
            # #112: a Room carries its door state so the threat pass can tell a
            # locked door's promised token from one already on the board or dead.
            facts = self._room_door_facts.get(obj.grp_id)
            if (facts and facts[0]) or any("room" in str(s).lower() for s in obj.subtypes):
                data["is_room"] = True
                data["door_token_seen"] = obj.instance_id in self.room_door_token_seen
            result.append(data)
        return result

    def _untaps_this_step(self, controller_seat_id: int | None, zone_id: int) -> bool:
        """True iff a permanent with this controller and zone untaps in this untap step.

        Only the active player's battlefield permanents untap (CR 502.3).
        """
        if not controller_seat_id or controller_seat_id != self.turn_info.active_player:
            return False
        zone = self.zones.get(zone_id)
        return zone is not None and zone.zone_type == ZoneType.BATTLEFIELD

    def _update_game_object(self, obj_data: dict) -> None:
        """Update or create a game object from message data.

        Args:
            obj_data: Game object dict from GameStateMessage.
        """
        instance_id = obj_data.get("instanceId")
        if instance_id is None:
            return

        existing_obj = self.game_objects.get(instance_id)

        # Helper to get value from update or fallback to existing
        def get_val(key, default):
            if existing_obj:
                # If existing, prefer update if key exists, else existing attr
                # We need to map key string to attr name sometimes
                return obj_data.get(key, default)
                # Wait, this logic is tricky if I want "if key in obj_data".
            return obj_data.get(key, default)

        # Better merge logic:
        # 1. Start with defaults or existing values
        if existing_obj:
            grp_id = existing_obj.grp_id
            zone_id = existing_obj.zone_id
            owner_seat_id = existing_obj.owner_seat_id
            controller_seat_id = existing_obj.controller_seat_id
            visibility = existing_obj.visibility
            viewers = list(existing_obj.viewers)
            power = existing_obj.power
            toughness = existing_obj.toughness
            is_tapped = existing_obj.is_tapped
            card_types = existing_obj.card_types
            super_types = existing_obj.super_types
            subtypes = existing_obj.subtypes
            parent_instance_id = existing_obj.parent_instance_id
            turn_entered_battlefield = existing_obj.turn_entered_battlefield
            entered_via_play_land = existing_obj.entered_via_play_land
            entered_from_cast = existing_obj.entered_from_cast
            is_attacking = existing_obj.is_attacking
            is_blocking = existing_obj.is_blocking
            is_blocked = existing_obj.is_blocked
            attack_target_id = existing_obj.attack_target_id
            summoning_sickness = existing_obj.summoning_sickness
            object_kind = existing_obj.object_kind
            counters = existing_obj.counters.copy()
            keywords = list(existing_obj.keywords)
            native_abilities_incomplete = existing_obj.native_abilities_incomplete
            ability_grp_ids = list(existing_obj.ability_grp_ids)
            damage = existing_obj.damage
            face_down = existing_obj.face_down
            face_down_reason = existing_obj.face_down_reason
            token_source_grp_id = existing_obj.token_source_grp_id
        else:
            grp_id = 0
            zone_id = 0
            owner_seat_id = 0
            controller_seat_id = None
            visibility = None
            viewers = []
            power = None
            toughness = None
            is_tapped = False
            card_types = []
            super_types = None
            subtypes = []
            parent_instance_id = None
            turn_entered_battlefield = -1
            entered_via_play_land = False
            entered_from_cast = None
            is_attacking = False
            is_blocking = False
            is_blocked = None
            attack_target_id = None
            summoning_sickness = False
            object_kind = GameObjectKind.UNKNOWN
            counters = {}
            keywords = []
            native_abilities_incomplete = False
            ability_grp_ids = []
            damage = 0
            face_down = False
            face_down_reason = None
            token_source_grp_id = None

        # 2. Overwrite with present data
        if "grpId" in obj_data:
            grp_id = obj_data["grpId"]
        if "zoneId" in obj_data:
            new_zone_id = obj_data["zoneId"]
            if existing_obj and existing_obj.zone_id != new_zone_id:
                old_zone = self.zones.get(existing_obj.zone_id)
                new_zone = self.zones.get(new_zone_id)
                old_type = getattr(old_zone, "zone_type", getattr(old_zone, "type", None))
                new_type = getattr(new_zone, "zone_type", getattr(new_zone, "type", None))
                if old_type == ZoneType.COMMAND and new_type in (ZoneType.STACK, ZoneType.BATTLEFIELD):
                    cid = grp_id or existing_obj.grp_id
                    if cid:
                        self.commander_casts[cid] = self.commander_casts.get(cid, 0) + 1
                        logger.info(
                            "Commander %s cast from command zone (total: %d)", cid, self.commander_casts[cid]
                        )
            zone_id = new_zone_id
        if "ownerSeatId" in obj_data:
            owner_seat_id = obj_data["ownerSeatId"]
        if "controllerSeatId" in obj_data:
            controller_seat_id = obj_data["controllerSeatId"]
        if "visibility" in obj_data:
            visibility = obj_data["visibility"]
        if visibility == "Visibility_Hidden":
            viewers = []
        elif "viewers" in obj_data:
            viewers = [v for v in _ensure_int_list(obj_data["viewers"]) if v > 0]
        elif "type" in obj_data or (existing_obj is not None and existing_obj.zone_id != zone_id):
            viewers = []  # protobuf omits empty repeated fields; zone transfer clears prior viewers

        if "power" in obj_data:
            p = obj_data["power"]
            # Protobuf omits a scalar's default value: a present empty
            # wrapper is an explicit zero, not a missing stat.
            power = p.get("value", 0) if isinstance(p, dict) else p

        if "toughness" in obj_data:
            t = obj_data["toughness"]
            toughness = t.get("value", 0) if isinstance(t, dict) else t

        if "isTapped" in obj_data:
            is_tapped = obj_data["isTapped"]
            if not is_tapped:
                # MTGA says it is untapped, so nothing is holding it tapped.
                self._untap_prevention.discard(instance_id)
            elif self._in_untap_step and self._untaps_this_step(controller_seat_id or owner_seat_id, zone_id):
                # Still tapped right after ITS OWN untap step: something such as
                # Blossombind stops it untapping, so the next blanket untap skips
                # it. Only the active player's permanents untap, so another
                # player's permanent that is still tapped proves nothing. On
                # 2026-10-06 the opponent's Unflinching Hortimancer, tapped from
                # attacking, was flagged at the start of OUR turn and then kept
                # "tapped" through every later untap step of theirs.
                self._untap_prevention.add(instance_id)
        if "parentId" in obj_data:
            parent_instance_id = obj_data["parentId"]

        if "isAttacking" in obj_data:
            is_attacking = bool(obj_data["isAttacking"])
        if "isBlocking" in obj_data:
            is_blocking = bool(obj_data["isBlocking"])

        # Player.log (protobuf JSON) never carries an "isAttacking" boolean —
        # combat status arrives as the attackState/blockState enums on the
        # GameObjectInfo (re-output/GreProtobuf .../AttackState.cs,
        # BlockState.cs). Without parsing these, is_attacking stayed False on
        # the log-only path (no bridge), so the coach's block-combat analysis
        # never knew which creatures were attacking (issue #420).
        # A full GameObjectInfo ("type" is always present) omits default
        # values, so a missing attackInfo / hasSummoningSickness means none.
        full_info = "type" in obj_data
        # Likewise a missing attackState/blockState is None: 2026-10-19 T9
        # (match 6175f002) the opponent declared Guiding Hydra (gsid 268,
        # AttackState_Declared), withdrew it (gsid 269 re-sent the object
        # without attackState) and attacked with Momo alone, but the Hydra
        # stayed "attacking" here and the block guard counted its 4 damage.
        if "attackState" in obj_data:
            is_attacking = _parse_attack_state(obj_data["attackState"])
        elif full_info and "isAttacking" not in obj_data:
            is_attacking = False
        if "blockState" in obj_data:
            is_blocking = _parse_block_state(obj_data["blockState"])
            is_blocked = _parse_attacker_block_state(obj_data["blockState"])
        elif full_info and "isBlocking" not in obj_data:
            is_blocking = False
            is_blocked = None
        if not is_attacking:
            is_blocked = None
        if "attackInfo" in obj_data:
            attack_info = obj_data["attackInfo"] if isinstance(obj_data["attackInfo"], dict) else {}
            attack_target_id = _coerce_optional_int(attack_info.get("targetId"))
        elif full_info:
            attack_target_id = None
        if "hasSummoningSickness" in obj_data:
            summoning_sickness = bool(obj_data["hasSummoningSickness"])
        elif full_info:
            summoning_sickness = False
        # Marked damage (2026-10-19: "dies to N" for the typed-decision prompt);
        # cleanup resends the object without it.
        if "damage" in obj_data:
            damage = _coerce_int(obj_data["damage"], 0)
        elif full_info:
            damage = 0
        # Face down (ledger #123, 2026-10-19 match 17a32d51: the opponent's Disguise creature
        # came as grpId 3 with isFacedown and was read as the ability "Double strike").
        if "isFacedown" in obj_data:
            face_down = bool(obj_data["isFacedown"])
        elif full_info:
            face_down = False
        if not face_down:
            face_down_reason = None

        if "cardTypes" in obj_data:
            card_types = _coerce_str_list(obj_data["cardTypes"])
        if "superTypes" in obj_data:
            super_types = _coerce_str_list(obj_data["superTypes"])
        elif full_info:
            super_types = []  # protobuf omits an empty repeated field

        if "subtypes" in obj_data:
            subtypes = []
            for st in _ensure_list(obj_data["subtypes"]):
                clean_subtype = st.replace("SubType_", "") if isinstance(st, str) else str(st)
                subtypes.append(clean_subtype)
        elif full_info:
            subtypes = []  # protobuf omits an empty repeated field

        # Parse GRE object kind (Card, Token, Ability, Emblem, MDFC, etc.)
        if "type" in obj_data:
            kind_str = obj_data["type"]
            try:
                object_kind = GameObjectKind(kind_str)
            except ValueError:
                object_kind = GameObjectKind.UNKNOWN
                logger.debug(f"Unknown GameObjectType: {kind_str}")
        # A token names the card that made it (Lagomos's Elemental: 82257); ledger #185.
        if object_kind == GameObjectKind.TOKEN and obj_data.get("objectSourceGrpId"):
            token_source_grp_id = _coerce_int(obj_data["objectSourceGrpId"], 0) or None

        # Parse counters on this object
        if "counters" in obj_data:
            counters = {}
            for counter_data in _ensure_dict_list(obj_data["counters"]):
                ctype = counter_data.get("type", counter_data.get("counterType", "unknown"))
                ccount = _coerce_int(counter_data.get("count", 1), 1)
                counters[ctype] = ccount

        if "loyalty" in obj_data:
            value = obj_data["loyalty"]
            value = value.get("value") if isinstance(value, dict) else value
            if value is not None:
                counters["Loyalty"] = _coerce_int(value, 0)

        # GRE objects list every ability they have now, granted ones included
        # (Medic's Kitesail's flying shows up as grpId 8 on the wearer).
        if "uniqueAbilities" in obj_data or "abilities" in obj_data:
            ability_ids = []
            malformed = any(
                key in obj_data and obj_data[key] is None for key in ("uniqueAbilities", "abilities")
            )
            for entry in _ensure_list(obj_data.get("uniqueAbilities")) + _ensure_list(
                obj_data.get("abilities")
            ):
                raw_id = entry.get("grpId") if isinstance(entry, dict) else entry
                malformed |= type(raw_id) is not int or raw_id <= 0
                ability_ids.append(_coerce_int(raw_id, 0))
            # One entry per ability instance: ward counts each (ward.py). The
            # per-instance list takes precedence even when explicitly empty.
            # A conflicting summary cannot restore a removed keyword.
            instances = _ensure_list(obj_data.get("uniqueAbilities", obj_data.get("abilities")))
            ability_grp_ids = [
                grp
                for entry in instances
                if (grp := _coerce_int(entry.get("grpId") if isinstance(entry, dict) else entry, 0))
            ]
            keywords = ability_keywords(ability_grp_ids)

            # Both lists can be supplied. Keep the existing per-instance list for
            # ward multiplicity, but withhold exact private counts when it loses
            # any advertised identity. A partial update cannot repair a conflict.
            both = "uniqueAbilities" in obj_data and "abilities" in obj_data
            native_abilities_incomplete = (
                malformed
                or not set(ability_ids).issubset(ability_grp_ids)
                or (native_abilities_incomplete and not both)
            )

        game_object = GameObject(
            instance_id=instance_id,
            grp_id=grp_id,
            zone_id=zone_id,
            owner_seat_id=owner_seat_id,
            controller_seat_id=controller_seat_id,
            visibility=visibility,
            viewers=viewers,
            card_types=card_types,
            super_types=super_types,
            subtypes=subtypes,
            power=power,
            toughness=toughness,
            is_tapped=is_tapped,
            parent_instance_id=parent_instance_id,
            turn_entered_battlefield=turn_entered_battlefield,
            entered_via_play_land=entered_via_play_land,
            entered_from_cast=(
                entered_from_cast if existing_obj is not None and existing_obj.zone_id == zone_id else None
            ),
            is_attacking=is_attacking,
            is_blocking=is_blocking,
            is_blocked=is_blocked,
            attack_target_id=attack_target_id,
            summoning_sickness=summoning_sickness,
            object_kind=object_kind,
            counters=counters,
            keywords=keywords,
            native_abilities_incomplete=native_abilities_incomplete,
            ability_grp_ids=ability_grp_ids,
            chosen_player_links=dict(existing_obj.chosen_player_links)
            if existing_obj is not None and existing_obj.zone_id == zone_id
            else {},
            damage=damage,
            damaged_this_turn=(
                False
                if ("damage" in obj_data and damage == 0)
                or (full_info and damage == 0 and getattr(self.turn_info, "step", "") == "Step_Cleanup")
                else (
                    (
                        existing_obj.damaged_this_turn
                        if existing_obj is not None and existing_obj.zone_id == zone_id
                        else False
                    )
                    or damage > 0
                )
            ),
            face_down=face_down,
            face_down_reason=face_down_reason,
            token_source_grp_id=token_source_grp_id,
            # The TokenCreated annotation names the creating ability once; keep it.
            token_creator_ability_grp_id=existing_obj.token_creator_ability_grp_id if existing_obj else None,
            token_creator_id=existing_obj.token_creator_id if existing_obj else None,
            # A spell's targets (TargetSpec) hold while it stays where it is: a diff that
            # re-sends the object does not re-send that persistent annotation (ledger #122).
            targeting=list(existing_obj.targeting)
            if existing_obj is not None and existing_obj.zone_id == zone_id
            else [],
        )

        self.game_objects[instance_id] = game_object
        logger.debug(f"Updated game object {instance_id} (grpId={grp_id})")

        # Track cards when first seen in non-library zones (reveals card identity)
        self._track_played_card(game_object)

    def _track_played_card(self, game_object: GameObject) -> None:
        """Track a card as played/revealed if first seen in non-library zone.

        This records the grp_id (card identity) when a card instance is
        first observed outside of the library, which indicates the card
        has been revealed to both players.

        Args:
            game_object: The game object to potentially track.
        """
        # Skip if already seen this instance
        if game_object.instance_id in self._seen_instances:
            return

        # Skip if grp_id is 0 (unknown/hidden card)
        if game_object.grp_id == 0:
            return

        # Determine zone type for this object
        zone = self.zones.get(game_object.zone_id)
        if zone is None:
            # Zone not yet known; can't determine if revealed
            return

        # Only track cards in non-library zones (where identity is revealed)
        # Library cards are hidden; once they move elsewhere, they're revealed
        non_library_zones = {
            ZoneType.BATTLEFIELD,
            ZoneType.HAND,
            ZoneType.GRAVEYARD,
            ZoneType.EXILE,
            ZoneType.STACK,
            ZoneType.COMMAND,
            ZoneType.REVEALED,
        }

        if zone.zone_type not in non_library_zones:
            return

        # Mark as seen
        self._seen_instances.add(game_object.instance_id)

        # Add to played cards for this owner
        owner = game_object.owner_seat_id
        if owner not in self.played_cards:
            self.played_cards[owner] = []
        self.played_cards[owner].append(game_object.grp_id)
        logger.debug(f"Tracked played card: owner={owner}, grpId={game_object.grp_id}")

    def _update_zone(
        self,
        zone_data: dict,
        *,
        is_full: bool = False,
        source: str | None = None,
        observed_state_id: int | None = None,
        observed_mono: float | None = None,
    ) -> None:
        """Update or create a zone from message data.

        Args:
            zone_data: Zone dict from GameStateMessage.
            is_full: True when processing a ``GameStateType_Full`` frame, where
                an omitted ``objectInstanceIds`` repeated field authoritatively
                represents an empty zone.
        """
        zone_id = zone_data.get("zoneId")
        if zone_id is None:
            return

        existing_zone = self.zones.get(zone_id)

        # Helper to get value from update or preserve existing
        def get_val(key, default, existing_attr=None):
            if key in zone_data:
                return zone_data[key]
            if existing_zone and existing_attr is not None:
                return getattr(existing_zone, existing_attr)
            return default

        # Zone Type
        if "type" in zone_data:
            zone_type_str = zone_data["type"]
            try:
                zone_type = ZoneType(zone_type_str)
            except ValueError:
                zone_type = ZoneType.UNKNOWN
                logger.debug(f"Unknown zone type: {zone_type_str}")
        elif existing_zone:
            zone_type = existing_zone.zone_type
        else:
            zone_type = ZoneType.UNKNOWN

        # Owner Seat ID
        # Note: ownerSeatId can be None in JSON or missing.
        # If explicit null in JSON -> we set to None.
        # If missing -> we preserve existing.
        if "ownerSeatId" in zone_data:
            owner_seat_id = zone_data["ownerSeatId"]
        elif existing_zone:
            owner_seat_id = existing_zone.owner_seat_id
        else:
            owner_seat_id = None

        # Object Instance IDs
        # Critical: If missing, must preserve existing list to avoid wiping zone
        # GRE protobuf may send a single int instead of a list for single-element zones
        if zone_data.get("objectInstanceIds") is not None:
            raw_ids = zone_data["objectInstanceIds"]
            object_instance_ids = _ensure_int_list(raw_ids)
            raw_ids = raw_ids if isinstance(raw_ids, (list, tuple)) else [raw_ids]
            object_ids_known = len(object_instance_ids) == len(raw_ids)
        elif is_full and "objectInstanceIds" not in zone_data:
            # Protobuf3 omits empty repeated fields; in an authoritative full
            # game state frame, an omitted objectInstanceIds list means empty.
            object_instance_ids = []
            object_ids_known = True
        elif existing_zone:
            object_instance_ids = existing_zone.object_instance_ids
            object_ids_known = existing_zone.object_ids_known
        else:
            object_instance_ids = []
            object_ids_known = False

        zone = Zone(
            zone_id=zone_id,
            zone_type=zone_type,
            owner_seat_id=owner_seat_id,
            object_instance_ids=object_instance_ids,
            object_ids_known=object_ids_known,
        )

        self.zones[zone_id] = zone
        logger.debug(f"Updated zone {zone_id} ({zone_type.name})")

        existing_meta = self._zone_provenance_meta.get(zone_id) or {}
        explicit_membership = is_full or zone_data.get("objectInstanceIds") is not None
        eff_source = source or ("gre_full" if is_full else "gre_diff")
        eff_gsid = (
            observed_state_id
            if isinstance(observed_state_id, int) and observed_state_id > 0
            else (
                self.log_game_state_id
                if getattr(self, "log_game_state_id", 0) > 0
                else existing_meta.get("observed_state_id")
            )
        )
        eff_mono = observed_mono if observed_mono is not None else time.monotonic()
        # A metadata-only diff carries forward membership. It does not give
        # that prior observation a fresh state ID, source or timestamp.
        if explicit_membership or not existing_meta:
            self._zone_provenance_meta[zone_id] = {
                "source": eff_source,
                "observed_state_id": eff_gsid,
                "observed_mono": eff_mono,
                "inferred": not bool(object_ids_known),
            }

        if zone_type == ZoneType.HAND and object_ids_known and owner_seat_id == self.local_seat_id:
            self._hand_invalidated_by_summary = False
        elif zone_type == ZoneType.BATTLEFIELD and object_ids_known and explicit_membership:
            self._battlefield_invalidated_by_summary = False
        elif zone_type == ZoneType.STACK and object_ids_known and explicit_membership:
            self._stack_invalidated_by_summary = False
        elif zone_type == ZoneType.GRAVEYARD and object_ids_known and explicit_membership:
            self._graveyard_invalidated_by_summary = False
        elif zone_type == ZoneType.EXILE and object_ids_known and explicit_membership:
            self._exile_invalidated_by_summary = False
        elif zone_type == ZoneType.LIBRARY and object_ids_known and explicit_membership:
            self._library_invalidated_by_summary = False

        # Track stack update time for delay-tolerant clearing
        if zone_type == ZoneType.STACK and object_instance_ids:
            self._last_stack_update_time = time.time()

        # Track battlefield entry for summoning sickness
        if zone_type == ZoneType.BATTLEFIELD:
            current_turn = self.turn_info.turn_number
            for instance_id in object_instance_ids:
                obj = self.game_objects.get(instance_id)
                if obj and obj.turn_entered_battlefield == -1:
                    obj.turn_entered_battlefield = current_turn
                    logger.debug(f"Object {instance_id} entered battlefield on turn {current_turn}")

        # Infer local player from hand visibility
        # Only infer if hand zone has cards with known grp_ids (not 0)
        # Opponent's hand has instance_ids but grp_id=0 (hidden cards)
        # NEVER override a manually set seat
        if zone_type == ZoneType.HAND and owner_seat_id is not None and object_instance_ids:
            if self.local_seat_id is None and not self._seat_manually_set:
                # Check if any card in this zone has a visible grp_id
                has_visible_card = False
                for instance_id in object_instance_ids:
                    obj = self.game_objects.get(instance_id)
                    if obj and obj.grp_id != 0:
                        has_visible_card = True
                        break

                if has_visible_card:
                    # Route through set_local_seat_id (source=1 = Inferred) rather than
                    # a direct assignment so _seat_source stays consistent with
                    # local_seat_id and a later System(2)/User(3) signal can still
                    # override. The guard above already restricts this to the
                    # seat-unset, non-user-set case, matching the sibling inference path.
                    logger.info(
                        f"Inferring local player as seat {owner_seat_id} from hand zone with visible grp_ids"
                    )
                    self.set_local_seat_id(owner_seat_id, source=1)

    def _reconcile_terminal_life(self, players: list[dict], annotations) -> list[dict]:
        """Recover omitted terminal totals only from fresh signed life evidence.

        Ordinary sparse updates and concessions at positive life keep their total.
        Explicit lifeTotal wins; damage annotations are not also counted as loss.
        """
        deltas: dict[int, int] = {}
        seen = self._terminal_life_annotation_ids
        for ann in _ensure_dict_list(annotations):
            if "AnnotationType_ModifiedLife" not in _ensure_list(ann.get("type", [])):
                continue
            ann_id = ann.get("id")
            if type(ann_id) is not int or ann_id in seen:
                continue
            seen.add(ann_id)
            for detail in _ensure_dict_list(ann.get("details", [])):
                values = detail.get("valueInt32")
                if (
                    detail.get("key") != "life"
                    or not isinstance(values, list)
                    or len(values) != 1
                    or type(values[0]) is not int
                ):
                    continue
                for seat in _ensure_int_list(ann.get("affectedIds", [])):
                    deltas[seat] = deltas.get(seat, 0) + values[0]
        result = []
        for data in players:
            seat = data.get("seatId") or data.get("systemSeatNumber")
            old = self.players.get(seat)
            if (
                "lifeTotal" not in data
                and old is not None
                and data.get("status") in {"PlayerStatus_PendingLoss", "PlayerStatus_Lost"}
                and seat in deltas
                and deltas[seat] < 0
                and old.life_total + deltas[seat] <= 0
            ):
                data = {**data, "lifeTotal": old.life_total + deltas[seat]}
            result.append(data)
        return result

    def _update_player(self, player_data: dict) -> None:
        """Update or create a player from message data.

        Handles incremental updates by preserving existing values when
        fields are not present in the update message.

        Args:
            player_data: Player dict from GameStateMessage.
        """
        seat_id = player_data.get("seatId") or player_data.get("systemSeatNumber")
        if seat_id is None:
            return

        # Get existing player to preserve values not in this update
        existing = self.players.get(seat_id)

        # Only update life_total if explicitly provided in the message
        # This fixes the bug where diff messages without lifeTotal would reset to 20
        if "lifeTotal" in player_data:
            life_total = player_data["lifeTotal"]
        elif existing:
            life_total = existing.life_total
        else:
            life_total = 20  # Default for new players

        # Same for lands_played - preserve if not in update
        if "landsPlayedThisTurn" in player_data:
            lands_played = player_data["landsPlayedThisTurn"]
        elif existing:
            lands_played = existing.lands_played
        else:
            lands_played = 0

        # FALLBACK: Arena doesn't always track landsPlayedThisTurn correctly.
        # Infer by counting lands that entered battlefield this turn via the
        # play-land action. Ramp-spell lands (entered_via_play_land=False)
        # are deliberately excluded — counting them as "played" makes the
        # land-drop preflight refuse to play the actual land for the turn.
        if lands_played == 0 and self.turn_info.turn_number > 0:
            current_turn = self.turn_info.turn_number
            inferred_lands = 0
            for obj in self.battlefield:
                if (
                    obj.owner_seat_id == seat_id
                    and obj.controller_seat_id == seat_id
                    and self._is_land_object(obj)
                    and obj.turn_entered_battlefield == current_turn
                    and obj.entered_via_play_land
                ):
                    inferred_lands += 1
                    logger.debug(
                        f"Inferred land: grp_id={obj.grp_id} entered turn {current_turn} for seat {seat_id}"
                    )

            if inferred_lands > 0:
                lands_played = inferred_lands
                logger.info(f"Inferred lands_played={lands_played} for seat {seat_id} (Arena reported 0)")

        # Extract mana pool if present, otherwise preserve existing
        # GRE uses "color" field with values like "ManaColor_Green" → map to WUBRG/C
        if "manaPool" in player_data:
            mana_pool = {}
            for mana_data in _ensure_dict_list(player_data["manaPool"]):
                raw_color = mana_data.get("color", mana_data.get("type", ""))
                mana_type = _MANA_COLOR_MAP.get(raw_color, raw_color or "unknown")
                mana_count = _coerce_int(mana_data.get("count", 0), 0)
                mana_pool[mana_type] = mana_pool.get(mana_type, 0) + mana_count
        elif existing:
            mana_pool = existing.mana_pool
        else:
            mana_pool = {}

        if "teamId" in player_data:
            team_id = player_data["teamId"]
        elif existing:
            team_id = existing.team_id
        else:
            team_id = None

        if "status" in player_data:
            status = player_data["status"]
        elif existing:
            status = existing.status
        else:
            status = ""

        if "controllerSeatId" in player_data:
            controller_seat_id = _coerce_optional_int(player_data["controllerSeatId"])
        elif existing:
            controller_seat_id = existing.controller_seat_id
        else:
            controller_seat_id = None

        if "mulliganCount" in player_data:
            parsed_mull = _coerce_optional_int(player_data["mulliganCount"])
            mulligan_count = (
                max(0, parsed_mull)
                if parsed_mull is not None
                else (existing.mulligan_count if existing else None)
            )
        elif existing:
            mulligan_count = existing.mulligan_count
        else:
            mulligan_count = None

        player = Player(
            seat_id=seat_id,
            life_total=life_total,
            lands_played=lands_played,
            mana_pool=mana_pool,
            team_id=team_id,
            status=status,
            controller_seat_id=controller_seat_id,
            life_gained_this_turn=existing.life_gained_this_turn if existing else 0,
            life_gained_this_game=existing.life_gained_this_game if existing else 0,
            counters=dict(existing.counters) if existing else {},
            has_enduring_story=existing.has_enduring_story if existing else None,
            ability_grp_ids=list(existing.ability_grp_ids) if existing else [],
            mulligan_count=mulligan_count,
        )

        self.players[seat_id] = player
        logger.debug(f"Updated player {seat_id} (life={life_total}, lands={lands_played})")

    def _is_land_object(self, obj: GameObject) -> bool:
        """Check if a game object is a land, with fallback for missing card_types.

        Arena diff messages may create new instances without cardTypes.
        Falls back to checking other objects with the same grp_id.
        """
        if obj.card_types:
            return any("Land" in ct for ct in obj.card_types)
        # Fallback: check if another instance with the same grp_id has land card_types
        if obj.grp_id:
            for other in self.game_objects.values():
                if other.grp_id == obj.grp_id and other.card_types:
                    return any("Land" in ct for ct in other.card_types)
        return False

    def _infer_lands_played(self) -> None:
        """Infer lands_played for all players by counting lands that entered this turn.

        Arena doesn't always include player data in diff messages, so
        lands_played can stay at 0 even after a land enters the battlefield.
        This runs after every game state message to correct that.

        Only counts lands that came in via the "play land" action
        (entered_via_play_land=True). Lands put onto the battlefield by ramp
        spells like Rampant Growth must NOT count — otherwise the planner
        thinks the land drop is already used and refuses to play the actual
        land for the turn.
        """
        if self.turn_info.turn_number <= 0:
            return

        current_turn = self.turn_info.turn_number
        for seat_id, player in self.players.items():
            if player.lands_played > 0:
                continue  # Already tracked (from Arena data or previous inference)

            inferred_lands = 0
            for obj in self.battlefield:
                if (
                    obj.owner_seat_id == seat_id
                    and obj.controller_seat_id == seat_id
                    and self._is_land_object(obj)
                    and obj.turn_entered_battlefield == current_turn
                    and obj.entered_via_play_land
                ):
                    inferred_lands += 1

            if inferred_lands > 0:
                player.lands_played = inferred_lands
                logger.info(f"Inferred lands_played={inferred_lands} for seat {seat_id} (post-message)")

    def _add_event(self, event: dict) -> None:
        """Add a game event to the recent_events ring buffer.

        Args:
            event: Event dict with at minimum a 'type' key.
        """
        event["turn"] = self.turn_info.turn_number
        event["phase"] = self.turn_info.phase
        journal_event(self, event)
        self.recent_events.append(event)
        while len(self.recent_events) > self._max_recent_events:
            cur_turn = self.turn_info.turn_number
            drop_idx = 0
            if (
                len(self.recent_events) >= 2
                and self.recent_events[0].get("turn") != cur_turn
                and self.recent_events[1].get("turn") == cur_turn
            ):
                drop_idx = next(
                    (
                        i
                        for i in range(1, len(self.recent_events) - 1)
                        if self.recent_events[i].get("type") != "life_changed"
                    ),
                    # Only life changes after the marker: drop the marker itself, so "lost life
                    # this turn" reads as unknown rather than losing a life change (review 2026-10-20).
                    0,
                )
            self.recent_events.pop(drop_idx)

    def _record_raw_gre_message(
        self,
        msg: dict[str, Any],
        *,
        seat_hint: int | None = None,
        message_index: int | None = None,
    ) -> None:
        """Retain a bounded, sanitized raw GRE message history for debugging/prompts."""
        msg_type = str(msg.get("type", ""))
        payload = {k: v for k, v in msg.items() if k != "type"}
        bounded_payload, payload_truncated = _bounded_gre_copy(payload)
        self._raw_gre_sequence += 1

        entry: dict[str, Any] = {
            "seq": self._raw_gre_sequence,
            "type": msg_type,
            "turn": self.turn_info.turn_number,
            "phase": self.turn_info.phase,
            "payload": bounded_payload,
        }
        if seat_hint is not None:
            entry["seat_id"] = seat_hint
        if message_index is not None:
            entry["message_index"] = message_index
        if payload_truncated:
            entry["payload_truncated"] = True

        self.raw_gre_events.append(entry)
        if len(self.raw_gre_events) > self._max_raw_gre_events:
            self.raw_gre_events.pop(0)

    def opponent_emotes_since(self, seq: int) -> tuple[list[dict], int]:
        with self._state_lock:
            return [dict(e) for e in self._opponent_emotes if e["seq"] > seq], self._emote_seq

    def _record_ui_message_event(self, msg: dict[str, Any], received_at: float | None = None) -> bool:
        """Capture a summarized recent-event entry for GRE UI messages when useful."""
        ui_payload = msg.get("uiMessage", {})
        if not isinstance(ui_payload, dict):
            ui_payload = {}

        # In incoming GRE UI messages systemSeatIds identifies the recipient;
        # uiMessage.seatIds identifies the sending opponent (verified in replays).
        chat = ui_payload.get("onChat")
        if (
            isinstance(chat, dict)
            and msg.get("systemSeatIds") == [self.local_seat_id]
            and self.local_seat_id in (1, 2)
            and ui_payload.get("seatIds") == [3 - self.local_seat_id]
            and chat.get("text") in ("Phrase_Basic_Hello", "Phrase_Basic_Nice")
        ):
            self._emote_seq += 1
            self._opponent_emotes.append(
                {
                    "seq": self._emote_seq,
                    "text": chat["text"],
                    "match_id": self.match_id,
                    "game_number": self.game_number,
                    "received_at": received_at,
                }
            )

        texts = _collect_text_fragments(ui_payload)
        kind = _detect_ui_message_kind(ui_payload)

        if kind == "hover" and not texts:
            return False
        if not texts and not kind:
            return False

        event: dict[str, Any] = {"type": "ui_message"}
        if kind:
            event["ui_kind"] = kind
        if texts:
            event["text"] = texts[0]
            if len(texts) > 1:
                event["texts"] = texts[:5]

        self._add_event(event)
        return True

    def _resolve_card_name(self, grp_id: int) -> str:
        """Resolve a grp_id to a card name, using in-memory pre-warmed cache first."""
        if not grp_id:
            return "Unknown"
        grp_id = int(grp_id)
        if grp_id == 3:  # Arena's face-down card (ledger #123)
            return "Face-down 2/2"
        cached = self._card_name_cache.get(grp_id)
        if cached:
            return cached
        try:
            from arenamcp import card_lookup

            info = card_lookup.get_card_info(grp_id)
            name = info.get("name", f"Card#{grp_id}")
            if name and not name.startswith("Card#") and not is_unknown_card_name(name):
                self._card_name_cache[grp_id] = name
            return name
        except Exception as e:
            logger.debug(f"Card name resolution failed for grp_id={grp_id}: {e}")
            return f"Card#{grp_id}"

    def _resolve_object_display_name(self, obj: "GameObject") -> str:
        """Name a game object for prompts, following abilities to their source.

        An ability is its own GameObject whose ``grp_id`` is the *ability* id,
        not a card id — no card DB can resolve it, so it rendered as
        "Card#136588" and the model then invented properties for the
        nonexistent card (issue #407's leaked grpIds; "Pay costs for
        Card#136588" in issue #483). The parent permanent is the thing the
        player actually recognises, so name it after that. A face-down object
        is named as one (ledger #123), never after its grp id.
        """
        if obj.object_kind != GameObjectKind.ABILITY and (obj.face_down or obj.grp_id == 3):
            try:
                from arenamcp import card_lookup

                return str(card_lookup.face_down_info(obj.to_dict())["name"])
            except Exception as e:
                logger.debug(f"face-down name failed for {obj.instance_id}: {e}")
                return "Face-down 2/2"
        name = self._resolve_card_name(obj.grp_id)
        if obj.object_kind == GameObjectKind.ABILITY:
            name = f"Ability (ID: {obj.grp_id})"
        elif not name.startswith("Card#") and not is_unknown_card_name(name):
            return name
        parent_id = getattr(obj, "parent_instance_id", None)
        if parent_id is None:
            return name
        parent = self.game_objects.get(int(parent_id))
        if parent is None or parent.grp_id == obj.grp_id:
            return name
        parent_name = self._resolve_card_name(parent.grp_id)
        if parent_name.startswith("Card#") or is_unknown_card_name(parent_name):
            return name
        return f"{parent_name}'s ability"

    def prewarm_card_cache(self, grp_ids: list[int]) -> int:
        """Pre-warm grp_id -> card name cache during match loading or state updates.

        Batch-queries the SQLite MTGA card database for all GrpIds in deck/sideboard/game
        and stores them in `self._card_name_cache`, ensuring zero resolution latency
        during turn triggers and decision prompts.

        Args:
            grp_ids: List of GrpIds to pre-warm.

        Returns:
            Number of card names successfully added to cache.
        """
        if not grp_ids:
            return 0

        clean_ids = list(set(int(g) for g in grp_ids if g))
        if not clean_ids:
            return 0

        missing_ids = [g for g in clean_ids if g not in self._card_name_cache]
        if not missing_ids:
            return 0

        count = 0
        try:
            from arenamcp.card_db import get_card_database

            card_db = get_card_database()
            card_db.prewarm_cards(missing_ids)

            for gid in missing_ids:
                if gid in self._card_name_cache:
                    continue
                info = card_db.get_card_by_arena_id(gid)
                if info and info.name:
                    self._card_name_cache[gid] = info.name
                    count += 1

            unresolved = [g for g in missing_ids if g not in self._card_name_cache]
            if unresolved:
                # Never do bridge round-trips here: this runs on the parser
                # thread under _state_lock. Queue the ids for the bridge poll
                # loop to resolve opportunistically (resolve_pending_dynamic_cards).
                try:
                    from arenamcp import dynamic_cards

                    for gid in unresolved:
                        dynamic_cards.note_unresolved(gid)
                except Exception as e:
                    logger.debug(f"Queueing unresolved grp_ids during prewarm failed: {e}")
        except Exception as e:
            logger.warning(f"Error pre-warming card cache in GameState: {e}")

        return count

    def _update_turn_info(self, turn_data: dict) -> None:
        """Update turn info from message data.

        Args:
            turn_data: TurnInfo dict from GameStateMessage.
        """
        prev_turn = self.turn_info.turn_number
        prev_active = self.turn_info.active_player
        prev_priority = self.turn_info.priority_player
        prev_phase = self.turn_info.phase
        prev_step = self.turn_info.step

        new_turn = turn_data.get("turnNumber", prev_turn)

        # Detect new game: turn number resets to 1 or decreases significantly
        if prev_turn > 3 and new_turn <= 1:
            logger.info(
                f"New game detected (turn {prev_turn} -> {new_turn}) - Performing Search & Destroy on old state."
            )

            # FULL RESET of all zones, objects, players
            self.reset()

            # reset() makes turn_number 0, which is fine as we overwrite it below

        # Check if active player is explicitly in the update
        explicit_active = "activePlayer" in turn_data

        if new_turn != prev_turn:
            # Turn changed
            if explicit_active:
                new_active = turn_data["activePlayer"]
            else:
                # Turn changed without explicit activePlayer in this diff.
                # In a 2-player game, turns normally alternate between seats.
                # Infer the new active player by swapping to the other seat.
                # This is correct for normal turns and only wrong for Extra Turns
                # (which are rare and will be corrected by the next diff that
                # includes activePlayer).  Previously we set active_player=0
                # which guaranteed wrong "whose turn" advice until a follow-up
                # diff arrived — often too late, causing the coach to think it
                # was always the opponent's turn.
                other_seat = (
                    self.opponent_seat_id if prev_active == self.local_seat_id else self.local_seat_id
                )
                if other_seat is not None and prev_active != 0:
                    new_active = other_seat
                    logger.info(
                        f"Turn change ({prev_turn}->{new_turn}) without activePlayer. Inferred active_player={new_active} (alternating from {prev_active})."
                    )
                elif prev_active != 0:
                    # Can't determine other seat but have a valid previous value — keep it
                    new_active = prev_active
                    logger.warning(
                        f"Turn change ({prev_turn}->{new_turn}) without activePlayer. Keeping previous active_player={prev_active} (opponent seat unknown)."
                    )
                else:
                    # Previous was already 0 (unknown) — nothing to alternate from.
                    # Guess local player (turn 1 is usually the play-first player,
                    # but any value > 0 is better than 0).
                    new_active = self.local_seat_id or 0
                    logger.warning(
                        f"Turn change ({prev_turn}->{new_turn}) without activePlayer. Previous was 0, guessing local_seat={new_active}."
                    )
        else:
            # Turn didn't change, use update or keep existing
            new_active = turn_data.get("activePlayer", prev_active)

        # Clear stale pending combat steps when turn or active player changes
        # Must check BEFORE updating turn_info
        if (new_turn != prev_turn or new_active != prev_active) and self._pending_combat_steps:
            logger.debug(
                f"Clearing {len(self._pending_combat_steps)} stale pending combat steps (turn/active changed)"
            )
            self._pending_combat_steps.clear()

        # UNTAP STEP: When turn changes, untap all permanents controlled by the new active player.
        # Player.log omits isTapped when it is false, so without this an untap is invisible.
        # Keep tapped only what the GRE showed will not untap:
        # - a stun counter it put on the permanent (one is removed instead, CR 122.1d), or
        # - _untap_prevention: the permanent was still tapped right after its own previous
        #   untap step (Blossombind-style "doesn't untap" effects).
        # After blanket untap, _in_untap_step is set so that object diffs and annotations in
        # this same message can correct it (TappedUntappedPermanent is the GRE's own record).
        if new_turn != prev_turn and new_active != 0:
            self._in_untap_step = True
            # Clean up _untap_prevention: remove instance_ids no longer on battlefield
            battlefield_ids = set()
            for obj in self.game_objects.values():
                zone = self.zones.get(obj.zone_id)
                if zone and zone.zone_type == ZoneType.BATTLEFIELD:
                    battlefield_ids.add(obj.instance_id)
            self._untap_prevention &= battlefield_ids

            untapped_count = 0
            kept_tapped: list[str] = []
            for obj in self.game_objects.values():
                controller = obj.controller_seat_id if obj.controller_seat_id else obj.owner_seat_id
                if controller == new_active:
                    # Summoning sickness ends as its controller's turn begins.
                    obj.summoning_sickness = False
                if controller == new_active and obj.is_tapped:
                    zone = self.zones.get(obj.zone_id)
                    if zone and zone.zone_type == ZoneType.BATTLEFIELD:
                        if _has_stun_counter(obj):
                            kept_tapped.append(f"{obj.instance_id} stun counter")
                        elif obj.instance_id in self._untap_prevention:
                            kept_tapped.append(f"{obj.instance_id} untap prevention")
                        else:
                            obj.is_tapped = False
                            untapped_count += 1
            if untapped_count > 0 or kept_tapped:
                msg = f"Untap step: untapped {untapped_count} permanents for seat {new_active}"
                if kept_tapped:
                    msg += f" (kept {len(kept_tapped)} tapped: {', '.join(kept_tapped)})"
                logger.info(msg)

        # Reset lands_played to 0 for all players when the turn changes.
        # GRE diff messages often omit landsPlayedThisTurn, so _update_player
        # falls back to existing.lands_played — carrying over the stale value
        # from the previous turn. Resetting here ensures a clean slate.
        if new_turn != prev_turn:
            for player in self.players.values():
                player.lands_played = 0
                player.life_gained_this_turn = 0
            for obj in self.game_objects.values():
                obj.is_attacking = False
                obj.is_blocking = False
                obj.is_blocked = None
                obj.damage = 0
                obj.damaged_this_turn = False

        turn_changed = new_turn != prev_turn
        new_priority = turn_data.get("priorityPlayer", prev_priority)
        self.turn_info.turn_number = new_turn
        self.turn_info.active_player = new_active
        self.turn_info.priority_player = new_priority
        self.turn_info.decision_player = _coerce_int(
            turn_data.get("decisionPlayer", self.turn_info.decision_player), 0
        )
        if turn_changed:
            # Clear stale stack entries on turn change (forced — stack is always
            # empty at turn boundaries in Magic).
            self._clear_stale_stack(force=True)
            # Turn changed, reset phase/step if not provided (prevent stale phase leakage)
            if "phase" in turn_data:
                new_phase = turn_data["phase"]
            else:
                new_phase = "Phase_Beginning"
                logger.debug(
                    f"Turn change ({prev_turn}->{new_turn}) without phase. Resetting to Phase_Beginning."
                )

            new_step = turn_data.get("step", "Step_Untap")
        else:
            # Same turn, preserve existing if missing
            new_phase = turn_data.get("phase", prev_phase)
            new_step = turn_data.get("step", prev_step)

        # Safety: auto-clear mulligan decision once the game has started (turn >= 1)
        # SubmitDeckResp is client→server so it never reaches the GRE handler;
        # this auto-clear is the primary mechanism for clearing mulligans.
        if self.pending_decision in ("Mulligan", "Mulligan Bottom") and new_turn >= 1:
            logger.info(f"Auto-clearing Mulligan decision (game started, turn {new_turn})")
            self.pending_decision = None
            self.decision_seat_id = None
            self.decision_context = None
            self.decision_timestamp = 0

        # Detect phase change within same turn (or handled by reset above)
        if new_phase != prev_phase:
            logger.debug(f"Phase change: {prev_phase} -> {new_phase}")
            # Clear stale stack on phase transitions to Main phases.
            # The stack must be empty before any phase change in Magic.
            # Main phases are when advice matters most (cast spells, play lands).
            # Use grace period: if the stack was just updated, defer clearing
            # to avoid discarding real entries from delayed log writes.
            if "Main" in new_phase:
                self._clear_stale_stack(force=False)
            # If step is not explicitly in the update AND we didn't just reset it above,
            # we should clear it to avoid stale steps (e.g. Step_Draw in Phase_Main1)
            # But if we just set it to Untap above, keep it.
            if "step" not in turn_data and new_turn == prev_turn:
                new_step = ""
                logger.debug("Resetting step due to phase change")

        # Track combat steps as they happen (for event-driven triggers)
        if "Combat" in new_phase and new_step != prev_step:
            if "DeclareAttack" in new_step or "DeclareBlock" in new_step:
                # Store step with active player info for trigger generation
                self._pending_combat_steps.append(
                    {"step": new_step, "active_player": self.turn_info.active_player, "turn": new_turn}
                )
                self._last_combat_step_time = time.time()
                logger.info(f"Queued combat step: {new_step} (active_player={self.turn_info.active_player})")

        turn_window_changed = any(
            (
                new_turn != prev_turn,
                new_active != prev_active,
                new_priority != prev_priority,
                new_phase != prev_phase,
                new_step != prev_step,
            )
        )
        if turn_window_changed:
            self._clear_action_window(
                reason=(
                    f"window change to turn={new_turn} active={new_active} "
                    f"priority={new_priority} phase={new_phase} step={new_step or '-'}"
                )
            )

        self.turn_info.phase = new_phase
        self.turn_info.step = new_step
        logger.debug(
            f"Updated turn info: turn {self.turn_info.turn_number}, phase {self.turn_info.phase}, step {self.turn_info.step}"
        )


def _note_gre_timers(
    game_state: GameState,
    timers: Any,
    received_at: float,
    *,
    seat: int | None = None,
    players: Any = None,
) -> None:
    """Merge GRE timer reports into ``timer_state``, one entry per seat (decision_clock.seat_entry).

    A GameStateMessage reports only the timers that changed (its ``players``
    say whose they are); a TimerStateMessage (``seat``) reports all of one
    seat's. Each timer keeps the time and turn of its last report. An Arena
    timeout for the seat this turn (``timed_out_turn``) survives later
    readings of the same turn.
    """
    from arenamcp.decision_clock import seat_entry

    seats = game_state.gre_timer_seats
    for player in players if isinstance(players, list) else []:
        if not isinstance(player, dict):
            continue
        owner = _coerce_int(player.get("systemSeatNumber"), 0)
        for timer_id in player.get("timerIds") or []:
            if owner and _coerce_int(timer_id, 0):
                seats[_coerce_int(timer_id, 0)] = owner

    def owner_of(timer_id: int) -> int:
        # Arena numbers seat 1's timers 1-6 and seat 2's 7-12 (every match in
        # the 2026-10-19 logs); used only until a message names the seat.
        return seats.get(timer_id) or ((timer_id - 1) // 6 + 1 if timer_id <= 12 else 0)

    touched: set[int] = set()
    turn = game_state.turn_info.turn_number
    for timer in _ensure_dict_list(timers):
        timer_id = _coerce_int(timer.get("timerId"), 0)
        if not timer_id or "durationSec" not in timer:
            continue
        if seat:
            seats[timer_id] = seat
        owner = owner_of(timer_id)
        if not owner:
            continue
        game_state.gre_timers[timer_id] = (dict(timer), float(received_at), turn)
        touched.add(owner)
    if not touched:
        return
    # Every seat's entry is re-read as of this message: a timer that stopped
    # would have been reported stopped in it, so a running one still runs
    # (11:13:04 the cancel's GameStateMessage carried only the opponent's
    # timers while ours ran on through the loop).
    for owner in {owner_of(timer_id) for timer_id in game_state.gre_timers} - {0}:
        reports = [
            report for timer_id, report in game_state.gre_timers.items() if owner_of(timer_id) == owner
        ]
        entry = seat_entry(reports, received_at)
        entry["turn"] = turn
        previous = (game_state.timer_state or {}).get(owner) or {}
        if turn and previous.get("timed_out_turn") == turn:
            entry["timed_out_turn"] = turn
        game_state.timer_state = {**(game_state.timer_state or {}), owner: entry}


_LIBRARY_SEARCH_SUMMARY_MSG_TYPES = frozenset(
    {
        "GREMessageType_SearchReq",
        "GREMessageType_SearchFromGroupsReq",
    }
)
_LIBRARY_SEARCH_SUMMARY_RAW_TYPES = frozenset(
    {
        "SearchReq",
        "SearchFromGroupsReq",
    }
)
_STATE_ONLY_SUMMARY_RAW_TYPES = frozenset(
    {
        "GameStateMessage",
        "QueuedGameStateMessage",
    }
)


def _is_library_only_summary_message(msg: dict) -> bool:
    """Return True when a summarized GRE message only reflects a library search.

    Arena summarizes GreToClientEvents whose GameStateMessage exceeds 50 objects
    (every 50+ card library SearchReq on a fetchland or tutor). Such events do
    not alter hand membership, so they must not invalidate HAND object_ids_known.
    """
    msg_type = str(msg.get("type") or "")
    raw_types = msg.get("summarized_types")
    normalized_types: list[str] = []
    if isinstance(raw_types, (list, tuple)):
        normalized_types = [
            str(t).removeprefix("GREMessageType_") for t in raw_types if isinstance(t, str) and t
        ]
    if msg_type in _LIBRARY_SEARCH_SUMMARY_MSG_TYPES:
        if not normalized_types:
            return True
        allowed = _LIBRARY_SEARCH_SUMMARY_RAW_TYPES | _STATE_ONLY_SUMMARY_RAW_TYPES
        return all(t in allowed for t in normalized_types)
    if msg_type == "GREMessageType_Summarized" and normalized_types:
        has_search = any(t in _LIBRARY_SEARCH_SUMMARY_RAW_TYPES for t in normalized_types)
        allowed = _LIBRARY_SEARCH_SUMMARY_RAW_TYPES | _STATE_ONLY_SUMMARY_RAW_TYPES
        return has_search and all(t in allowed for t in normalized_types)
    return False


def create_game_state_handler(game_state: GameState) -> Callable[[dict], None]:
    """Create an event handler that updates a GameState from GreToClientEvent.

    The handler extracts GameStateMessage from GreToClientEvent payloads
    and updates the provided GameState object.

    Args:
        game_state: The GameState instance to update.

    Returns:
        A handler function suitable for LogParser.register_handler().

    Example:
        game_state = GameState()
        handler = create_game_state_handler(game_state)
        parser.register_handler('GreToClientEvent', handler)
    """

    def handler(payload: Any) -> None:
        if not isinstance(payload, dict):
            if hasattr(payload, "to_dict") and callable(getattr(payload, "to_dict", None)):
                payload = payload.to_dict()
            elif isinstance(payload, GameState):
                return
            else:
                return
        # GreToClientEvent contains greToClientMessages array
        gre_event = payload.get("greToClientEvent", {})
        if not isinstance(gre_event, dict):
            gre_event = {}
        messages = _ensure_list(
            gre_event.get("greToClientMessages") or payload.get("greToClientMessages", [])
        )
        snapshot_dirty = False

        def apply_game_state_update(msg_payload: dict) -> None:
            """Apply a state diff/full update and defer publication until batch end."""
            nonlocal snapshot_dirty
            game_state._apply_message_locked(msg_payload)
            snapshot_dirty = True

        with game_state._state_lock:
            for idx, msg in enumerate(messages):
                if not isinstance(msg, dict):
                    continue
                if msg.get("_summarized"):
                    # Arena summarized this event in Player.log; the state ids
                    # it carried will never arrive in detail.
                    summary_now = time.monotonic()
                    game_state.log_summarized_at_gsid = int(getattr(game_state, "log_game_state_id", 0) or 0)
                    game_state._last_state_source = "gre_summarized"
                    game_state._last_state_observed_mono = summary_now
                    game_state._draw_inventory = None
                    if _is_library_only_summary_message(msg):
                        game_state._library_invalidated_by_summary = True
                        for z in game_state.zones.values():
                            if z.zone_type == ZoneType.LIBRARY:
                                zmeta = game_state._zone_provenance_meta.setdefault(z.zone_id, {})
                                zmeta["source"] = "gre_summarized"
                                zmeta["observed_mono"] = summary_now
                    else:
                        # Missing GRE details may contain draws/discards/zone changes.
                        # Keep known objects, but don't call their subset the whole hand.
                        for zone in game_state.zones.values():
                            if zone.zone_type == ZoneType.HAND:
                                zone.object_ids_known = False
                            if zone.zone_type in (
                                ZoneType.HAND,
                                ZoneType.BATTLEFIELD,
                                ZoneType.STACK,
                                ZoneType.GRAVEYARD,
                                ZoneType.EXILE,
                                ZoneType.LIBRARY,
                            ):
                                zmeta = game_state._zone_provenance_meta.setdefault(zone.zone_id, {})
                                zmeta["source"] = "gre_summarized"
                                zmeta["observed_mono"] = summary_now
                        game_state._hand_invalidated_by_summary = True
                        game_state._battlefield_invalidated_by_summary = True
                        game_state._stack_invalidated_by_summary = True
                        game_state._graveyard_invalidated_by_summary = True
                        game_state._exile_invalidated_by_summary = True
                        game_state._library_invalidated_by_summary = True
                    snapshot_dirty = True
                msg_type = msg.get("type", "")
                seat_hint = _coerce_optional_int(msg.get("systemSeatId"))
                if seat_hint is None:
                    system_seat_ids = _ensure_int_list(msg.get("systemSeatIds", []))
                    if len(system_seat_ids) == 1:
                        seat_hint = system_seat_ids[0]
                if isinstance(seat_hint, int) and (
                    game_state.local_seat_id != seat_hint or getattr(game_state, "_seat_source", 0) < 2
                ):
                    if game_state._set_local_seat_id_locked(seat_hint, source=2):
                        snapshot_dirty = True

                game_state._record_raw_gre_message(
                    msg,
                    seat_hint=seat_hint,
                    message_index=idx,
                )
                if msg_type not in (
                    "GREMessageType_GameStateMessage",
                    "GREMessageType_QueuedGameStateMessage",
                ):
                    snapshot_dirty = True

                if (
                    msg_type.endswith("Req")
                    or msg_type in ("GREMessageType_ConnectResp", "GREMessageType_OptionalActionMessage")
                    or ("Resp" in msg_type and game_state.pending_decision)
                ):
                    snapshot_dirty = True

                # Handle GameStateMessage
                if msg_type == "GREMessageType_GameStateMessage":
                    game_state_msg = msg.get("gameStateMessage")
                    if game_state_msg:
                        apply_game_state_update(game_state_msg)
                        if game_state_msg.get("timers"):
                            _note_gre_timers(
                                game_state,
                                game_state_msg.get("timers"),
                                event_wall_time(payload),
                                players=game_state_msg.get("players"),
                            )
                            snapshot_dirty = True
                        if _auto_clear_stale_decision(game_state):
                            snapshot_dirty = True

                # Dispatch known decision/action message types to helpers
                elif msg_type in _KNOWN_REQ_TYPES:
                    if msg_type == "GREMessageType_IntermissionReq" and snapshot_dirty:
                        # Publish pending board/timer deltas from earlier in this
                        # batch so prepare_for_game_end() captures the final state.
                        game_state.publish_snapshot()
                        snapshot_dirty = False
                    if (
                        msg_type == "GREMessageType_ActionsAvailableReq"
                        and game_state._backfill_local_hand_from_actions(msg)
                    ):
                        snapshot_dirty = True
                    if _handle_decision_message(game_state, msg_type, msg):
                        snapshot_dirty = True

                elif msg_type == "GREMessageType_QueuedGameStateMessage":
                    game_state_msg = msg.get("gameStateMessage")
                    if game_state_msg:
                        apply_game_state_update(game_state_msg)
                        if game_state_msg.get("timers"):
                            _note_gre_timers(
                                game_state,
                                game_state_msg.get("timers"),
                                event_wall_time(payload),
                                players=game_state_msg.get("players"),
                            )
                            snapshot_dirty = True

                elif msg_type == "GREMessageType_UIMessage":
                    if game_state._record_ui_message_event(msg, event_wall_time(payload)):
                        snapshot_dirty = True

                elif msg_type == "GREMessageType_TimeoutMessage":
                    # A seat's rope ran out (Arena takes control; the
                    # inactivity timer then loses the game). The decision
                    # watchdog reads this as "no time left".
                    timeout_msg = msg.get("timeoutMessage") or {}
                    received = event_wall_time(payload)
                    parsed = timeout_entry(timeout_msg, received)
                    if parsed:
                        seat, entry = parsed
                        # The timer itself (Arena extends it by the banked
                        # timeout) feeds later readings; the timeout marks
                        # the turn (decision_clock.wrap_up_reason, #66).
                        if isinstance(timeout_msg.get("timer"), dict):
                            _note_gre_timers(game_state, [timeout_msg["timer"]], received, seat=seat)
                        entry["turn"] = entry["timed_out_turn"] = game_state.turn_info.turn_number
                        game_state.timer_state = {**(game_state.timer_state or {}), seat: entry}
                        logger.warning(
                            "Arena timeout: seat %s's %s ran out (turn %s)",
                            seat,
                            entry.get("timer_type") or "timer",
                            game_state.turn_info.turn_number,
                        )

                elif msg_type == "GREMessageType_TimerStateMessage":
                    # ── Phase 1: Parse chess clock / timer data ──
                    timer_msg = msg.get("timerStateMessage", msg.get("timerState", {}))
                    real = (
                        timer_entry(timer_msg, event_wall_time(payload))
                        if isinstance(timer_msg, dict)
                        else None
                    )
                    if real:
                        # Arena's actual shape: seat at message level, one
                        # message per seat; keep the other seat's reading.
                        _note_gre_timers(
                            game_state, timer_msg.get("timers"), event_wall_time(payload), seat=real[0]
                        )
                    elif isinstance(timer_msg, dict) and timer_msg:
                        timers = _ensure_dict_list(timer_msg.get("timers", []))
                        timer_data = {}
                        for timer in timers:
                            player_id = _coerce_int(timer.get("playerId", timer.get("seatId", 0)), 0)
                            timer_type = timer.get("type", timer.get("timerType", ""))
                            remaining = _coerce_int(
                                timer.get("timeRemainingMs", timer.get("durationMs", 0)), 0
                            )
                            behavior = timer.get("behavior", "")
                            if player_id:
                                timer_data[player_id] = {
                                    "time_remaining_ms": remaining,
                                    "timer_type": timer_type,
                                    "behavior": behavior,
                                    "is_ticking": timer.get("isTicking", False),
                                }
                        # Also check for top-level fields
                        if not timer_data:
                            for key in ("player1Timer", "player2Timer"):
                                t = timer_msg.get(key, {})
                                if t:
                                    timer_data[key] = {
                                        "time_remaining_ms": t.get("timeRemainingMs", 0),
                                        "timer_type": t.get("type", ""),
                                    }
                        if timer_data:
                            game_state.timer_state = timer_data

                # Fallback for unknown Req types
                elif msg_type.endswith("Req") and msg_type not in _KNOWN_REQ_TYPES:
                    import time as _time

                    logger.warning(f"Unknown GRE Req type: {msg_type} - treating as pending decision")
                    game_state.pending_decision = f"Unknown Decision ({msg_type})"
                    game_state.decision_timestamp = _time.time()
                    game_state.decision_context = {
                        "type": "unknown_req",
                        "gre_type": msg_type,
                        "raw_message": {k: v for k, v in msg.items() if k != "type"},
                    }

                elif "Resp" in msg_type:
                    if game_state.pending_decision and msg_type in _DECISION_RESPONSE_TYPES:
                        if (
                            game_state.pending_decision == "Mulligan"
                            and msg_type != "GREMessageType_SubmitDeckResp"
                        ):
                            pass
                        else:
                            logger.debug(
                                f"Clearing decision '{game_state.pending_decision}' due to {msg_type}"
                            )
                            game_state.last_cleared_decision = game_state.pending_decision
                            game_state.pending_decision = None
                            game_state.decision_seat_id = None
                            game_state.decision_context = None
                            game_state.decision_timestamp = 0

            # Also handle direct GameStateMessage events (legacy format)
            if "gameObjects" in payload or "zones" in payload or "players" in payload:
                apply_game_state_update(payload)
                if payload.get("timers"):
                    _note_gre_timers(
                        game_state,
                        payload.get("timers"),
                        event_wall_time(payload),
                        players=payload.get("players"),
                    )
                    snapshot_dirty = True

            # Publish once atomically after the full GRE message batch
            # (board deltas, timer updates, decisions, annotations).
            if snapshot_dirty:
                game_state.publish_snapshot()

        # Record frame only when match recording is active (avoid expensive
        # snapshot deep-copy and card enrichment on every GRE payload).
        try:
            from arenamcp.match_validator import get_current_recording, record_frame

            if get_current_recording() is not None:
                snapshot = game_state.get_snapshot()
                record_frame(payload, snapshot)
        except ImportError:
            pass  # match_validator not available
        except Exception as e:
            logger.debug(f"Frame recording skipped: {e}")

    return handler


def create_recording_handler(
    game_state: GameState,
    recording: "MatchRecording",  # Forward reference to avoid circular import
) -> Callable[[dict], None]:
    """Create a handler that updates GameState AND records frames for validation.

    This wraps the base handler to also capture raw messages alongside
    our parsed snapshots for post-match comparison.

    Args:
        game_state: The GameState instance to update.
        recording: The MatchRecording to add frames to.

    Returns:
        A handler function suitable for LogParser.register_handler().
    """
    base_handler = create_game_state_handler(game_state)

    def recording_handler(payload: dict) -> None:
        # First, apply the update via base handler
        base_handler(payload)

        # Then, record the frame with current snapshot
        try:
            snapshot = game_state.get_snapshot()
            recording.add_frame(payload, snapshot)
        except Exception as e:
            logger.warning(f"Failed to record frame: {e}")

    return recording_handler
