"""FastMCP server exposing MTGA game state and card information.

This module provides the MCP server that bridges live MTGA games to Claude,
implementing the Calculator + Coach pattern: deterministic code tracks state
while the LLM provides strategic analysis.
"""

import copy
import json
import logging
import re
import threading
import time
from collections import deque
from typing import Any

from mcp.server.fastmcp import FastMCP

from arenamcp import draft_guidance
from arenamcp.card_db import (
    FallbackCardDatabase,
    ScryfallAdapter,
    get_card_database,
    is_unknown_card_name,
)
from arenamcp.card_facts.source_identity import single_face_source
from arenamcp.coach import CoachEngine, GameStateTrigger, create_backend
from arenamcp.combat_keywords import annotate_cant_be_blocked
from arenamcp.death_triggers import annotate_death_swings
from arenamcp.draft_eval import evaluate_pack, format_pick_recommendation
from arenamcp.draftstate import DraftState, create_draft_handler, extract_set_code
from arenamcp.draftstats import DraftStatsCache
from arenamcp.gamestate import (
    GameState,
    create_game_state_handler,
    load_match_state,
    mark_match_ended,
    result_rows_for_game,
    save_match_state,
    validate_log_identity,
)
from arenamcp.library_counts import observed_library_count
from arenamcp.mtgadb import MTGADatabase
from arenamcp.parser import LogParser
from arenamcp.scryfall import ScryfallCache
from arenamcp.sealed_eval import analyze_sealed_pool, format_sealed_detailed, format_sealed_recommendation
from arenamcp.stack_order import order_top_first
from arenamcp.watcher import POST_MATCH_ACTIVITY_TOKENS, MTGALogWatcher

# Defer voice/audio imports — sounddevice initializes PortAudio on import
# which can hang if an audio device/driver is misbehaving.
VoiceInput = None  # type: ignore[assignment,misc]
VoiceOutput = None  # type: ignore[assignment,misc]

logger = logging.getLogger(__name__)

# Initialize FastMCP server with STDIO transport
mcp = FastMCP("mtga")

# Module-level state instances
game_state: GameState = GameState()
draft_state: DraftState = DraftState()
parser: LogParser = LogParser()
watcher: MTGALogWatcher | None = None

# Wakes the coaching loop out of its poll sleep (standalone._wait_for_wake).
# Set by the log-watcher thread when a chunk carries a GRE request the client
# must answer, and by the bridge prefetch thread when the pending request
# changes, so a new decision is noticed in milliseconds instead of after the
# loop's 0.15-2.5 s sleep. The coaching loop is the only one that clears it.
loop_wake = threading.Event()
_DECISION_REQUEST_RE = re.compile(r"GREMessageType_\w+Req\b")


def _process_log_chunk(text: str) -> None:
    """Parse a Player.log chunk (watcher thread), then wake the loop for a new request."""
    parser.process_chunk(text)
    if _DECISION_REQUEST_RE.search(text):
        loop_wake.set()


# Lazy-loaded caches (avoid blocking startup with bulk downloads)
_draft_stats: DraftStatsCache | None = None

_voice_output = None

# Lazy-loaded new modules
_mtggoldfish = None
_synergy_graph = None

# Advice queue for proactive coaching (Phase 9 integration)
_pending_advice: deque[dict[str, Any]] = deque(maxlen=10)

# Background coaching state
_coaching_thread: threading.Thread | None = None
_coaching_enabled: bool = False
_coaching_backend: str | None = None
_coaching_model: str | None = None
_coaching_auto_speak: bool = False

# Background draft helper state
_draft_helper_thread: threading.Thread | None = None
_draft_helper_enabled: bool = False
_draft_helper_last_pack: int = 0
_draft_helper_last_pick: int = 0


def _deactivate_draft_state(reason: str) -> None:
    """Clear active-pack draft state without discarding the drafted pool."""
    global _draft_helper_last_pack, _draft_helper_last_pick

    if not draft_state.is_active and not draft_state.cards_in_pack and not draft_state.is_building:
        return

    logger.info(
        "Deactivating draft pack state: %s (event=%s pack=%s pick=%s cards=%s)",
        reason,
        draft_state.event_name or "?",
        draft_state.pack_number,
        draft_state.pick_number,
        len(draft_state.cards_in_pack),
    )
    draft_state.is_active = False
    draft_state.is_building = False
    draft_state.cards_in_pack = []
    draft_state.pack_number = 0
    draft_state.pick_number = 0
    draft_state.is_sealed = False
    draft_state.sealed_pool = []
    draft_state.sealed_analyzed = False
    draft_state.picks_per_pack = 1
    _draft_helper_last_pack = 0
    _draft_helper_last_pick = 0


def _get_card_db() -> FallbackCardDatabase:
    """Get the unified card database (lazy loading, thread-safe)."""
    return get_card_database()


def _get_scryfall() -> ScryfallCache:
    """Get or initialize the Scryfall cache (lazy loading).

    Deprecated: prefer _get_card_db() for card lookups. This accessor
    is retained for call sites that need the raw ScryfallCache (e.g.
    draft_eval.evaluate_pack which type-hints ScryfallCache).
    """
    db = _get_card_db()
    for src in db.sources:
        if isinstance(src, ScryfallAdapter):
            return src._cache  # type: ignore[return-value]
    # Fallback: create a NullCardDatabase-backed stub that quacks like ScryfallCache
    return _NullScryfallCompat()


class _NullScryfallCompat:
    """Minimal ScryfallCache-compatible stub for when Scryfall is unavailable."""

    def get_card_by_arena_id(self, arena_id: int):  # noqa: ARG002
        return None

    def get_card_by_name(self, name: str):  # noqa: ARG002
        return None


def _get_draft_stats() -> DraftStatsCache:
    """Get or initialize the draft stats cache (lazy loading)."""
    global _draft_stats
    if _draft_stats is None:
        logger.info("Initializing 17lands draft stats cache...")
        _draft_stats = DraftStatsCache()
    return _draft_stats


def _get_mtgadb() -> MTGADatabase:
    """Get or initialize the MTGA local database (lazy loading).

    Deprecated: prefer _get_card_db() for card lookups. This accessor
    is retained for call sites that need the raw MTGADatabase (e.g.
    draft_eval.evaluate_pack which type-hints MTGADatabase).
    """
    db = _get_card_db()
    raw = db.get_raw_mtgadb()
    if raw is not None:
        return raw
    return MTGADatabase()


def _get_voice_output() -> VoiceOutput:
    """Get or initialize voice output (lazy loading)."""
    global _voice_output
    if _voice_output is None:
        logger.info("Initializing voice output (TTS)...")
        _voice_output = VoiceOutput()
    return _voice_output


# Match state tracking
_last_saved_turn: int = -1
_last_saved_offset: int = -1
_last_saved_match_id: str | None = None
_last_saved_pending_decision: str | None = None
_last_saved_at: float = 0.0
_MATCH_STATE_SAVE_INTERVAL_S = 3.0


def _get_mtggoldfish():
    """Get or initialize MTGGoldfish client (lazy loading)."""
    global _mtggoldfish
    if _mtggoldfish is None:
        from arenamcp.mtggoldfish import MTGGoldfishClient

        logger.info("Initializing MTGGoldfish client...")
        _mtggoldfish = MTGGoldfishClient()
    return _mtggoldfish


def _get_synergy_graph():
    """Get or initialize SynergyGraph (lazy loading)."""
    global _synergy_graph
    if _synergy_graph is None:
        from arenamcp.synergy import get_synergy_graph

        _synergy_graph = get_synergy_graph()
    return _synergy_graph


def _save_match_state_if_needed() -> None:
    """Persist a recent mid-match checkpoint without writing every poll."""
    global _last_saved_turn, _last_saved_offset, _last_saved_match_id
    global _last_saved_pending_decision, _last_saved_at

    match_id = game_state.match_id
    if not match_id:
        return

    current_turn = game_state.turn_info.turn_number
    current_pending_decision = game_state.pending_decision
    offset = watcher.file_position if watcher else 0
    log_path = str(watcher.log_path) if watcher else None
    now = time.time()

    should_save = False
    if (
        match_id != _last_saved_match_id
        or current_turn != _last_saved_turn
        or current_pending_decision != _last_saved_pending_decision
        or offset != _last_saved_offset
        and now - _last_saved_at >= _MATCH_STATE_SAVE_INTERVAL_S
    ):
        should_save = True

    if not should_save:
        return

    save_match_state(game_state, log_offset=offset, log_path=log_path)
    _last_saved_turn = current_turn
    _last_saved_offset = offset
    _last_saved_match_id = match_id
    _last_saved_pending_decision = current_pending_decision
    _last_saved_at = now


def _background_coaching_loop(
    coach: CoachEngine, trigger_detector: GameStateTrigger, auto_speak: bool
) -> None:
    """Background loop that monitors game state and generates proactive advice.

    Args:
        coach: CoachEngine instance to generate advice
        trigger_detector: GameStateTrigger to detect state changes
        auto_speak: Whether to automatically speak advice via TTS
    """
    global _coaching_enabled

    logger.info("Background coaching loop started")
    prev_state: dict[str, Any] = {}

    while _coaching_enabled:
        try:
            # Get current game state
            curr_state = get_game_state()

            # Check for triggers (skip on first iteration when prev_state empty, unless vital state exists)
            triggers = []
            if prev_state:
                triggers = trigger_detector.check_triggers(prev_state, curr_state)
            elif curr_state.get("pending_decision"):
                # Force trigger on first run if we are stuck in a decision
                logger.info("Detected pending decision on startup - forcing trigger")
                triggers = ["decision_required"]

            if triggers:
                for trigger in triggers:
                    logger.debug(f"Trigger fired: {trigger}")
                    try:
                        advice = coach.get_advice(curr_state, trigger=trigger)
                        queue_advice(advice, trigger)

                        if auto_speak:
                            try:
                                voice = _get_voice_output()
                                voice.speak(advice, blocking=True)
                            except Exception as e:
                                logger.error(f"TTS error: {e}")
                    except Exception as e:
                        logger.error(f"Error getting advice for {trigger}: {e}")

            prev_state = curr_state

        except Exception as e:
            logger.error(f"Error in coaching loop: {e}")

        # Poll interval
        time.sleep(1.5)

    logger.info("Background coaching loop stopped")


def start_background_coaching(
    backend: str = "online", model: str | None = None, auto_speak: bool = False
) -> None:
    """Start background game monitoring with proactive coaching.

    Creates a daemon thread that polls game state and generates advice
    when triggers fire.

    Args:
        backend: LLM mode to use ("online"; the app is online-only)
        model: Optional model override (the gateway pins glm-5.3-flash)
        auto_speak: If True, automatically speak advice via TTS
    """
    global _coaching_thread, _coaching_enabled, _coaching_backend, _coaching_model, _coaching_auto_speak

    if _coaching_enabled:
        raise RuntimeError("Background coaching already running")

    # Create coach components
    llm_backend = create_backend(backend, model=model)
    coach = CoachEngine(backend=llm_backend)
    trigger_detector = GameStateTrigger()

    # Store config
    _coaching_backend = backend
    _coaching_model = model
    _coaching_auto_speak = auto_speak
    _coaching_enabled = True

    # Start daemon thread
    _coaching_thread = threading.Thread(
        target=_background_coaching_loop,
        args=(coach, trigger_detector, auto_speak),
        daemon=True,
        name="coaching-loop",
    )
    _coaching_thread.start()
    logger.info(f"Started background coaching with {backend} mode (model={model}), auto_speak={auto_speak}")


def stop_background_coaching() -> None:
    """Stop background coaching if running."""
    global _coaching_thread, _coaching_enabled, _coaching_backend, _coaching_model, _coaching_auto_speak

    if not _coaching_enabled:
        raise RuntimeError("Background coaching not running")

    _coaching_enabled = False

    if _coaching_thread is not None:
        _coaching_thread.join(timeout=5.0)
        _coaching_thread = None

    _coaching_backend = None
    _coaching_model = None
    _coaching_auto_speak = False
    logger.info("Stopped background coaching")


# Draft evaluation now uses shared module: arenamcp.draft_eval


def _draft_helper_loop() -> None:
    """Background loop that monitors draft state and speaks recommendations.

    Polls draft state rapidly and speaks top 2 picks with reasons.
    Uses shared draft_eval module for evaluation logic.
    """
    global _draft_helper_enabled, _draft_helper_last_pack, _draft_helper_last_pick

    logger.info("Draft helper loop started")

    # Pre-load caches for speed
    scryfall = _get_card_db()
    draft_stats_cache = _get_draft_stats()
    mtgadb = _get_mtgadb()
    voice = _get_voice_output()

    while _draft_helper_enabled:
        try:
            # Check if pack changed
            if (
                draft_state.is_active
                and draft_state.cards_in_pack
                and (
                    draft_state.pack_number != _draft_helper_last_pack
                    or draft_state.pick_number != _draft_helper_last_pick
                )
            ):
                _draft_helper_last_pack = draft_state.pack_number
                _draft_helper_last_pick = draft_state.pick_number

                # Use shared evaluation logic
                evaluations = evaluate_pack(
                    cards_in_pack=draft_state.cards_in_pack,
                    picked_cards=draft_state.picked_cards,
                    set_code=draft_state.set_code,
                    event_name=draft_state.event_name,
                    scryfall=scryfall,
                    draft_stats=draft_stats_cache,
                    mtgadb=mtgadb,
                )

                # Format and speak recommendation
                advice = format_pick_recommendation(
                    evaluations,
                    _draft_helper_last_pack,
                    _draft_helper_last_pick,
                    num_recommendations=draft_state.picks_per_pack,
                )

                try:
                    voice.speak(advice, blocking=False)
                    logger.info(f"Draft advice: {advice}")
                except Exception as e:
                    logger.error(f"TTS error: {e}")

        except Exception as e:
            logger.error(f"Draft helper error: {e}")

        # Fast polling - 300ms
        time.sleep(0.3)

    logger.info("Draft helper loop stopped")


def start_draft_helper(set_code: str | None = None) -> None:
    """Start background draft helper that auto-speaks pick recommendations.

    Args:
        set_code: Optional set code override (e.g., "MH3", "BLB"). If provided,
                  uses this instead of auto-detection for 17lands lookups.
    """
    global _draft_helper_thread, _draft_helper_enabled
    global _draft_helper_last_pack, _draft_helper_last_pick

    if _draft_helper_enabled:
        raise RuntimeError("Draft helper already running")

    # Auto-start watcher
    if watcher is None:
        start_watching()

    # Set manual set code if provided
    if set_code:
        draft_state.set_code = set_code.upper()
        logger.info(f"Using manual set code: {draft_state.set_code}")

    # Reset tracking
    _draft_helper_last_pack = draft_state.pack_number
    _draft_helper_last_pick = draft_state.pick_number
    _draft_helper_enabled = True

    # Start daemon thread
    _draft_helper_thread = threading.Thread(target=_draft_helper_loop, daemon=True, name="draft-helper")
    _draft_helper_thread.start()
    logger.info("Started draft helper")


def stop_draft_helper() -> None:
    """Stop background draft helper."""
    global _draft_helper_thread, _draft_helper_enabled

    if not _draft_helper_enabled:
        raise RuntimeError("Draft helper not running")

    _draft_helper_enabled = False

    if _draft_helper_thread is not None:
        _draft_helper_thread.join(timeout=2.0)
        _draft_helper_thread = None

    logger.info("Stopped draft helper")


_completed_match_for_navigation: dict[str, Any] = {}
_last_queue_selection: dict[str, Any] = {}
_match_event_ids: dict[str, str] = {}
_course_tracker = None


def get_course_tracker():
    """Event course progress parsed from Player.log (see event_course.py)."""
    global _course_tracker
    if _course_tracker is None:
        from arenamcp.event_course import CourseTracker

        _course_tracker = CourseTracker()
    return _course_tracker


_QUEUE_SELECTION_LINE = re.compile(r"==> (EventSetDeckV3|EventAiBotMatch) (\{.*\})\s*$")


def _match_in_progress() -> bool:
    """Player.log shows a game being played: a match with turns and no result yet."""
    if not game_state.match_id or game_state.turn_info.turn_number <= 0 or game_state.last_game_result:
        return False
    completed = get_completed_match_for_navigation()
    return not (completed.get("match_complete") and completed.get("match_id") == game_state.match_id)


def get_completed_match_for_navigation() -> dict[str, Any]:
    """Latest authoritative match completion, distinct from a BO3 game ending."""
    record = dict(_completed_match_for_navigation)
    final = getattr(game_state, "_loss_review_final_result", None)
    if final and final[0] == record.get("match_id"):
        record["outcome"] = final[1]
    return record


def get_last_queue_selection() -> dict[str, Any]:
    """The event and deck Arena was last asked to queue with (EventSetDeckV3)."""
    return dict(_last_queue_selection)


def parse_queue_selection(payload: dict, kind: str = "EventSetDeckV3") -> dict[str, Any] | None:
    """Read a queue request: {"id":..., "request": "<json>"}.

    EventSetDeckV3 names the event and deck. A bot match (EventAiBotMatch,
    observed 2026-10-04 23:32:59) sends only {"deckId", "botDeckId"}; its
    deck name is resolved from the log's deck summaries when needed.
    """
    request = payload.get("request")
    if isinstance(request, str):
        try:
            request = json.loads(request)
        except ValueError:
            return None
    if not isinstance(request, dict):
        return None
    if kind == "EventAiBotMatch":
        deck_id = request.get("deckId")
        if not deck_id:
            return None
        return {
            "event_id": "AIBotMatch",
            "deck_name": "",
            "deck_id": str(deck_id),
            "recorded_at": time.time(),
        }
    summary = request.get("Summary")
    if not isinstance(summary, dict):
        return None
    event_id, deck_name = request.get("EventName"), summary.get("Name")
    if not event_id or not deck_name:
        return None
    return {
        "event_id": str(event_id),
        "deck_name": str(deck_name),
        "deck_id": str(summary.get("DeckId") or ""),
        "recorded_at": time.time(),
    }


def _handle_queue_selection(payload: dict, kind: str = "EventSetDeckV3") -> None:
    global _last_queue_selection
    selection = parse_queue_selection(payload, kind)
    if selection:
        _last_queue_selection = selection
        logger.info(
            "Queue selection: %s with deck %r (%s)",
            selection["event_id"],
            selection["deck_name"],
            selection["deck_id"],
        )


def _log_path():
    from pathlib import Path

    from arenamcp.watcher import DEFAULT_LOG_PATH

    return watcher.log_path if watcher is not None else Path(DEFAULT_LOG_PATH)


def _deck_name_from_log(deck_id: str) -> str:
    """Latest name the log gives this deck id (deck summaries, upserts, set-deck requests)."""
    pattern = re.compile(
        r'DeckId\\?":\s*\\?"' + re.escape(deck_id) + r'\\?"(?:,\s*\\?"Mana\\?":\s*\\?"[^"\\]*\\?")?'
        r',\s*\\?"Name\\?":\s*\\?"((?:[^"\\]|\\(?!"))+)'
    )
    try:
        with open(_log_path(), encoding="utf-8", errors="replace") as log:
            names = pattern.findall(log.read())
    except OSError as error:
        logger.info("Could not scan Player.log for deck %s: %s", deck_id, error)
        return ""
    return names[-1] if names else ""


def _queue_selection_from_log() -> dict[str, Any] | None:
    """Fallback when the watcher started after the queue: the log's last queue request."""
    try:
        with open(_log_path(), encoding="utf-8", errors="replace") as log:
            lines = log.readlines()
    except OSError as error:
        logger.info("Could not scan Player.log for the last queue selection: %s", error)
        return None
    for line in reversed(lines):
        match = _QUEUE_SELECTION_LINE.search(line)
        if match:
            try:
                return parse_queue_selection(json.loads(match.group(2)), match.group(1))
            except ValueError:
                return None
    return None


_RESTART_SCAN_BYTES = 8 * 1024 * 1024
_MATCH_COMPLETED_TOKEN = "MatchGameRoomStateType_MatchCompleted"


def _match_completed_in_tail(tail: bytes, match_id: str) -> bool:
    """A MatchCompleted room event for *match_id* is in this chunk of Player.log."""
    needle = match_id.encode()
    token = _MATCH_COMPLETED_TOKEN.encode()
    return any(token in line and needle in line for line in tail.splitlines())


def _logged_match_outcome(info: dict, local_id: str | None) -> str | None:
    from arenamcp.loss_streak import resolve_match_result

    players = (info.get("gameRoomConfig") or {}).get("reservedPlayers") or []
    matches = [p for p in players if isinstance(p, dict) and local_id and p.get("userId") == local_id]
    local = matches[0] if len(matches) == 1 else {}
    return resolve_match_result(
        (info.get("finalMatchResult") or {}).get("resultList") or [],
        local.get("systemSeatId"),
        local.get("teamId"),
    )


def logged_queue_results(
    since: float, match_id: str | None = None, *, limit: int | None = None
) -> list[dict]:
    """Arena's match-level results in order, independent of menu activity or deck identity."""
    import mmap
    from functools import cache
    from pathlib import Path

    from arenamcp.log_utils import get_local_player_id

    # Identity discovery can itself scan Player.log. Resolve once for this replay.
    local_id = cache(get_local_player_id)
    records = {}
    path = Path(_log_path())
    marker = _MATCH_COMPLETED_TOKEN.encode()
    for candidate in (path, path.with_name("Player-prev.log")):
        try:
            with candidate.open("rb") as file, mmap.mmap(file.fileno(), 0, access=mmap.ACCESS_READ) as log:
                end = len(log)
                while (hit := log.rfind(marker, 0, end)) >= 0:
                    start = log.rfind(b"\n", 0, hit) + 1
                    stop = log.find(b"\n", hit, end)
                    line = log[start : stop if stop >= 0 else end]
                    end = start
                    try:
                        payload = json.loads(line[line.index(b"{") :])
                        stamp = int(payload["timestamp"]) / 1000
                    except (ValueError, KeyError, TypeError):
                        continue
                    if stamp < since:
                        return sorted(records.values(), key=lambda row: row["arena_completed_at"])
                    info = (payload.get("matchGameRoomStateChangedEvent") or {}).get("gameRoomInfo") or {}
                    config = info.get("gameRoomConfig") or {}
                    mid = config.get("matchId") or (info.get("finalMatchResult") or {}).get("matchId")
                    if not mid or (match_id and mid != match_id) or stamp == since:
                        continue
                    if mid in records and records[mid]["outcome"]:
                        continue
                    outcome = _logged_match_outcome(info, local_id())
                    records[mid] = {"match_id": mid, "outcome": outcome, "arena_completed_at": stamp}
                    if match_id and outcome:
                        return [records[mid]]
                    if limit is not None and len(records) >= limit:
                        return sorted(records.values(), key=lambda row: row["arena_completed_at"])
        except (OSError, ValueError):
            # Empty or rotated log. Arena retains the previous process's log.
            continue
    return sorted(records.values(), key=lambda row: row["arena_completed_at"])


def idle_completed_match_from_log(max_age_s: float = 1800.0) -> dict[str, Any] | None:
    """The last match Player.log shows completed, when Arena has done nothing since.

    For a coach that restarts while Arena sits on Home or Recently Played after
    a match (2026-10-19 09:53:35 and 10:06:23: auto-queue waited "for this
    match to finish" and a human clicked Play). Returns the record
    ``get_completed_match_for_navigation()`` would hold, or None when the log
    shows a queue request, another match, gameplay or a draft after the
    completion, when it completed more than *max_age_s* ago, when it was a
    draft or sealed event, or when the deck it used is unknown.
    """
    try:
        path = _log_path()
        size = path.stat().st_size
        with open(path, "rb") as log:
            log.seek(max(0, size - _RESTART_SCAN_BYTES))
            lines = log.read().decode("utf-8", errors="replace").splitlines()
    except OSError as error:
        logger.info("Could not scan Player.log for the last completed match: %s", error)
        return None
    completed: dict[str, Any] | None = None
    selection = None
    for line in reversed(lines):
        if completed is None:
            if _MATCH_COMPLETED_TOKEN in line:
                try:
                    payload = json.loads(line[line.index("{") :])
                except ValueError:
                    return None
                info = (payload.get("matchGameRoomStateChangedEvent") or {}).get("gameRoomInfo") or {}
                config = info.get("gameRoomConfig") or {}
                match_id = config.get("matchId") or (info.get("finalMatchResult") or {}).get("matchId")
                players = config.get("reservedPlayers") or []
                event_id = next(
                    (p.get("eventId") for p in players if isinstance(p, dict) and p.get("eventId")), ""
                )
                try:
                    completed_at = int(payload.get("timestamp")) / 1000.0
                except (TypeError, ValueError):
                    return None
                if not match_id:
                    return None
                from arenamcp.log_utils import get_local_player_id

                outcome = _logged_match_outcome(info, get_local_player_id())
                completed = {
                    **({"outcome": outcome} if outcome else {}),
                    "match_id": str(match_id),
                    "event_id": str(event_id or _match_event_from_log(str(match_id))),
                    "completed_at": completed_at,
                    "match_complete": True,
                }
            elif any(token in line for token in POST_MATCH_ACTIVITY_TOKENS):
                return None
            continue
        # The queue request that started the completed match.
        found = _QUEUE_SELECTION_LINE.search(line)
        if found:
            try:
                selection = parse_queue_selection(json.loads(found.group(2)), found.group(1))
            except ValueError:
                selection = None
            break
    if completed is None or not 0 <= time.time() - completed["completed_at"] <= max_age_s:
        return None
    event_id = completed["event_id"]
    if not event_id or re.search(r"draft|sealed", event_id, re.IGNORECASE):
        return None
    if not selection or selection.get("event_id") != event_id:
        selection = _queue_selection_for_event(event_id)
    elif not selection.get("deck_name") and selection.get("deck_id"):
        selection = {**selection, "deck_name": _deck_name_from_log(selection["deck_id"])}
    if not selection or not selection.get("deck_name"):
        return None
    return {**completed, "deck_name": selection["deck_name"], "deck_id": selection.get("deck_id", "")}


def _match_event_from_log(match_id: str) -> str:
    """The eventId Arena logged for this match's room (when the watcher missed its start)."""
    pattern = re.compile(r'"eventId":\s*"([^"]+)"')
    try:
        with open(_log_path(), encoding="utf-8", errors="replace") as log:
            for line in log:
                if match_id in line:
                    found = pattern.search(line)
                    if found:
                        return found.group(1)
    except OSError as error:
        logger.info("Could not scan Player.log for match %s: %s", match_id, error)
    return ""


def _queue_selection_for_event(event_id: str) -> dict[str, Any] | None:
    selection = _last_queue_selection or None
    if not selection or selection.get("event_id") != event_id:
        selection = _queue_selection_from_log()
    if not selection or selection.get("event_id") != event_id:
        return None
    if not selection.get("deck_name") and selection.get("deck_id"):
        selection = {**selection, "deck_name": _deck_name_from_log(selection["deck_id"])}
    return selection if selection.get("deck_name") else None


def select_opponent_name(
    participants: list[Any],
    seat_id: int | None,
    local_user_id: str | None,
) -> str | None:
    """Pick the opponent's display name from a match room's participants.

    Exclusion order mirrors how the local seat is resolved: by systemSeatId
    when the event carries one, otherwise by userId. The userId comparison
    only applies when the resolved local id actually appears in this room —
    a stale id (e.g. scanned from an earlier account's login) matches nobody
    and would otherwise name the LOCAL player as the opponent.
    """
    known_local = any(
        isinstance(p, dict) and local_user_id and p.get("userId") == local_user_id for p in participants
    )
    for participant in participants:
        if not isinstance(participant, dict):
            continue
        p_seat = participant.get("systemSeatId")
        p_user = participant.get("userId")
        p_name = participant.get("playerName") or participant.get("screenName") or participant.get("userName")
        if p_name and (
            (seat_id is not None and p_seat != seat_id)
            or (seat_id is None and known_local and p_user != local_user_id)
        ):
            return str(p_name)
    return None


def _handle_match_created(payload: dict) -> None:
    """Handle MatchCreated / MatchGameRoomStateChangedEvent.

    The MatchCreated message contains systemSeatId which definitively
    identifies the local player's seat.

    MatchGameRoomStateChangedEvent also fires at match end with result data.
    We capture the result into ``last_game_result`` so the coaching loop can
    detect it even if the WinTheGame/LossOfGame annotation was missed (e.g.
    concede).
    """
    event_payload = (
        payload.get("matchGameRoomStateChangedEvent")
        or payload.get("matchCreated")
        or payload.get("clientToMatchServiceMessage", {}).get("payload")
        or payload.get("payload")
        or payload
    )
    room_info = (
        event_payload.get("gameRoomInfo")
        or event_payload.get("matchGameRoomInfo")
        or payload.get("matchGameRoomInfo", {})
    )
    game_room_config = (
        room_info.get("gameRoomConfig")
        or event_payload.get("gameRoomConfig")
        or payload.get("gameRoomConfig", {})
    )
    state_type = room_info.get("stateType") or event_payload.get("stateType")

    participants = list(game_room_config.get("reservedPlayers", []))
    for player in room_info.get("players", []):
        if isinstance(player, dict):
            participants.append(player)

    from arenamcp.log_utils import (
        bind_match_account_from_room,
        get_local_player_id,
    )

    local_user_id = get_local_player_id()

    def _get_participant_field(field: str) -> Any | None:
        if not local_user_id:
            return None
        for participant in participants:
            if participant.get("userId") == local_user_id:
                return participant.get(field)
        return None

    seat_id = (
        event_payload.get("systemSeatId")
        or event_payload.get("systemSeatNumber")
        or event_payload.get("localPlayerSeatId")
        or payload.get("systemSeatId")
        or payload.get("systemSeatNumber")
        or payload.get("localPlayerSeatId")
        or _get_participant_field("systemSeatId")
    )
    team_id = _get_participant_field("teamId")

    if seat_id is None and not local_user_id:
        from arenamcp.log_utils import detect_local_seat

        seat_id = detect_local_seat()

    if team_id is None and seat_id is not None:
        for participant in participants:
            if participant.get("systemSeatId") == seat_id:
                team_id = participant.get("teamId")
                break

    # ConnectResp may precede room metadata on any match, not only startup.
    # Preserve only its fresh/unbound or explicitly matching connection deck
    # across a reset; a deck already bound to the previous match cannot carry.
    match_id = (
        event_payload.get("matchId")
        or room_info.get("gameRoomConfig", {}).get("matchId")
        or game_room_config.get("matchId")
        or payload.get("matchId")
    )
    # Bind the account that played this match so a record written later
    # (delayed flush, replay, or after a switch) attributes to the account
    # that actually played. Evidence strength: the room's own local-seat
    # declaration beats an established binding beats the current login —
    # and an unrelated current login (a player not in this room) is never
    # bound. See log_utils.bind_match_account_from_room.
    declared_local_seat = (
        event_payload.get("systemSeatId")
        or event_payload.get("systemSeatNumber")
        or event_payload.get("localPlayerSeatId")
        or payload.get("systemSeatId")
        or payload.get("systemSeatNumber")
        or payload.get("localPlayerSeatId")
    )
    if match_id:
        bind_match_account_from_room(str(match_id), declared_local_seat, participants, local_user_id)

    if match_id and game_state.match_id != match_id:
        connection_deck = game_state.connection_deck_for_match(match_id)
        if game_state.match_id:
            mark_match_ended()
        if state_type == "MatchGameRoomStateType_MatchCompleted":
            logger.info(
                "Completed match event for unseen match %s. Recording metadata without reset.", match_id
            )
        else:
            if game_state.match_id is not None:
                logger.info(f"New match detected (ID: {match_id}). Resetting game state.")
                game_state.reset()
            else:
                logger.info("Binding initial match ID %s; retaining connection metadata", match_id)
            # A new live match: the previous game's result and end are history.
            game_state.note_game_identity(match_id)
            if connection_deck is not None:
                game_state.restore_connection_deck(connection_deck, match_id)
            else:
                game_state._awaiting_connection_match_id = match_id
            _deactivate_draft_state(f"new live match {match_id}")
        game_state.match_id = match_id
    elif (
        match_id
        and state_type != "MatchGameRoomStateType_MatchCompleted"
        and not game_state._connection_deck_metadata
        and not game_state.deck_cards
    ):
        # A Full GameState may supply matchID before the room and connection.
        game_state._awaiting_connection_match_id = match_id

    if seat_id is not None:
        # Use System (2) priority for match messages. This will be ignored if
        # the user already manually forced a seat via F8.
        game_state.set_local_seat_id(seat_id, source=2)
        logger.info(f"Captured local seat ID {seat_id} from match message")

    # ── Match format and event tracking ──
    # Arena puts the event on each reserved player, not the room config.
    event_id = (
        game_room_config.get("eventId")
        or room_info.get("eventId")
        or event_payload.get("eventId")
        or payload.get("eventId")
        or next((p.get("eventId") for p in participants if isinstance(p, dict) and p.get("eventId")), "")
    )
    if event_id:
        game_state.event_id = str(event_id)
        clean_fmt = str(event_id).replace("_", " ").replace("Play ", "").strip()
        game_state.format_name = clean_fmt
        if match_id:
            _match_event_ids[str(match_id)] = str(event_id)

    # ── Opponent name tracking ──
    opponent_name = select_opponent_name(participants, seat_id, local_user_id)
    if opponent_name:
        game_state.opponent_name = opponent_name

    game_state.record_player_names(match_id or game_state.match_id, participants)

    # ── Match result detection (from finalMatchResult) ──
    # MTGA sends this in MatchGameRoomStateChangedEvent when the match ends.
    results = room_info.get("finalMatchResult", {}).get("resultList", []) or event_payload.get(
        "finalMatchResult", {}
    ).get("resultList", [])

    if match_id and (
        state_type == "MatchGameRoomStateType_MatchCompleted"
        or any(
            row.get("scope") == "MatchScope_Match"
            and (
                str(row.get("result", "")).lower()
                in {"draw", "win", "loss", "resulttype_draw", "resulttype_win", "resulttype_loss"}
                or isinstance(row.get("winningTeamId"), int)
                and row["winningTeamId"] > 0
            )
            for row in results
        )
    ):
        global _completed_match_for_navigation
        if _completed_match_for_navigation.get("match_id") != match_id:
            # MatchCompleted's gameRoomConfig holds only matchId/reservedPlayers
            # and game state has usually been reset by then (2026-10-04 23:58):
            # use the event recorded when this match started.
            match_event = (
                game_state.event_id
                or _match_event_ids.get(str(match_id))
                or _match_event_from_log(str(match_id))
            )
            selection = _queue_selection_for_event(match_event) if match_event else None
            _completed_match_for_navigation = {
                "match_id": match_id,
                "event_id": match_event,
                # Requeue must reuse this deck; Recently Played order is not trusted.
                "deck_name": (selection or {}).get("deck_name", ""),
                "deck_id": (selection or {}).get("deck_id", ""),
                "completed_at": time.time(),
                "match_complete": True,
            }
        # Use Arena's time to distinguish a new quick match from old log replay.
        stamp = payload.get("timestamp")
        if str(stamp).isdigit() and len(str(stamp)) == 13:
            _completed_match_for_navigation["arena_completed_at"] = int(stamp) / 1000
    if results:
        # Always resolved, even after the game-end result: finalMatchResult is
        # authoritative and corrects an inferred one (2026-10-19: a stale
        # last_game_result made every later MatchCompleted skip this).
        # IntermissionReq resets live identity and take_game_end consumes its
        # snapshot. Keep the finished game's small identity record until the
        # next game starts; never borrow a different match's seat/team.
        ended = game_state.last_ended_game() or {}
        same_ended_match = bool(ended) and (match_id is None or ended.get("match_id") == match_id)
        ended_identity = ended if same_ended_match else {}
        snapshot = game_state._pre_reset_snapshot or {}
        if match_id is not None and snapshot.get("match_id") != match_id:
            snapshot = {}
        our_seat = seat_id or ended_identity.get("local_seat_id") or snapshot.get("local_seat_id")
        if our_seat is None and not ended:
            our_seat = game_state.local_seat_id

        our_team = team_id
        if our_team is None and our_seat is not None:
            our_team = next(
                (p.get("teamId") for p in participants if p.get("systemSeatId") == our_seat), None
            )
        if our_team is None and our_seat == ended_identity.get("local_seat_id"):
            our_team = ended_identity.get("local_team_id")
        if our_team is None and not ended:
            our_team = game_state.get_local_team_id()
        if our_team is None:
            for player in snapshot.get("players", []):
                if player.get("seat_id") == our_seat:
                    our_team = player.get("team_id")
                    break

        # Session reviews require the MATCH outcome; game corrections below
        # deliberately choose game scope and cannot be used for BO3 streaks.
        from arenamcp.loss_streak import resolve_match_result

        match_outcome = resolve_match_result(results, our_seat, our_team)
        if match_id and match_outcome:
            game_state._loss_review_final_result = (match_id, match_outcome)

        # The resultList holds every game of the match: describe the game that
        # just ended (the last one), not game 1 of a Bo3.
        ended_game_number = (
            ended.get("game_number")
            if match_id is None or ended.get("match_id") in (None, match_id)
            else None
        )
        for result_row in result_rows_for_game(results, ended_game_number):
            scope = result_row.get("scope", "")
            resolved: str | None = None
            winning_team_id = result_row.get("winningTeamId")
            row_seat_id = result_row.get("seatId")
            result_str = str(result_row.get("result", "") or "")

            if "Draw" in result_str:
                resolved = "draw"
            elif winning_team_id is not None and our_team is not None:
                resolved = "win" if winning_team_id == our_team else "loss"
            elif row_seat_id is not None and our_seat is not None:
                if "Win" in result_str:
                    resolved = "win" if row_seat_id == our_seat else "loss"
                elif "Loss" in result_str:
                    resolved = "loss" if row_seat_id == our_seat else "win"

            if resolved:
                logger.info(
                    "Match result from finalMatchResult: %s (scope=%s, seat=%s, team=%s)",
                    resolved,
                    scope or "unknown",
                    our_seat,
                    our_team,
                )
                # Attached to this match's game end, never to whatever game
                # the bare event would be read against.
                outcome = game_state.apply_final_match_result(match_id, resolved)
                if outcome in ("corrected", "signalled"):
                    logger.info("Game-end event set from finalMatchResult (%s, match %s)", outcome, match_id)
                if state_type == "MatchGameRoomStateType_MatchCompleted" or scope == "MatchScope_Match":
                    mark_match_ended()
                break
        else:
            logger.warning(
                "finalMatchResult received but could not resolve local outcome "
                "(seat=%s, team=%s, results=%s)",
                our_seat,
                our_team,
                results,
            )


def start_watching() -> None:
    """Start watching the MTGA log file for game events.

    Creates and starts the watcher if not already running.
    Watcher feeds log chunks to the parser, which updates game_state and draft_state.
    Checks for saved match state to resume from if available.
    """
    global watcher
    if watcher is not None:
        logger.debug("Watcher already running")
        return

    # Wire up the game state event handler
    handler = create_game_state_handler(game_state)
    parser.register_handler("GreToClientEvent", handler)

    # Keep semantic input evidence before a later bug click, including a
    # request that has already cleared after the player manually recovered.
    from arenamcp.recovery_trace import install_recovery_trace

    install_recovery_trace(
        parser, lambda: {"match_id": game_state.match_id, "game_number": game_state.game_number}
    )

    # Wire up match creation handler to capture local seat ID
    parser.register_handler("MatchCreated", _handle_match_created)
    parser.register_handler("MatchGameRoomStateChangedEvent", _handle_match_created)
    parser.register_handler("ClientToMatchServiceMessage", _handle_match_created)
    parser.register_handler("EventSetDeckV3", _handle_queue_selection)
    parser.register_handler("EventCourse", lambda payload: get_course_tracker().observe(payload))
    parser.register_handler(
        "EventAiBotMatch", lambda payload: _handle_queue_selection(payload, "EventAiBotMatch")
    )

    # Wire up the draft handler as default to catch all draft events
    draft_handler = create_draft_handler(draft_state)
    parser.set_default_handler(draft_handler)

    # Check for saved match state to resume from
    resume_offset = None
    saved_state = load_match_state()
    if saved_state:
        # Validate log identity before trusting the saved offset
        # Use the watcher's resolved log path for comparison
        import os

        from arenamcp.watcher import (
            DEFAULT_LOG_PATH,
            _latest_match_id_from_tail,
            _normalize_log_path,
        )

        raw_log_path = os.environ.get("MTGA_LOG_PATH", DEFAULT_LOG_PATH)
        current_log_path = str(_normalize_log_path(raw_log_path))

        resume_decision = validate_log_identity(saved_state, current_log_path)
        logger.info(f"Resume decision: {resume_decision}")

        # Cross-check the saved match_id against the live log tail. If the
        # current Player.log already has a different match_id near the end,
        # the saved offset points into an older game we should not replay.
        saved_match_id = saved_state.get("match_id")
        live_tail_match_id: str | None = None
        tail_bytes = b""
        if saved_match_id:
            try:
                from pathlib import Path

                log_p = Path(current_log_path)
                if log_p.exists():
                    file_size = log_p.stat().st_size
                    read_size = min(file_size, 1 * 1024 * 1024)
                    with open(log_p, "rb") as fh:
                        fh.seek(max(0, file_size - read_size))
                        tail_bytes = fh.read(read_size)
                    live_tail_match_id = _latest_match_id_from_tail(tail_bytes)
            except OSError as e:
                logger.debug(f"Tail match scan failed (non-fatal): {e}")

        if saved_match_id and live_tail_match_id and live_tail_match_id != saved_match_id:
            logger.info(
                f"Discarding saved resume state: live tail match {live_tail_match_id} "
                f"differs from saved match {saved_match_id} "
                f"(saved offset would replay an older game)"
            )
            saved_state = None
        elif saved_match_id and _match_completed_in_tail(tail_bytes, saved_match_id):
            # 2026-10-19 09:53:35 / 10:06:23 (#29): a finished match saved as
            # "active" was resumed, re-recorded and its bundle overwritten.
            logger.info(
                f"Discarding saved resume state: match {saved_match_id} already completed in Player.log"
            )
            saved_state = None
        elif resume_decision in ("resume_same_session", "resume_no_identity"):
            resume_offset = saved_state.get("log_offset")
            if saved_state.get("local_seat_id") is not None:
                game_state.set_local_seat_id(saved_state["local_seat_id"], source=2)
            if saved_match_id:
                game_state.match_id = saved_match_id
            checkpoint = saved_state.get("checkpoint")
            if checkpoint and game_state.restore_checkpoint(checkpoint):
                logger.info(
                    f"Resuming match {saved_match_id} from offset {resume_offset} "
                    f"with restored checkpoint (turn {game_state.turn_info.turn_number}, "
                    f"{len(game_state.game_objects)} objects)"
                )
            else:
                logger.info(
                    f"Resuming match {saved_match_id} from offset {resume_offset} "
                    f"({resume_decision}, no checkpoint)"
                )
        elif resume_decision == "resume_append_mode_ambiguous":
            # Appendlog mode: allow resume but log a warning
            resume_offset = saved_state.get("log_offset")
            if saved_state.get("local_seat_id") is not None:
                game_state.set_local_seat_id(saved_state["local_seat_id"], source=2)
            if saved_match_id:
                game_state.match_id = saved_match_id
            checkpoint = saved_state.get("checkpoint")
            if checkpoint:
                game_state.restore_checkpoint(checkpoint)
            logger.warning(
                f"Resuming match {saved_match_id} "
                f"from offset {resume_offset} — appendlog mode suspected, "
                "offset may be stale"
            )
        else:
            # fresh_log_after_restart, resume_invalid_path, etc.
            logger.info(
                f"Discarding saved resume state: {resume_decision} "
                f"(match={saved_match_id}, "
                f"offset={saved_state.get('log_offset')})"
            )
            saved_state = None

    # Create and start the watcher
    watcher = MTGALogWatcher(
        callback=_process_log_chunk,
        resume_offset=resume_offset,
        resume_match_id=saved_state.get("match_id") if saved_state else None,
    )
    watcher.start()
    logger.info("Started MTGA log watcher")


def stop_watching() -> None:
    """Stop watching the MTGA log file."""
    global watcher
    if watcher is None:
        return
    watcher.stop()
    watcher = None
    logger.info("Stopped MTGA log watcher")


def poll_log() -> None:
    """Manually poll for new log content.

    Call this periodically as a backup when watchdog misses file events.
    """
    if watcher is not None:
        watcher.poll()


# Track card enrichment failures for bug reports
_enrichment_failures: list[dict[str, Any]] = []


def get_enrichment_failures() -> list[dict[str, Any]]:
    """Return recent card enrichment failures for bug reports."""
    return list(_enrichment_failures[-50:])


def enrich_with_oracle_text(grp_id: int) -> dict[str, Any]:
    """Look up card data and return enriched dict.

    Grp id 3 is Arena's face-down card (:func:`face_down_info`, ledger #123:
    read through the ability table it was "Double strike"). For a game
    object use :func:`card_object_info`.

    Delegates to the unified FallbackCardDatabase which tries sources in order:
    1. MTGJSON by arena_id (most complete, updated daily)
    2. MTGA local DB (has newest cards, tokens, digital-only)
    3. Scryfall (API fallback)

    The FallbackCardDatabase also performs cross-source enrichment: if a source
    returns a card without oracle_text, it checks remaining sources by name.

    Args:
        grp_id: MTGA arena_id for the card

    Returns:
        Dict with name, oracle_text, type_line, mana_cost if found,
        or minimal dict with just grp_id if lookup fails (graceful degradation).
    """
    if grp_id == 0:
        return {"grp_id": 0, "name": "Unknown", "oracle_text": "", "type_line": "", "mana_cost": ""}
    if grp_id == FACE_DOWN_GRP_ID:
        return face_down_info()

    card_db = _get_card_db()
    found = card_db.get_card_by_arena_id(grp_id)

    if found is not None:
        return {
            "grp_id": grp_id,
            "name": found.name or f"Unknown ({grp_id})",
            "oracle_text": found.oracle_text or "",
            "type_line": found.type_line or "",
            "mana_cost": found.mana_cost or "",
            "cmc": found.cmc,
            "colors": [color for color in found.colors if color in {"W", "U", "B", "R", "G"}],
            "power": found.power,
            "toughness": found.toughness,
            "rarity": found.rarity,
            "related_faces": found.related_faces,
            **({"single_face_source": False} if not single_face_source(found) else {}),
        }

    # Check if it's an ABILITY (e.g. on stack) via MTGA database
    ability_text = card_db.get_ability_text(grp_id)
    if ability_text:
        return {
            "grp_id": grp_id,
            "name": f"Ability (ID: {grp_id})",
            "oracle_text": ability_text,
            "type_line": "Ability",
            "mana_cost": "",
        }

    # All lookups failed -- record for diagnostics
    from datetime import datetime

    _enrichment_failures.append(
        {
            "timestamp": datetime.now().isoformat(),
            "grp_id": grp_id,
            "source": "all_lookups_failed",
        }
    )
    if len(_enrichment_failures) > 100:
        _enrichment_failures[:] = _enrichment_failures[-50:]
    return {
        "grp_id": grp_id,
        "name": f"Unknown (ID: {grp_id})",
        "oracle_text": "",
        "type_line": "",
        "mana_cost": "",
    }


def enrich_ability(grp_id: int, source_grp_id: int | None = None) -> dict[str, Any]:
    """Name and rules text of an ABILITY object (a trigger or activation on the stack).

    An ability's grp id is an *ability* id: looked up in the card table it can
    name an unrelated card. Ledger #88 (2026-10-19 c8ea2b6c): ability 92970,
    "Whenever you gain life, put a +1/+1 counter on CARDNAME." (Essence
    Channeler, Ajani's Pridemate, ...), is also card 92970, Deal Gone Bad, so
    every lifegain opponent showed a phantom "Deal Gone Bad" (-3/-3) on the
    stack and the concede check reasoned about it. The ability table is
    read instead and the object is named after its source card: "Essence
    Channeler ability".
    """
    text = ""
    try:
        text = str(_get_card_db().get_ability_text(int(grp_id)) or "") if grp_id else ""
    except Exception as exc:  # a broken DB never breaks serialization
        logger.debug("ability text lookup failed for %s: %s", grp_id, exc)
    source_name = ""
    if source_grp_id:
        source_name = str(enrich_with_oracle_text(int(source_grp_id)).get("name") or "")
        if is_unknown_card_name(source_name) or source_name.startswith(
            ("Card#", "Unknown (ID:", "Ability (ID:")
        ):
            source_name = ""
    return {
        "grp_id": grp_id,
        "name": f"{source_name} ability" if source_name else f"Ability (ID: {grp_id})",
        "oracle_text": text,
        "type_line": "Ability",
        "mana_cost": "",
    }


def _is_ability_kind(kind: Any) -> bool:
    """``object_kind`` (a GameObjectKind, its name, or the GRE's 'GameObjectType_Ability') is an ability."""
    value = str(getattr(kind, "name", kind) or "").upper()
    return value == "ABILITY" or value.endswith("_ABILITY")


# Arena's face-down card (CardTitleProvider.FACE_DOWN_GRPID = 3): a Morph, Disguise, Manifest or
# Cloak creature, a foretold card. Read through the ability table, id 3 is "Double strike".
FACE_DOWN_GRP_ID = 3
# ReasonFaceDown (GreProtobuf), by value: the face-down kinds worth naming.
_FACE_DOWN_REASONS = {
    2: "Morph",
    3: "Manifest",
    5: "Foretell",
    6: "Disguise",
    7: "Cloak",
    8: "Manifest Dread",
}


def face_down_reason_name(value: Any) -> str:
    """'Disguise' from the GRE's REASON value (6) or enum name ('ReasonFaceDown_Disguise'); '' otherwise."""
    number = _coerce_int(value)
    if number is not None:
        return _FACE_DOWN_REASONS.get(number, "")
    name = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", str(value or "").removeprefix("ReasonFaceDown_"))
    return name if name in _FACE_DOWN_REASONS.values() else ""


def is_face_down(obj: dict[str, Any]) -> bool:
    """A face-down object: the snapshot's ``face_down`` flag, or a card object with grp id 3."""
    if obj.get("face_down") or obj.get("isFacedown") or face_down_reason_name(obj.get("face_down_reason")):
        return True
    kind = obj.get("object_kind") or obj.get("object_type")
    return _coerce_int(obj.get("grp_id")) == FACE_DOWN_GRP_ID and not _is_ability_kind(kind)


def face_down_info(obj: dict[str, Any] | None = None) -> dict[str, Any]:
    """Name, type and rules text of a face-down object: never its grp id's ability text.

    2026-10-19 12:55 (match 17a32d51 T8-T13, ledger #123): a face-down
    Fugitive Codebreaker (grpId 3, isFacedown, ward {2}) was read as
    "Ability (ID: 3)" with "Double strike", so their clock counted a double
    striker ("dead in 2") and T13's Shock went at it. It is "Face-down 2/2
    (Disguise)"; its power and toughness stay the GRE object's, and its rules
    text is only the abilities the object itself has (``ability_grp_ids``:
    the disguise ward, a granted haste).
    """
    obj = obj or {}
    reason = face_down_reason_name(obj.get("face_down_reason"))
    types = " ".join(str(t) for t in obj.get("card_types") or []).lower()
    creature = "creature" in types or not types  # face down on the battlefield is a 2/2 creature
    creature = creature and reason != "Foretell"
    texts: list[str] = []
    for grp in obj.get("ability_grp_ids") or []:
        try:
            text = str(_get_card_db().get_ability_text(int(grp)) or "")
        except Exception as exc:  # a broken DB never breaks serialization
            logger.debug("ability text lookup failed for %s: %s", grp, exc)
            text = ""
        if text and text not in texts:
            texts.append(text)
    name = ("Face-down 2/2" if creature else "Face-down card") + (f" ({reason})" if reason else "")
    return {
        "grp_id": _coerce_int(obj.get("grp_id"), FACE_DOWN_GRP_ID),
        "name": name,
        "oracle_text": "\n".join(texts),
        "type_line": "Creature" if creature else "",
        "mana_cost": "",
    }


def card_object_info(obj: dict[str, Any]) -> dict[str, Any]:
    """:func:`enrich_with_oracle_text` for a game object that is no ability: a face-down one is
    :func:`face_down_info`, and a CARD object is never named from the ability table (ledger #123)."""
    if is_face_down(obj):
        return face_down_info(obj)
    grp_id = _coerce_int(obj.get("grp_id"), 0) or 0
    info = enrich_with_oracle_text(grp_id)
    kind = str(getattr(obj.get("object_kind"), "name", obj.get("object_kind")) or "").upper()
    if kind in ("CARD", "GAMEOBJECTTYPE_CARD") and str(info.get("type_line") or "") == "Ability":
        return {**info, "name": f"Unknown ({grp_id})", "oracle_text": "", "type_line": ""}
    return info


def _parent_grp_id(parent_instance_id: Any, lookup: dict[int, dict[str, Any]] | None = None) -> int | None:
    """The grp id of an ability's source object: the snapshot's objects first, then the live map."""
    parent_id = _coerce_int(parent_instance_id)
    if parent_id is None:
        return None
    parent = (lookup or {}).get(parent_id)
    if parent is not None and _coerce_int(parent.get("grp_id")):
        return None if is_face_down(parent) else _coerce_int(parent.get("grp_id"))
    parent_obj = (getattr(game_state, "game_objects", None) or {}).get(parent_id)
    return _coerce_int(getattr(parent_obj, "grp_id", None)) or None


def _serialize_game_object(obj) -> dict[str, Any]:
    """Serialize a GameObject with oracle text enrichment.

    For abilities on the stack (objects with parent_instance_id), resolves the
    source card to provide context about what triggered or activated. An
    ability's own name and text come from the ability table (``enrich_ability``).
    """
    parent_obj = (
        game_state.game_objects.get(obj.parent_instance_id) if obj.parent_instance_id is not None else None
    )
    serialized = obj.to_dict()
    hidden = is_face_down(serialized)
    hidden_parent = parent_obj is not None and is_face_down(parent_obj.to_dict())
    if hidden:
        enriched = face_down_info(serialized)
    elif _is_ability_kind(getattr(obj, "object_kind", None)):
        enriched = enrich_ability(obj.grp_id, parent_obj.grp_id if parent_obj and not hidden_parent else None)
    else:
        enriched = enrich_with_oracle_text(obj.grp_id)

    # Resolve source card for abilities (triggered/activated abilities on stack)
    source_card = None
    if obj.parent_instance_id is not None and not hidden:
        if parent_obj and not hidden_parent:
            source_enriched = enrich_with_oracle_text(parent_obj.grp_id)
            source_card = {
                "instance_id": parent_obj.instance_id,
                "grp_id": parent_obj.grp_id,
                "name": source_enriched["name"],
                "oracle_text": source_enriched["oracle_text"],
            }
            # If the ability name is unknown, label it with the source
            if is_unknown_card_name(enriched["name"]):
                enriched["name"] = f"Ability of {source_enriched['name']}"

    name = enriched.get("name") or f"Unknown ({obj.grp_id})"
    type_line = enriched.get("type_line") or ""
    if is_unknown_card_name(name):
        basics = {"Forest", "Island", "Swamp", "Mountain", "Plains"}
        matching = basics.intersection(obj.subtypes)
        if len(matching) == 1:
            name = list(matching)[0]
            type_line = f"Basic Land — {name}"

    result = {
        "instance_id": obj.instance_id,
        "grp_id": obj.grp_id,
        "name": name,
        "oracle_text": enriched.get("oracle_text") or "",
        "type_line": type_line,
        "mana_cost": enriched.get("mana_cost") or "",
        "owner_seat_id": obj.owner_seat_id,
        "controller_seat_id": obj.controller_seat_id,
        "power": obj.power,
        "toughness": obj.toughness,
        "is_tapped": obj.is_tapped,
        "turn_entered_battlefield": obj.turn_entered_battlefield,
    }

    if source_card:
        result["source_card"] = source_card

    if hidden:
        result["face_down"] = True
    for key in ("chosen_player_links", "protection_from_players"):
        if serialized.get(key):
            result[key] = serialized[key]

    if not hidden and not (single_face_source(enriched) and single_face_source(serialized)):
        result["single_face_source"] = False
    return result


def _coerce_int(value: Any, default: int | None = None) -> int | None:
    """Best-effort integer coercion for mixed GRE / JSON payloads."""
    try:
        if value is None:
            return default
        return int(value)
    except (TypeError, ValueError):
        return default


def _copy_list(value: Any) -> list[Any]:
    """Return a shallow-copied list for scalar-or-list GRE fields."""
    if value is None:
        return []
    if isinstance(value, list):
        return list(value)
    if isinstance(value, tuple):
        return list(value)
    return [value]


def _normalize_object_kind(raw_kind: Any, fallback_kind: str = "UNKNOWN") -> str:
    kind = str(raw_kind or fallback_kind or "UNKNOWN")
    return kind.upper()


def _token_creator_facts(obj: dict[str, Any]) -> dict[str, Any]:
    """``token_creator`` (name), ``token_creator_id`` and ``token_expires`` of a token, or {}.

    Ledger #185 (match 4d934402 T11): Lagomos's Elemental and Urabrask's Forge's
    Horror are sacrificed at the next end step by the abilities that made them;
    the tokens' own text is "Trample / Haste". The creating ability's text (the
    TokenCreated affector, ``token_creator_ability_grp_id``) decides, else the
    creator card's (``token_source_grp_id``, the token's objectSourceGrpId).
    """
    from arenamcp.token_lifetime import token_expiry

    ability = _coerce_int(obj.get("token_creator_ability_grp_id"), 0) or 0
    source = _coerce_int(obj.get("token_source_grp_id"), 0) or 0
    creator_id = _coerce_int(obj.get("token_creator_id"), 0) or 0
    if not (ability or source):
        return {}
    facts: dict[str, Any] = {}
    text = ""
    try:
        if ability:
            text = str(_get_card_db().get_ability_text(ability) or "")
        source_info = enrich_with_oracle_text(source) if source else {}
    except Exception as exc:  # a broken DB never breaks serialization
        logger.debug("token creator lookup failed for %s/%s: %s", ability, source, exc)
        source_info = {}
    name = str(source_info.get("name") or "")
    if (
        name
        and not is_unknown_card_name(name)
        and not name.startswith(("Card#", "Unknown (ID:", "Ability (ID:"))
    ):
        facts["token_creator"] = name
    if creator_id:
        facts["token_creator_id"] = creator_id
    expires = token_expiry(text or str(source_info.get("oracle_text") or ""))
    if expires:
        facts["token_expires"] = expires
    return facts


def _copy_identity_visibility(result, *sources):
    """Keep both log and bridge restrictions when the two projections disagree."""
    public = ("public", "Public", "Visibility_Public")
    for source in sources:
        visibility = source.get("visibility")
        if visibility is not None:
            if visibility not in public or (
                result.get("visibility") is None and source.get("grp_id") == result.get("grp_id")
            ):
                result["visibility"] = visibility if isinstance(visibility, str) else "unknown"
        if "identity_known" in source and source["identity_known"] is not True:
            result["identity_known"] = False
        if source.get("face_down") or source.get("isFacedown") or source.get("face_down_reason"):
            result["face_down"] = True
        if any(
            source.get(k)
            for k in ("generated", "is_copy", "copied_from_grp_id", "is_token", "token_creator_id")
        ) or any(
            source.get(k) not in (None, 0, result.get("grp_id")) for k in ("base_grp_id", "original_grp_id")
        ):
            result["generated"] = True


def _serialize_snapshot_obj(obj: dict[str, Any]) -> dict[str, Any]:
    """Serialize a published-snapshot object with oracle text enrichment.

    An ability is named from the ability table after its source (``enrich_ability``).
    """
    grp_id = int(obj.get("grp_id", 0) or 0)
    if not is_face_down(obj) and _is_ability_kind(obj.get("object_kind")):
        enriched = enrich_ability(grp_id, _parent_grp_id(obj.get("parent_instance_id")))
    else:
        enriched = card_object_info(obj)
    name = enriched.get("name") or f"Unknown ({grp_id})"
    type_line = enriched.get("type_line") or ""
    subtypes = obj.get("subtypes", [])
    if is_unknown_card_name(name):
        basics = {"Forest", "Island", "Swamp", "Mountain", "Plains"}
        matching = basics.intersection(subtypes)
        if len(matching) == 1:
            name = list(matching)[0]
            type_line = f"Basic Land — {name}"

    result = {
        "instance_id": obj.get("instance_id"),
        "grp_id": grp_id,
        "name": name,
        "oracle_text": enriched.get("oracle_text") or "",
        "type_line": type_line,
        "mana_cost": enriched.get("mana_cost") or "",
        "owner_seat_id": obj.get("owner_seat_id"),
        "controller_seat_id": obj.get("controller_seat_id"),
        "power": obj.get("power"),
        "toughness": obj.get("toughness"),
        "is_tapped": obj.get("is_tapped", False),
        "turn_entered_battlefield": obj.get("turn_entered_battlefield", -1),
        "is_attacking": obj.get("is_attacking", False),
        "is_blocking": obj.get("is_blocking", False),
        "card_types": obj.get("card_types", []),
        "subtypes": subtypes,
        "object_kind": obj.get("object_kind", "UNKNOWN"),
        "counters": obj.get("counters", {}),
    }
    if obj.get("parent_instance_id") is not None:
        result["parent_instance_id"] = obj.get("parent_instance_id")
    # ── Phase 1 turbo-charge fields (only include when set) ──
    for key in (
        "modified_power",
        "modified_toughness",
        "modified_cost",
        "modified_colors",
        "modified_types",
        "modified_name",
        "granted_abilities",
        "keywords",
        "ability_grp_ids",
        "chosen_player_links",
        "protection_from_players",
        "removed_abilities",
        "damaged_this_turn",
        "damage",
        "crewed_this_turn",
        "saddled_this_turn",
        "is_phased_out",
        "class_level",
        "copied_from_grp_id",
        "targeting",
        "color_production",
        # Log-derived combat and attachment facts (bridge cards carry the same keys).
        "attack_target_id",
        "summoning_sickness",
        "attached_to_id",
        "face_down",
        "face_down_reason",
        # #112: a Room's door state (is_room always set with it by gamestate).
        "is_room",
        "door_token_seen",
    ):
        val = obj.get(key)
        if val:  # Only include truthy values
            result[key] = copy.deepcopy(val)
    # An attacker's blocked / unblocked fate (False matters: Sneak returns an unblocked one).
    if obj.get("is_blocked") is not None:
        result["is_blocked"] = bool(obj["is_blocked"])
    # #112: multi-face cards (Rooms) keep face 2's text in related_faces — without it
    # consumers only see face 1's oracle_text and miss the door's promised token.
    if enriched.get("related_faces"):
        result["related_faces"] = copy.deepcopy(enriched["related_faces"])
    result.update(_token_creator_facts(obj))
    _copy_identity_visibility(result, obj)
    if not is_face_down(result) and not (single_face_source(enriched) and single_face_source(obj)):
        result["single_face_source"] = False
    return result


def _build_snapshot_object_lookup(zones: dict[str, Any]) -> dict[int, dict[str, Any]]:
    """Index current snapshot objects by instance id for bridge overlay fallbacks."""
    lookup: dict[int, dict[str, Any]] = {}
    for zone_name in ("battlefield", "my_hand", "graveyard", "stack", "exile", "command"):
        for obj in zones.get(zone_name, []) or []:
            instance_id = _coerce_int(obj.get("instance_id"))
            if instance_id is not None:
                lookup[instance_id] = obj
    return lookup


def _serialize_bridge_card(
    card: dict[str, Any],
    snapshot_lookup: dict[int, dict[str, Any]],
) -> dict[str, Any]:
    """Normalize a bridge card payload to the public server schema."""
    instance_id = _coerce_int(card.get("instance_id"))
    fallback = snapshot_lookup.get(instance_id, {}) if instance_id is not None else {}

    fallback_grp_id = _coerce_int(fallback.get("grp_id"), 0) or 0
    grp_id = _coerce_int(card.get("grp_id"), fallback_grp_id) or 0
    face_down = is_face_down(card) or is_face_down(fallback)
    conflicting_print = bool(fallback_grp_id and grp_id != fallback_grp_id)
    printed_fallback = {} if face_down or conflicting_print else fallback
    if not face_down and _is_ability_kind(card.get("object_type") or fallback.get("object_kind")):
        parent_id = card.get("parent_instance_id", fallback.get("parent_instance_id"))
        enriched = enrich_ability(grp_id, _parent_grp_id(parent_id, snapshot_lookup))
    else:
        enriched = card_object_info(
            {
                "grp_id": grp_id,
                "object_kind": card.get("object_type") or fallback.get("object_kind"),
                "face_down": face_down,
                "face_down_reason": card.get("face_down_reason") or fallback.get("face_down_reason"),
                "card_types": card.get("card_types") or fallback.get("card_types"),
                "ability_grp_ids": (
                    card["ability_grp_ids"]
                    if card.get("ability_grp_ids") is not None
                    else fallback.get("ability_grp_ids")
                ),
            }
        )

    name = enriched.get("name") or printed_fallback.get("name") or f"Unknown ({grp_id})"
    type_line = enriched.get("type_line") or printed_fallback.get("type_line") or ""
    subtypes = _copy_list(card.get("subtypes") or printed_fallback.get("subtypes"))
    if is_unknown_card_name(name):
        basics = {"Forest", "Island", "Swamp", "Mountain", "Plains"}
        matching = basics.intersection(subtypes)
        if len(matching) == 1:
            name = list(matching)[0]
            type_line = f"Basic Land — {name}"

    result = {
        "instance_id": instance_id,
        "grp_id": grp_id,
        "name": name,
        "oracle_text": enriched.get("oracle_text") or printed_fallback.get("oracle_text") or "",
        "type_line": type_line,
        "mana_cost": enriched.get("mana_cost") or printed_fallback.get("mana_cost") or "",
        "owner_seat_id": _coerce_int(card.get("owner_id"), fallback.get("owner_seat_id")),
        "controller_seat_id": _coerce_int(card.get("controller_id"), fallback.get("controller_seat_id")),
        "power": _coerce_int(card.get("power"), fallback.get("power")),
        "toughness": _coerce_int(card.get("toughness"), fallback.get("toughness")),
        "is_tapped": bool(card.get("is_tapped", fallback.get("is_tapped", False))),
        "turn_entered_battlefield": _coerce_int(fallback.get("turn_entered_battlefield"), -1),
        "is_attacking": bool(card.get("is_attacking", fallback.get("is_attacking", False))),
        "is_blocking": bool(card.get("is_blocking", fallback.get("is_blocking", False))),
        "card_types": _copy_list(card.get("card_types") or fallback.get("card_types")),
        "subtypes": subtypes,
        "object_kind": _normalize_object_kind(
            card.get("object_type"), fallback.get("object_kind", "UNKNOWN")
        ),
        "counters": dict(
            card["counters"] if isinstance(card.get("counters"), dict) else fallback.get("counters") or {}
        ),
    }

    if card.get("parent_instance_id") is not None or fallback.get("parent_instance_id") is not None:
        result["parent_instance_id"] = _coerce_int(
            card.get("parent_instance_id"),
            fallback.get("parent_instance_id"),
        )

    targeting = _copy_list(card.get("target_ids") or fallback.get("targeting"))
    if targeting:
        result["targeting"] = [value for value in targeting if value is not None]
    if fallback.get("is_blocked") is not None and result["is_attacking"]:
        result["is_blocked"] = bool(fallback["is_blocked"])

    for key in (
        "modified_power",
        "modified_toughness",
        "modified_cost",
        "modified_colors",
        "modified_types",
        "modified_name",
        "granted_abilities",
        "keywords",
        "ability_grp_ids",
        "chosen_player_links",
        "protection_from_players",
        "removed_abilities",
        "damaged_this_turn",
        "crewed_this_turn",
        "saddled_this_turn",
        "is_phased_out",
        "class_level",
        "copied_from_grp_id",
        "color_production",
        # #112: a Room's door state lives on the GameState snapshot fallback.
        "is_room",
        "door_token_seen",
    ):
        # The live bridge wins when it reports a field, including empty
        # collections/False/zero that clear an old log effect. Missing or
        # unknown fields still use the log for older bridge versions.
        value = card.get(key)
        if value is None:
            value = fallback.get(key)
        if value is not None:
            result[key] = copy.deepcopy(value)

    if card.get("loyalty") is not None:
        result["loyalty"] = _coerce_int(card.get("loyalty"))
    if card.get("defense") is not None:
        result["defense"] = _coerce_int(card.get("defense"))
    if card.get("damage") is not None:
        result["damage"] = _coerce_int(card.get("damage"))
    if card.get("attack_target_id") is not None:
        result["attack_target_id"] = _coerce_int(card.get("attack_target_id"))

    colors = _copy_list(card.get("colors") or fallback.get("colors"))
    if colors:
        result["colors"] = colors

    color_production = _copy_list(card.get("color_production"))
    if color_production:
        result["color_production"] = color_production

    attached_to_id = _coerce_int(card.get("attached_to_id"))
    if attached_to_id:
        result["attached_to_id"] = attached_to_id

    attached_with_ids = _copy_list(card.get("attached_with_ids"))
    if attached_with_ids:
        result["attached_with_ids"] = [value for value in attached_with_ids if value is not None]

    _copy_identity_visibility(result, card, fallback)
    if card.get("summoning_sickness"):
        result["summoning_sickness"] = True
    if card.get("revealed_to_opponent"):
        result["revealed_to_opponent"] = True
    if face_down:
        result["face_down"] = True
        reason = card.get("face_down_reason") or fallback.get("face_down_reason")
        if reason:
            result["face_down_reason"] = reason
    for key in ("is_copy", "copied_from_grp_id", "base_grp_id", "original_grp_id", "is_token"):
        if card.get(key) is not None:
            result[key] = card[key]
    # The token's creator is a log fact (ledger #185).
    result.update(_token_creator_facts(fallback))
    # #112: multi-face cards (Rooms) keep face 2's text in related_faces — without it
    # consumers only see face 1's oracle_text and miss the door's promised token.
    if enriched.get("related_faces"):
        result["related_faces"] = copy.deepcopy(enriched["related_faces"])

    if not face_down and (
        conflicting_print or not all(single_face_source(view) for view in (enriched, card, fallback))
    ):
        result["single_face_source"] = False
    return result


def _normalize_bridge_turn(bridge_turn: dict[str, Any], fallback_turn: dict[str, Any]) -> dict[str, Any]:
    """Map the bridge turn payload into the public server turn schema."""
    turn = {
        "turn_number": _coerce_int(bridge_turn.get("turn_number"), fallback_turn.get("turn_number", 0)) or 0,
        "active_player": _coerce_int(bridge_turn.get("active_player"), fallback_turn.get("active_player", 0))
        or 0,
        "priority_player": _coerce_int(
            bridge_turn.get("deciding_player", bridge_turn.get("priority_player")),
            fallback_turn.get("priority_player", 0),
        )
        or 0,
        "phase": bridge_turn.get("phase") or fallback_turn.get("phase", ""),
        "step": bridge_turn.get("step") or fallback_turn.get("step", ""),
        "pending_combat_steps": list(fallback_turn.get("pending_combat_steps", [])),
    }
    stage = bridge_turn.get("stage")
    if stage:
        turn["stage"] = stage
    return turn


def _normalize_bridge_players(
    bridge_players: list[dict[str, Any]],
    snapshot_players: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Merge bridge player data over the published snapshot players list."""
    snapshot_by_seat = {
        _coerce_int(player.get("seat_id")): dict(player)
        for player in snapshot_players
        if _coerce_int(player.get("seat_id")) is not None
    }

    normalized: list[dict[str, Any]] = []
    for player in bridge_players:
        seat_id = _coerce_int(player.get("seat_id"))
        merged = dict(snapshot_by_seat.get(seat_id, {}))
        if seat_id is not None:
            merged["seat_id"] = seat_id
        if player.get("life_total") is not None:
            merged["life_total"] = _coerce_int(player.get("life_total"), merged.get("life_total", 0)) or 0
        if "is_local" in player:
            merged["is_local"] = bool(player.get("is_local"))

        if isinstance(player.get("counters"), dict):
            merged["counters"] = dict(player["counters"])
        mana_pool = player.get("mana_pool")
        if isinstance(mana_pool, dict):
            merged["mana_pool"] = dict(mana_pool)
        elif "mana_pool" not in merged:
            merged["mana_pool"] = {}

        for key in ("status", "mulligan_count", "timeout_count", "team_id", "lands_played"):
            if player.get(key) is not None:
                merged[key] = copy.deepcopy(player.get(key))

        if player.get("commander_ids"):
            merged["commander_ids"] = list(player.get("commander_ids", []))
        if player.get("dungeon"):
            merged["dungeon"] = copy.deepcopy(player.get("dungeon"))
        if player.get("designations"):
            merged["designations"] = list(player.get("designations", []))

        normalized.append(merged)

    return normalized


def _derive_seat_ids(
    bridge_state: dict[str, Any],
    players: list[dict[str, Any]],
    fallback_local_seat_id: int | None,
    fallback_opponent_seat_id: int | None,
) -> tuple[int | None, int | None]:
    """Derive local/opponent seat ids from bridge state with snapshot fallback."""
    local_seat_id = _coerce_int(bridge_state.get("local_seat_id"), fallback_local_seat_id)
    opponent_seat_id = _coerce_int(bridge_state.get("opponent_seat_id"), fallback_opponent_seat_id)

    if local_seat_id is None:
        for player in players:
            if player.get("is_local"):
                local_seat_id = _coerce_int(player.get("seat_id"))
                if local_seat_id is not None:
                    break

    if opponent_seat_id is None:
        for player in players:
            seat_id = _coerce_int(player.get("seat_id"))
            if seat_id is not None and seat_id != local_seat_id:
                opponent_seat_id = seat_id
                break

    return local_seat_id, opponent_seat_id


def controlled_turn_state(players: list[dict], turn: dict, local_seat_id: int | None) -> dict[str, bool]:
    """Who is controlling whose turn (Emrakul, the Promised End / Mindslaver).

    Player.log's PlayerInfo.controllerSeatId names another seat while that
    seat controls this player's turn, and turnInfo.decisionPlayer names
    whose decision the pending request is.
    """
    opponent_controlled = False
    local_controlled = False
    opponent_seats: set[int] = set()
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


def _build_public_zones(
    *,
    battlefield: list[dict[str, Any]],
    hand: list[dict[str, Any]],
    graveyard: list[dict[str, Any]],
    stack: list[dict[str, Any]],
    exile: list[dict[str, Any]],
    command: list[dict[str, Any]],
    opponent_hand_count: Any,
    library_count: Any,
    library_count_source: str = "",
    local_graveyard: list[dict[str, Any]] | None = None,
    opponent_graveyard: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build the nested zones payload used by older consumers."""
    observed_count = observed_library_count(
        {"library_count": library_count, "library_count_source": library_count_source}
    )
    zones = {
        "battlefield": battlefield,
        "my_hand": hand,
        "hand": hand,
        "graveyard": graveyard,
        "stack": stack,
        "exile": exile,
        "command": command,
        "opponent_hand_count": opponent_hand_count,
        "library_count": observed_count if observed_count is not None else "?",
        "library_count_source": library_count_source if observed_count is not None else "unknown",
    }
    if local_graveyard is not None:
        zones["local_graveyard"] = local_graveyard
    if opponent_graveyard is not None:
        zones["opponent_graveyard"] = opponent_graveyard
    return zones


def _serialize_revealed_cards(entries: Any) -> list[dict[str, Any]]:
    """Publish the log's revealed opponent-hand cards as {instance_id, grp_id, name, zone}."""
    revealed = []
    for entry in _copy_list(entries):
        if not isinstance(entry, dict):
            continue
        grp_id = _coerce_int(entry.get("grp_id"), 0) or 0
        if not grp_id:
            continue
        name = str(entry.get("name") or "")
        if not name or name.startswith("Card#") or is_unknown_card_name(name):
            name = enrich_with_oracle_text(grp_id).get("name") or name or f"Unknown ({grp_id})"
        revealed.append(
            {
                "instance_id": _coerce_int(entry.get("instance_id")),
                "grp_id": grp_id,
                "name": name,
                "zone": str(entry.get("zone") or "hand"),
            }
        )
    return revealed


def _get_bridge_overlay(
    fallback_turn: dict[str, Any],
    fallback_players: list[dict[str, Any]],
    fallback_zones: dict[str, Any],
    fallback_local_seat_id: int | None,
    fallback_opponent_seat_id: int | None,
    log_game_state_id: int = 0,
) -> dict[str, Any]:
    """Return bridge-authoritative visible state that can safely overlay the snapshot.

    The bridge reads ``GameManager.CurrentGameState``: the state MTGA's
    playback is showing, which trails the GRE (``LatestGameState``) through
    turn-change and draw animations. A bridge state older than what the log
    has parsed is not overlaid (bug_20261012_225437, 22:54:49: the log had
    turn 7 Main 1 at gameStateId 130 while the bridge still showed turn 6 at
    the opponent's Main 1; the planner read "opponent's turn" and passed our
    whole Main 1 with a land, The Ooze and Mutagen payable).
    """
    try:
        from arenamcp.gre_bridge import get_bridge
    except Exception:
        return {}

    bridge = get_bridge()
    bridge_state = bridge.get_game_state()
    # A cached board from a disconnected/replaced process is never authoritative.
    if not getattr(bridge, "connected", False):
        return {"bridge_connected": False, "_bridge_connected": False}

    overlay = {
        "bridge_connected": bool(getattr(bridge, "connected", False)),
    }

    if not bridge_state:
        return overlay

    log_turn = _coerce_int(fallback_turn.get("turn_number"), 0) or 0

    def _is_bridge_behind(state: dict[str, Any]) -> tuple[bool, dict[str, Any], int, int]:
        turn_raw = state.get("turn") if isinstance(state.get("turn"), dict) else {}
        # Windows puts the id at the top level, the Mac adapter inside "turn" (compared here
        # only: the autopilot's window checks treat _bridge_game_state_id as authoritative).
        gsid_raw = state.get("game_state_id")
        if gsid_raw is None:
            gsid_raw = turn_raw.get("game_state_id")
        has_gsid = gsid_raw is not None and _coerce_int(gsid_raw, None) is not None
        gsid = _coerce_int(gsid_raw, 0) or 0
        turn_num_raw = turn_raw.get("turn_number")
        has_turn = turn_num_raw is not None and _coerce_int(turn_num_raw, None) is not None
        turn_num = _coerce_int(turn_num_raw, 0) or 0
        behind = (has_gsid and log_game_state_id and gsid < log_game_state_id) or (
            has_turn and log_turn and turn_num < log_turn
        )
        return bool(behind), turn_raw, gsid, turn_num

    behind, bridge_turn_raw, bridge_game_state_id, bridge_turn = _is_bridge_behind(bridge_state)
    if behind:
        try:
            refreshed = bridge.get_game_state(force=True)
        except TypeError:
            refreshed = None
        if isinstance(refreshed, dict) and refreshed and refreshed.get("ok") is not False:
            bridge_state = refreshed
            behind, bridge_turn_raw, bridge_game_state_id, bridge_turn = _is_bridge_behind(bridge_state)
    if behind:
        logger.debug(
            "Bridge state behind the log (gameStateId %s < %s, turn %s vs %s); keeping the log's board",
            bridge_game_state_id,
            log_game_state_id,
            bridge_turn,
            log_turn,
        )
        overlay["_bridge_state_stale"] = True
        return overlay

    # Mac reflection bounds VisibleCards, while TotalCardCount is read separately.
    # Never replace the log's complete public board with a truncated or missing
    # bridge read: missing late objects can erase permanents or controller seats.
    public_zones = bridge_state.get("zones")
    battlefield_zone = public_zones.get("battlefield") if isinstance(public_zones, dict) else None
    fallback_bf = fallback_zones.get("battlefield") if isinstance(fallback_zones, dict) else None
    fallback_has_bf = any(
        isinstance(card, dict) and card.get("object_kind") != "ABILITY" for card in (fallback_bf or [])
    )
    if not isinstance(battlefield_zone, dict):
        if fallback_has_bf or log_game_state_id > 0:
            logger.debug("Bridge state missing battlefield zone; keeping the log's board")
            overlay["_bridge_state_incomplete"] = True
            return overlay
    else:
        total = battlefield_zone.get("total_count")
        visible = battlefield_zone.get("cards")
        visible_count = sum(isinstance(card, dict) for card in visible) if isinstance(visible, list) else 0
        missing_when_log_has_bf = visible_count == 0 and total is None and fallback_has_bf
        if (
            not isinstance(visible, list)
            or (type(total) is int and total > visible_count)
            or missing_when_log_has_bf
        ):
            logger.debug(
                "Bridge battlefield incomplete (%s/%s objects); keeping the log's board",
                visible_count,
                total,
            )
            overlay["_bridge_state_incomplete"] = True
            return overlay

    snapshot_lookup = _build_snapshot_object_lookup(fallback_zones)
    overlay["bridge_connected"] = True
    # The log can omit the live match id after reset or a startup at EOF. Only
    # the id read from this same visible board can bind it to the finished room.
    finished = getattr(watcher, "idle_completed_match_id", None)
    if finished and bridge_state.get("visible_match_id") == finished:
        overlay["_bridge_match_finished"] = True

    bridge_players = [
        player for player in _copy_list(bridge_state.get("players")) if isinstance(player, dict)
    ]
    normalized_players = _normalize_bridge_players(bridge_players, fallback_players) if bridge_players else []
    local_seat_id, opponent_seat_id = _derive_seat_ids(
        bridge_state,
        normalized_players or fallback_players,
        fallback_local_seat_id,
        fallback_opponent_seat_id,
    )

    bridge_zones = bridge_state.get("zones") if isinstance(bridge_state.get("zones"), dict) else {}

    def _bridge_zone_cards(name: str) -> list[dict[str, Any]]:
        zone = bridge_zones.get(name, {})
        if not isinstance(zone, dict):
            return []
        cards = zone.get("cards")
        return [
            _serialize_bridge_card(card, snapshot_lookup)
            for card in _copy_list(cards)
            if isinstance(card, dict)
        ]

    battlefield = [card for card in _bridge_zone_cards("battlefield") if card.get("object_kind") != "ABILITY"]
    hand = _bridge_zone_cards("local_hand")
    hand_zone = bridge_zones.get("local_hand")
    hand_count = hand_zone.get("total_count") if isinstance(hand_zone, dict) else None
    local_graveyard = _bridge_zone_cards("local_graveyard")
    opponent_graveyard = _bridge_zone_cards("opponent_graveyard")
    graveyard = local_graveyard + opponent_graveyard
    # The bridge's VisibleCards come in insertion order (roughly bottom-first);
    # every snapshot's stack is top-first like the log's (arenamcp.stack_order).
    stack_zone = bridge_zones.get("stack") if isinstance(bridge_zones.get("stack"), dict) else {}
    stack = order_top_first(
        _bridge_zone_cards("stack"),
        zone_ids=stack_zone.get("card_ids"),
        reference_ids=[
            card.get("instance_id") for card in fallback_zones.get("stack") or [] if isinstance(card, dict)
        ],
    )
    exile = _bridge_zone_cards("exile")
    command = _bridge_zone_cards("command")

    # Arena's clock stays the Player.log reading (decision_clock): it carries the
    # time it was made, so a reading from an earlier window is ignored. The
    # plugin's MtgTimer snapshot has no such time, and a timer Arena no longer
    # advances read as current: on 2026-10-18 21:22 (Linux/Proton) it showed
    # "2s left" on fresh priority windows and the decision watchdog passed our
    # main phases. The native-Mac bridge never sent timers, so this matches it.

    opponent_hand_zone = bridge_zones.get("opponent_hand", {})
    local_library_zone = bridge_zones.get("local_library", {})
    opponent_hand_count = (
        opponent_hand_zone.get("total_count")
        if isinstance(opponent_hand_zone, dict) and opponent_hand_zone.get("total_count") is not None
        else fallback_zones.get("opponent_hand_count", 0)
    )
    bridge_library_count = (
        local_library_zone.get("total_count") if isinstance(local_library_zone, dict) else None
    )
    if type(bridge_library_count) is int and bridge_library_count >= 0:
        library_count = bridge_library_count
        library_count_source = "bridge_total_card_count"
    else:
        library_count = observed_library_count({"zones": fallback_zones})
        library_count_source = fallback_zones.get("library_count_source", "")

    overlay.update(
        {
            "turn": _normalize_bridge_turn(
                bridge_state.get("turn") if isinstance(bridge_state.get("turn"), dict) else {},
                fallback_turn,
            ),
            "players": normalized_players or fallback_players,
            "battlefield": battlefield,
            "hand": hand,
            "hand_complete": (
                type(hand_count) is int
                and hand_count == len(hand)
                and all(card.get("grp_id") for card in hand)
            ),
            "hand_count": hand_count,
            "graveyard": graveyard,
            "stack": stack,
            "exile": exile,
            "command": command,
            "local_seat_id": local_seat_id,
            "opponent_seat_id": opponent_seat_id,
            "zones": _build_public_zones(
                battlefield=battlefield,
                hand=hand,
                graveyard=graveyard,
                stack=stack,
                exile=exile,
                command=command,
                opponent_hand_count=opponent_hand_count,
                library_count=library_count,
                library_count_source=library_count_source,
                local_graveyard=local_graveyard,
                opponent_graveyard=opponent_graveyard,
            ),
        }
    )
    # This is the visible board's id, not the pending GRE request's id.
    # Keep the two separate: playback may trail the request through animations.
    # A missing/malformed battlefield must never certify a fresh board.
    if (
        bridge_game_state_id > 0
        and all(
            isinstance(bridge_zones.get(name), dict)
            and isinstance(bridge_zones[name].get("cards"), list)
            and type(bridge_zones[name].get("total_count")) is int
            and bridge_zones[name]["total_count"] == len(bridge_zones[name]["cards"])
            and all(isinstance(card, dict) for card in bridge_zones[name]["cards"])
            for name in ("battlefield", "local_hand", "stack")
        )
        and bridge_turn_raw
        and bridge_players
    ):
        overlay["_bridge_visible_game_state_id"] = bridge_game_state_id
    if bridge_state.get("game_state_id") is not None:
        overlay["_bridge_game_state_id"] = _coerce_int(bridge_state.get("game_state_id"), 0) or 0
    pending_interaction = bridge_state.get("pending_interaction")
    if pending_interaction:
        overlay["bridge_pending_interaction"] = pending_interaction

    return overlay


# MCP Tools


@mcp.tool()
def get_game_state() -> dict[str, Any]:
    """Get the complete current game state snapshot.

    Returns the full board state including turn info, player life totals,
    and all cards in each zone (battlefield, hand, graveyard, stack, exile).
    Each card includes oracle text for strategic analysis.

    Use this to understand the current game situation before providing advice.
    Call periodically during a game to track state changes.

    Returns:
        Dict with structure:
        - turn: {turn_number, active_player, priority_player, phase, step}
        - players: [{seat_id, life_total, mana_pool, is_local}]
        - battlefield: [card objects with oracle text]
        - hand: [card objects - local player only]
        - graveyard: [card objects]
        - stack: [card objects]
        - exile: [card objects]
    """
    # Auto-start watcher if not running
    if watcher is None:
        start_watching()

    # Ensure local player is detected before serializing
    game_state.ensure_local_seat_id()

    # Read from published immutable snapshot to avoid mixed-frame reads
    snap = game_state.get_published_snapshot(deep_copy=False)
    turn_info = snap.get("turn_info", {})
    zones = snap.get("zones", {})
    players = copy.deepcopy(snap.get("players", []))

    turn = {
        "turn_number": turn_info.get("turn_number", 0),
        "active_player": turn_info.get("active_player", 0),
        "priority_player": turn_info.get("priority_player", 0),
        "phase": turn_info.get("phase", ""),
        "step": turn_info.get("step", ""),
        "decision_player": turn_info.get("decision_player", 0),
        "pending_combat_steps": list(snap.get("pending_combat_steps", [])),
    }

    battlefield = [
        _serialize_snapshot_obj(o) for o in zones.get("battlefield", []) if o.get("object_kind") != "ABILITY"
    ]
    hand = [_serialize_snapshot_obj(o) for o in zones.get("my_hand", [])]
    graveyard = [_serialize_snapshot_obj(o) for o in zones.get("graveyard", [])]
    stack = [_serialize_snapshot_obj(o) for o in zones.get("stack", [])]  # top-first (arenamcp.stack_order)
    exile = [_serialize_snapshot_obj(o) for o in zones.get("exile", [])]
    command = [_serialize_snapshot_obj(o) for o in zones.get("command", [])]

    # Save match state on turn changes for recovery
    _save_match_state_if_needed()

    local_seat_id = snap.get("local_seat_id")
    opponent_seat_id = snap.get("opponent_seat_id")
    decision_seat_id = snap.get("decision_seat_id")
    decision_context = snap.get("decision_context")
    if decision_context is not None:
        decision_context = copy.deepcopy(decision_context)
    legal_actions_raw = copy.deepcopy(snap.get("legal_actions_raw", []))
    recent_events = copy.deepcopy(snap.get("recent_events", []))
    raw_gre_events = copy.deepcopy(snap.get("raw_gre_events", []))

    response = {
        "pending_selection_objects": [
            {
                **obj,
                **enrich_ability(obj.get("grp_id", 0), obj.get("selection_source_grp_id")),
                "instance_id": obj.get("instance_id"),
            }
            for obj in snap.get("pending_selection_objects", [])
            if obj.get("object_kind") == "ABILITY"
        ],
        "match_id": snap.get("match_id"),
        # Best-of-three games share match_id; the Oops checks tell them apart.
        "game_number": snap.get("game_number"),
        "opponent_name": snap.get("opponent_name", ""),
        "player_names": dict(snap.get("player_names", {})),
        "format_name": snap.get("format_name", ""),
        "event_id": snap.get("event_id", ""),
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
        "zones": _build_public_zones(
            battlefield=battlefield,
            hand=hand,
            graveyard=graveyard,
            stack=stack,
            exile=exile,
            command=command,
            opponent_hand_count=zones.get("opponent_hand_count", 0),
            library_count=zones.get("library_count", "?"),
            library_count_source=zones.get("library_count_source", ""),
        ),
        "pending_decision": None,
        "decision_context": None,
        "decision_seat_id": decision_seat_id,
        "last_cleared_decision": snap.get("last_cleared_decision"),
        "legal_actions": list(snap.get("legal_actions", [])),
        "legal_actions_raw": legal_actions_raw,
        "recent_events": recent_events,
        "raw_gre_events": raw_gre_events,
        "raw_gre_event_count": snap.get("raw_gre_event_count", len(raw_gre_events)),
        "last_game_result": snap.get("last_game_result"),
        "commentary_events": copy.deepcopy(snap.get("commentary_events", [])),
        "commentary_source_sequence": snap.get("commentary_source_sequence", 0),
        "deck_cards": list(snap.get("deck_cards", [])),
        "commander_grp_ids": list(snap.get("commander_grp_ids", [])),
        "commander_casts": dict(snap.get("commander_casts", {})),
        "damage_taken": dict(snap.get("damage_taken", {})),
        # ── Phase 1 turbo-charge fields ──
        "designations": copy.deepcopy(snap.get("designations", {})),
        "dungeon_status": copy.deepcopy(snap.get("dungeon_status", {})),
        "timer_state": copy.deepcopy(snap.get("timer_state", {})),
        "game_engine_busy": bool(snap.get("game_engine_busy", False)),
        "engine_busy": copy.deepcopy(snap.get("engine_busy", {})),
        "action_history": copy.deepcopy(snap.get("action_history", [])),
        "sideboard_cards": copy.deepcopy(snap.get("sideboard_cards", [])),
        # ── Bridge decision detection fields ──
        "bridge_connected": snap.get("_bridge_connected", False),
        "bridge_request_type": snap.get("_bridge_request_type"),
        "_bridge_connected": snap.get("_bridge_connected", False),
        "_bridge_request_type": snap.get("_bridge_request_type"),
        "_bridge_request_class": snap.get("_bridge_request_class"),
        "_bridge_actions": copy.deepcopy(snap.get("_bridge_actions")),
        "_bridge_can_pass": snap.get("_bridge_can_pass"),
        "_bridge_can_cancel": snap.get("_bridge_can_cancel"),
        "_bridge_allow_undo": snap.get("_bridge_allow_undo"),
        "_bridge_request_payload": copy.deepcopy(snap.get("_bridge_request_payload")),
        "_bridge_game_state_id": snap.get("_bridge_game_state_id", 0),
        "_log_game_state_id": snap.get("_log_game_state_id", 0),
        "_log_summarized_at_gsid": snap.get("_log_summarized_at_gsid", -1),
        "hand_complete": (snap.get("hand_coverage") or {}).get("complete", False),
        "hand_count": (snap.get("hand_coverage") or {}).get("total_count"),
    }

    bridge_overlay = _get_bridge_overlay(
        fallback_turn=turn,
        fallback_players=players,
        fallback_zones=zones,
        fallback_local_seat_id=local_seat_id,
        fallback_opponent_seat_id=opponent_seat_id,
        log_game_state_id=_coerce_int(snap.get("_log_game_state_id"), 0) or 0,
    )
    if bridge_overlay:
        response.update(bridge_overlay)
        response["_bridge_connected"] = response["bridge_connected"]

    # Log-derived opponent facts, attached after the overlay because it
    # rebuilds "zones" without them. An unobserved library stays None, not 0.
    public_zones = response.get("zones")
    if isinstance(public_zones, dict):
        public_zones["opponent_library_count"] = zones.get("opponent_library_count")
    response["revealed_cards"] = _serialize_revealed_cards(snap.get("revealed_in_opponent_hand"))
    # Our library cards the GRE revealed to us (search candidates), by name.
    response["library_visible"] = [_serialize_snapshot_obj(obj) for obj in zones.get("library_visible") or []]

    effective_local_seat_id = response.get("local_seat_id")
    if decision_seat_id is None and snap.get("pending_decision"):
        decision_seat_id = effective_local_seat_id
    if decision_seat_id == effective_local_seat_id:
        response["pending_decision"] = snap.get("pending_decision")
        response["decision_context"] = decision_context

    # Static "can't be blocked" grants (Tetsuko Umezawa, Fugitive) live on
    # another permanent; mark the creatures they cover for every consumer.
    annotate_cant_be_blocked(response.get("battlefield"))
    # Death triggers on any permanent (Vein Ripper): each creature's life swing
    # when it dies, read by the combat solver (ledger #184).
    annotate_death_swings(response.get("battlefield"))
    from arenamcp.opponent_read import mark_public_native_prints

    mark_public_native_prints(response)
    return response


def clear_pending_combat_steps() -> None:
    """Clear pending combat steps after they've been processed.

    Call this after checking triggers to prevent duplicate combat triggers.
    """
    game_state.clear_pending_combat_steps()


@mcp.tool()
def get_card_info(arena_id: int) -> dict[str, Any]:
    """Look up detailed card information by MTGA arena ID.

    Use this to get oracle text, mana cost, and other card details
    when you need to understand what a specific card does.

    Uses the unified FallbackCardDatabase which tries MTGJSON, MTGA local DB,
    and Scryfall in order, enriching results across sources as needed.

    Args:
        arena_id: The MTGA arena ID (grp_id) of the card

    Returns:
        Dict with name, oracle_text, type_line, mana_cost, cmc, colors, scryfall_uri
        or {"error": "Card not found"} if the card isn't in any database.
    """
    card_db = _get_card_db()
    card = card_db.get_card_by_arena_id(arena_id)

    if card is None:
        # Dynamic in-game objects (copies, modified cards, conjured cards)
        # get runtime grpIds above the catalog range that no static DB can
        # name — only the running client can, via resolve_grp_ids on the
        # bridge. The overlay is filled asynchronously by the poll loop.
        from arenamcp import dynamic_cards

        name = dynamic_cards.get_name(arena_id)
        if name:
            return {
                "name": name,
                "oracle_text": "",
                "type_line": "",
                "mana_cost": "",
                "cmc": 0,
                "colors": [],
                "scryfall_uri": None,
                "dynamic": True,
            }
        if arena_id >= dynamic_cards.DYNAMIC_ID_FLOOR:
            dynamic_cards.note_unresolved(arena_id)
        return {"error": f"Card not found for arena_id {arena_id}"}

    return {
        "name": card.name or f"Unknown ({arena_id})",
        "oracle_text": card.oracle_text or "",
        "type_line": card.type_line or "",
        "mana_cost": card.mana_cost or "",
        "cmc": card.cmc or 0,
        "colors": card.colors or [],
        "scryfall_uri": card.scryfall_uri or None,
    }


@mcp.tool()
def get_opponent_played_cards() -> list[dict[str, Any]]:
    """Get all cards the opponent has revealed this game.

    Tracks cards as they move from library to other zones (hand, battlefield,
    graveyard, etc.), building a picture of opponent's deck composition.

    Use this to:
    - Understand what cards opponent has access to
    - Predict what they might play based on revealed cards
    - Identify deck archetype from card patterns

    Returns:
        List of card dicts with grp_id, name, oracle_text, type_line, mana_cost.
        Empty list if no opponent or no cards revealed yet.
    """
    # Auto-start watcher if not running
    if watcher is None:
        start_watching()

    grp_ids = game_state.get_opponent_played_cards()

    cards = []
    for grp_id in grp_ids:
        enriched = enrich_with_oracle_text(grp_id)
        # Filter out ability objects (type_line == "Ability") — they aren't real cards
        if enriched.get("type_line", "").lower() == "ability":
            continue
        cards.append(enriched)

    return cards


@mcp.tool()
def get_draft_rating(card_name: str, set_code: str) -> dict[str, Any]:
    """Get 17lands draft statistics for a card.

    Provides win rate and pick order data from 17lands.com to help evaluate
    cards during draft. Data is from Premier Draft format.

    Args:
        card_name: The card name (case-insensitive)
        set_code: The set code (e.g., 'DSK', 'BLB', 'MKM')

    Returns:
        Dict with:
        - name: Card name
        - set_code: Set code
        - gih_wr: Games in Hand Win Rate (0.0-1.0, e.g., 0.55 = 55%)
        - alsa: Average Last Seen At (pick position)
        - iwd: Improvement When Drawn
        - games_in_hand: Sample size for statistics

        or {"error": "Card not found"} if not found.
    """
    draft_stats = _get_draft_stats()
    stats = draft_stats.get_draft_rating(card_name, set_code)

    if stats is None:
        return {"error": f"Card '{card_name}' not found in {set_code} draft data"}

    return {
        "name": stats.name,
        "set_code": stats.set_code,
        "gih_wr": stats.gih_wr,
        "alsa": stats.alsa,
        "iwd": stats.iwd,
        "games_in_hand": stats.games_in_hand,
    }


@mcp.tool()
def get_draft_pack() -> dict[str, Any]:
    """Get the current draft pack contents with card details and 17lands ratings.

    Reads the MTGA log to determine what cards are currently in the draft pack.
    Returns card names, types, and 17lands statistics for each card.

    Use this during a draft to see what cards are available and their ratings.

    Returns:
        Dict with:
        - is_active: Whether a draft is currently in progress
        - event_name: The draft event name (e.g., "PremierDraft_MH3")
        - set_code: The set being drafted (e.g., "MH3")
        - pack_number: Current pack number (1-3)
        - pick_number: Current pick within the pack (1-15)
        - cards: List of card dicts with:
          - grp_id: Arena card ID
          - name: Card name
          - type_line: Card type
          - mana_cost: Mana cost
          - gih_wr: Games in Hand Win Rate (0.0-1.0)
          - alsa: Average Last Seen At
          - iwd: Improvement When Drawn
        - picked_cards: List of cards already picked this draft

        or {"is_active": False, "message": "..."} if no draft in progress.
    """
    # Auto-start watcher if not running
    if watcher is None:
        start_watching()

    bridge_draft = None
    try:
        from arenamcp.gre_bridge import get_bridge

        bridge = get_bridge()
        # No draft or deck editor is open mid-match. On BepInEx/Proton each of
        # these reads is a reflection batch on Arena's main thread, and the
        # coach loop asked twice per pass during play (2026-10-18 22:15 stalls).
        if bridge and getattr(bridge, "connected", False) and not _match_in_progress():
            bridge_draft = bridge.get_draft_state()
            draft_state.update_editor(bridge.get_deck_editor())
    except Exception as e:
        logger.debug(f"Failed to get_draft_state from bridge: {e}")
        bridge_draft = None

    pack_cards = []
    picked_cards = []
    pack_number = draft_state.pack_number
    pick_number = draft_state.pick_number
    is_active = draft_state.is_active

    if bridge_draft and bridge_draft.get("ok") and bridge_draft.get("pack_cards"):
        pack_cards = bridge_draft.get("pack_cards", [])
        # The Mac bridge reads the pack, not the pool; the log keeps the picks.
        picked_cards = bridge_draft.get("picked_cards") or draft_state.picked_cards
        pack_number = bridge_draft.get("pack_number", pack_number)
        pick_number = bridge_draft.get("pick_number", pick_number)
        is_active = True
    else:
        pack_cards = draft_state.cards_in_pack
        picked_cards = draft_state.picked_cards

    if not is_active or not pack_cards:
        return {
            "is_active": False,
            "is_building": draft_state.is_building,
            "pool_signature": [
                draft_state.event_name,
                sorted(draft_state.picked_cards),
                sorted((draft_state.editor_main_deck or {}).items())
                if draft_state.editor_main_deck is not None
                else None,
                draft_state.editor_basis,
            ],
            "message": "No active draft pack detected. Make sure you're in a draft and a pack is open.",
        }

    # Derive set_code from event_name if not yet set (race: CardsInPack
    # arrives before EventName log line on the first pick)
    set_code = draft_state.set_code
    if not set_code and draft_state.event_name:
        set_code = extract_set_code(draft_state.event_name)
        if set_code:
            draft_state.set_code = set_code
            logger.info(f"Derived set_code from event_name: {set_code}")

    from arenamcp.card_facts.limited_roles import reviewed_event_set, with_role

    role_set = reviewed_event_set(draft_state.event_name, set_code)

    # Get draft stats cache
    draft_stats_cache = _get_draft_stats()

    # Try composite scoring (on-color, synergy, card type + 17lands WR)
    eval_map: dict[str, Any] = {}
    try:
        fmt_context = None
        if set_code:
            pair_stats = draft_stats_cache.get_color_pair_stats(set_code)
            fmt_context = draft_guidance.format_context_from_pair_stats(pair_stats)

        pool_cards_data = []
        for grp_id in picked_cards:
            card_info = with_role(enrich_with_oracle_text(grp_id), role_set)
            stats = None
            if set_code and card_info.get("name") and "Unknown" not in card_info["name"]:
                stats = draft_stats_cache.get_draft_rating(card_info["name"], set_code)
            pool_cards_data.append(draft_guidance.normalize_card(card_info, stats=stats))

        pack_cards_data = []
        for grp_id in pack_cards:
            card_info = with_role(enrich_with_oracle_text(grp_id), role_set)
            stats = None
            if set_code and card_info.get("name") and "Unknown" not in card_info["name"]:
                stats = draft_stats_cache.get_draft_rating(card_info["name"], set_code)
            pack_cards_data.append(draft_guidance.normalize_card(card_info, stats=stats))

        evaluations = draft_guidance.evaluate_pack(
            pack=pack_cards_data,
            pool=pool_cards_data,
            pick_number=pick_number,
            pack_number=pack_number,
            fmt=fmt_context,
        )
        for ev in evaluations:
            eval_map[ev.grp_id] = ev
    except Exception as e:
        logger.debug(f"Guidance draft eval failed, falling back to GIH WR: {e}")

    # Build card list with details and ratings.
    # Track the original MTGA pack order via a pack_index field; the HUD sorts
    # cards by score but the card-position overlay needs the pack order to
    # place badges on top of each card on-screen.
    cards = []
    for pack_index, grp_id in enumerate(pack_cards):
        # Use robust enrichment (MTGJSON -> MTGADb -> Scryfall)
        card_info = with_role(enrich_with_oracle_text(grp_id), role_set)
        card_info["pack_index"] = pack_index

        ev = eval_map.get(grp_id)
        if ev:
            card_info["gih_wr"] = ev.gih_wr_pct / 100.0 if ev.gih_wr_pct else None
            card_info["composite_score"] = ev.score
            card_info["pick_reason"] = ev.reasons[0] if ev.reasons else ""
            card_info["all_reasons"] = ev.reasons
            card_info["tier"] = ev.tier
            card_info["best_pair"] = ev.lane
            card_info["wheel_probability"] = ev.wheel_probability
            # Backfill alsa/iwd from 17lands
            if set_code and "Unknown" not in card_info["name"]:
                stats = draft_stats_cache.get_draft_rating(card_info["name"], set_code)
                if stats:
                    card_info["alsa"] = stats.alsa
                    card_info["iwd"] = stats.iwd
        elif set_code and "Unknown" not in card_info["name"]:
            # Fallback: get 17lands stats directly if composite eval missed this card
            stats = draft_stats_cache.get_draft_rating(card_info["name"], set_code)
            if stats:
                card_info["gih_wr"] = stats.gih_wr
                card_info["alsa"] = stats.alsa
                card_info["iwd"] = stats.iwd

        cards.append(card_info)

    # Sort by composite score if available, fall back to GIH WR
    if eval_map:
        cards.sort(key=lambda c: c.get("composite_score") or 0, reverse=True)
    else:
        cards.sort(key=lambda c: c.get("gih_wr") or 0, reverse=True)

    # Get picked card details
    picked = []
    for grp_id in picked_cards:
        enriched = with_role(enrich_with_oracle_text(grp_id), role_set)
        picked.append(enriched)

    return {
        "is_active": True,
        "is_sealed": draft_state.is_sealed,
        "event_name": draft_state.event_name,
        "set_code": draft_state.set_code,
        "pack_number": pack_number,
        "pick_number": pick_number,
        "picks_per_pack": draft_state.picks_per_pack,
        "cards": cards,
        "picked_cards": picked,
    }


def evaluate_draft_pack_for_standalone() -> dict[str, Any]:
    """Evaluate current draft pack using composite scoring (colors, synergy, win rate).

    Uses evaluate_pack() which factors in:
    - 17lands GIH win rate
    - On-color bonus based on already-picked cards
    - Synergy with picked cards (tribal, mechanic, name references)
    - Card type/mechanic value (removal, card draw, evasion, etc.)

    Returns:
        Dict with pack_number, pick_number, spoken_advice, and evaluations list,
        or {"is_active": False} if no draft in progress.
    """
    if not draft_state.is_active or draft_state.is_sealed:
        return {"is_active": False}

    if not draft_state.cards_in_pack:
        return {"is_active": True, "cards": []}

    _scryfall = _get_card_db()
    _draft_stats = _get_draft_stats()
    _mtga = _get_mtgadb()

    # Ensure synergy graph is built (auto-builds on first draft if missing)
    try:
        from arenamcp.synergy import ensure_synergy_graph

        ensure_synergy_graph(_get_scryfall())
    except Exception as e:
        logger.debug(f"Synergy graph init: {e}")

    evaluations = evaluate_pack(
        cards_in_pack=draft_state.cards_in_pack,
        picked_cards=draft_state.picked_cards,
        set_code=draft_state.set_code,
        event_name=draft_state.event_name,
        scryfall=_scryfall,
        draft_stats=_draft_stats,
        mtgadb=_mtga,
    )

    advice = format_pick_recommendation(
        evaluations,
        draft_state.pack_number,
        draft_state.pick_number,
        num_recommendations=draft_state.picks_per_pack,
    )

    return {
        "is_active": True,
        "pack_number": draft_state.pack_number,
        "pick_number": draft_state.pick_number,
        "picks_per_pack": draft_state.picks_per_pack,
        "spoken_advice": advice,
        "evaluations": [
            {
                "name": e.name,
                "score": e.score,
                "gih_wr": e.gih_wr,
                "reason": e.reason,
                "all_reasons": e.all_reasons,
            }
            for e in evaluations[:5]  # Top 5 for display
        ],
        "picked_count": len(draft_state.picked_cards),
    }


def get_sealed_pool() -> dict[str, Any]:
    """Get sealed pool analysis with deck building recommendations.

    Analyzes the sealed pool using 17lands win rate data to suggest
    the best color combinations and cards to build around.

    Returns:
        Dict with:
        - is_sealed: True if this is a sealed event
        - set_code: The set code
        - pool_size: Number of cards in pool
        - analysis: Detailed analysis dict with:
          - recommended_colors: Best color pair (e.g., "White/Green")
          - recommended_wr: Average win rate of recommended build
          - playable_count: Number of playable cards in recommended colors
          - creature_count: Number of creatures in recommended colors
          - top_cards: List of best cards to build around
          - splash_candidates: High WR off-color cards to consider
          - alternatives: Other viable color pairs
        - spoken_advice: Short spoken recommendation
        - detailed_text: Full text breakdown for display

        or {"is_sealed": False} if not in a sealed event.
    """
    if not draft_state.is_active or not draft_state.is_sealed:
        return {"is_sealed": False, "message": "No active sealed event detected."}

    # In sealed, picked_cards contains the full pool after opening packs
    pool_grp_ids = draft_state.picked_cards
    if not pool_grp_ids:
        return {"is_sealed": True, "message": "Sealed pool not yet opened. Open your packs first."}

    # Get card details with 17lands ratings
    draft_stats_cache = _get_draft_stats()
    pool_cards = []

    for grp_id in pool_grp_ids:
        card_info = enrich_with_oracle_text(grp_id)
        card_info["grp_id"] = grp_id

        # Parse colors from mana cost
        mana_cost = card_info.get("mana_cost", "")
        colors = []
        for color in ["W", "U", "B", "R", "G"]:
            if f"{{{color}}}" in mana_cost:
                colors.append(color)
        card_info["colors"] = colors

        # Get 17lands stats
        if draft_state.set_code and card_info.get("name"):
            stats = draft_stats_cache.get_draft_rating(card_info["name"], draft_state.set_code)
            if stats:
                card_info["gih_wr"] = stats.gih_wr
                card_info["alsa"] = stats.alsa
                card_info["iwd"] = stats.iwd

        pool_cards.append(card_info)

    # Run analysis
    analysis = analyze_sealed_pool(pool_cards, draft_state.set_code, draft_stats_cache)

    # Format recommendations
    spoken = format_sealed_recommendation(analysis)
    detailed = format_sealed_detailed(analysis)

    # Build response
    rec = analysis.recommended_build
    color_names = {"W": "White", "U": "Blue", "B": "Black", "R": "Red", "G": "Green"}
    rec_colors = "/".join(color_names.get(c, c) for c in rec.colors) if rec.colors else "Unknown"

    return {
        "is_sealed": True,
        "set_code": draft_state.set_code,
        "pool_size": len(pool_cards),
        "analysis": {
            "recommended_colors": rec_colors,
            "recommended_wr": rec.avg_win_rate,
            "playable_count": rec.playable_count,
            "creature_count": rec.creature_count,
            "top_cards": [{"name": c.get("name"), "gih_wr": c.get("gih_wr")} for c in rec.best_cards],
            "splash_candidates": [
                {"name": c.get("name"), "colors": c.get("colors"), "gih_wr": c.get("gih_wr")}
                for c in analysis.splash_candidates
            ],
            "alternatives": [
                {
                    "colors": "/".join(color_names.get(c, c) for c in ca.colors),
                    "playable_count": ca.playable_count,
                    "avg_wr": ca.avg_win_rate,
                }
                for ca in analysis.color_analyses[1:4]  # Top 3 alternatives
            ],
        },
        "spoken_advice": spoken,
        "detailed_text": detailed,
    }


def limited_pool_cards(grp_ids: list[int], set_code: str | None) -> list[dict[str, Any]]:
    """Card details (rules + 17lands) for a limited pool, one dict per copy."""
    from arenamcp.card_facts.limited_roles import with_role

    draft_stats_cache = _get_draft_stats()
    pool_cards = []
    for grp_id in grp_ids:
        card_info = with_role(enrich_with_oracle_text(grp_id), set_code)
        card_info["grp_id"] = grp_id
        if set_code and card_info.get("name"):
            stats = draft_stats_cache.get_draft_rating(card_info["name"], set_code)
            if stats:
                card_info["gih_wr"] = stats.gih_wr
                card_info["alsa"] = stats.alsa
                card_info["iwd"] = stats.iwd
        pool_cards.append(card_info)
    return pool_cards


def analyze_draft_pool() -> dict[str, Any]:
    """Analyze drafted cards and recommend a deck build.

    Returns a counted 40-card starting build and named cuts from the pool.

    Returns:
        Dict with pool_size, spoken_advice, detailed_text,
        or {"pool_size": 0} if no picked cards.
    """
    pool_grp_ids = draft_state.picked_cards
    if not pool_grp_ids:
        return {"pool_size": 0, "message": "No picked cards to analyze."}

    from arenamcp.card_facts.limited_roles import reviewed_event_set, set_record, with_role

    role_set = reviewed_event_set(draft_state.event_name, draft_state.set_code)
    pool_cards = [
        with_role(card, role_set) for card in limited_pool_cards(pool_grp_ids, draft_state.set_code)
    ]

    from arenamcp.limited_deck import fallback_deck

    build = fallback_deck(pool_cards, fmt="sealed" if draft_state.is_sealed else "draft")

    return {
        "pool_size": len(pool_cards),
        "set_code": draft_state.set_code,
        "reviewed_set_record": set_record(role_set) if role_set else None,
        "pool_cards": pool_cards,
        "editor_basis": draft_state.editor_basis,
        "editor_cards": [
            {**enrich_with_oracle_text(grp_id), "grp_id": grp_id, "count": count}
            for grp_id, count in draft_state.editor_main_deck.items()
        ]
        if draft_state.editor_main_deck is not None
        else None,
        **build,
    }


@mcp.tool()
def reset_game_state() -> dict[str, Any]:
    """Reset game state tracking for a new game.

    Clears local player detection and forces re-inference from hand zones.
    Use this if player detection is wrong or when starting a new game.

    Returns:
        Dict with:
        - reset: True
        - message: Confirmation message
    """
    game_state.reset_local_player()
    return {
        "reset": True,
        "message": "Game state reset. Local player will be re-inferred from next hand zone update.",
    }


@mcp.tool()
def speak_advice(text: str) -> dict[str, Any]:
    """Speak text using text-to-speech synthesis.

    Synthesizes the provided text and plays it through the audio output.
    Blocks until playback is complete.

    Use this to give spoken coaching advice to the player during games.

    Args:
        text: The text to synthesize and speak.

    Returns:
        Dict with:
        - spoken: True if speech completed successfully
        - text: The text that was spoken

        or {"error": message} if TTS fails (e.g., missing model files).
    """
    try:
        voice_output = _get_voice_output()
        voice_output.speak(text, blocking=True)
        return {"spoken": True, "text": text}
    except FileNotFoundError as e:
        # Missing Kokoro model files - provide helpful error
        return {"error": f"TTS model not found: {e}", "spoken": False}
    except Exception as e:
        logger.exception("TTS error")
        return {"error": str(e), "spoken": False}


def queue_advice(advice: str, trigger: str) -> None:
    """Queue proactive coaching advice for later retrieval.

    Internal function called by background monitoring (Phase 9) when
    game state triggers fire. Advice is queued for retrieval by
    get_pending_advice().

    Args:
        advice: The coaching advice text.
        trigger: Description of what triggered this advice.
    """
    _pending_advice.append(
        {
            "advice": advice,
            "trigger": trigger,
            "timestamp": time.time(),
        }
    )
    logger.debug(f"Queued advice: {trigger}")


@mcp.tool()
def get_pending_advice() -> dict[str, Any]:
    """Get all pending proactive coaching advice.

    Returns and clears all advice that has been queued by the background
    game state monitor. Each advice item includes the trigger that caused it.

    Use this to poll for proactive coaching suggestions during gameplay.

    Returns:
        Dict with:
        - advice_items: List of advice dicts, each with:
          - advice: The coaching advice text
          - trigger: What triggered this advice
          - timestamp: When the advice was generated (Unix timestamp)
        - count: Number of advice items returned
    """
    items = []
    while _pending_advice:
        try:
            items.append(_pending_advice.popleft())
        except IndexError:
            break  # Queue emptied by another thread

    return {"advice_items": items, "count": len(items)}


@mcp.tool()
def clear_pending_advice() -> dict[str, Any]:
    """Clear all pending proactive coaching advice.

    Removes all queued advice without returning it. Use this to reset
    the advice queue, for example when starting a new game.

    Returns:
        Dict with:
        - cleared: True
        - count: Number of items that were cleared
    """
    count = len(_pending_advice)
    _pending_advice.clear()
    return {"cleared": True, "count": count}


@mcp.tool()
def start_coaching(
    backend: str = "online", model: str | None = None, auto_speak: bool = False
) -> dict[str, Any]:
    """Start background game monitoring with proactive coaching.

    Begins a background loop that monitors game state changes and generates
    coaching advice when triggers fire (new turn, combat, low life, etc.).
    Advice is queued and can be retrieved with get_pending_advice().

    Args:
        backend: LLM mode to use for advice generation. Only "online"
            (the default) exists; the app is online-only.
        model: Optional model name to use (the gateway pins glm-5.3-flash).
        auto_speak: If True, automatically speak advice via TTS when generated.
            Default False - retrieve advice manually with get_pending_advice().

    Returns:
        Dict with:
        - started: True if coaching started successfully
        - backend: The LLM mode being used
        - model: The model being used (or None for default)
        - auto_speak: Whether auto-speak is enabled

        or {"error": message} if already running or mode invalid.
    """
    try:
        start_background_coaching(backend=backend, model=model, auto_speak=auto_speak)
        return {"started": True, "backend": backend, "model": model, "auto_speak": auto_speak}
    except RuntimeError as e:
        return {"error": str(e)}
    except ValueError as e:
        return {"error": str(e)}


@mcp.tool()
def stop_coaching() -> dict[str, Any]:
    """Stop background game monitoring.

    Stops the coaching loop if running. Any pending advice remains in the queue.

    Returns:
        Dict with:
        - stopped: True if coaching was stopped

        or {"error": "not running"} if coaching wasn't active.
    """
    try:
        stop_background_coaching()
        return {"stopped": True}
    except RuntimeError:
        return {"error": "not running"}


@mcp.tool()
def get_coaching_status() -> dict[str, Any]:
    """Check if background coaching is active and its configuration.

    Use this to see if coaching is running and what settings are being used.

    Returns:
        Dict with:
        - active: True if background coaching is running
        - backend: LLM mode being used (or None if not running)
        - model: Model name being used (or None for default/not running)
        - auto_speak: Whether advice is automatically spoken (or False if not running)
    """
    return {
        "active": _coaching_enabled,
        "backend": _coaching_backend,
        "model": _coaching_model,
        "auto_speak": _coaching_auto_speak,
    }


@mcp.tool()
def start_draft_helper_tool(set_code: str | None = None) -> dict[str, Any]:
    """Start background draft helper that auto-speaks pick recommendations.

    Monitors draft state in real-time and automatically speaks the top pick
    (by 17lands GIH win rate) whenever a new pack is detected. No LLM needed -
    pure data lookup for maximum speed.

    Use this at the start of a draft for hands-free pick recommendations.

    Args:
        set_code: Set code for 17lands lookups (e.g., "MH3", "BLB", "DSK").
                  Required for accurate win rate data.

    Returns:
        Dict with:
        - started: True if helper started successfully
        - message: Status message

        or {"error": message} if already running.
    """
    try:
        start_draft_helper(set_code=set_code)
        return {
            "started": True,
            "set_code": set_code.upper() if set_code else None,
            "message": f"Draft helper started for {set_code.upper() if set_code else 'unknown set'}. Will auto-speak top pick for each pack.",
        }
    except RuntimeError as e:
        return {"error": str(e)}


@mcp.tool()
def stop_draft_helper_tool() -> dict[str, Any]:
    """Stop background draft helper.

    Stops the automatic pick recommendation announcements.

    Returns:
        Dict with:
        - stopped: True if helper was stopped

        or {"error": message} if not running.
    """
    try:
        stop_draft_helper()
        return {"stopped": True}
    except RuntimeError:
        return {"error": "Draft helper not running"}


@mcp.tool()
def get_draft_helper_status() -> dict[str, Any]:
    """Check if draft helper is active.

    Returns:
        Dict with:
        - active: True if draft helper is running
        - current_pack: Current pack number being tracked
        - current_pick: Current pick number being tracked
    """
    return {
        "active": _draft_helper_enabled,
        "current_pack": _draft_helper_last_pack,
        "current_pick": _draft_helper_last_pick,
    }


@mcp.tool()
def get_metagame(format_name: str) -> dict[str, Any]:
    """Get metagame breakdown for a constructed format from MTGGoldfish.

    Scrapes current metagame data showing top deck archetypes, their
    meta share, and color identity.

    Args:
        format_name: Format to query (standard, modern, pioneer, legacy, pauper).

    Returns:
        Dict with:
        - format: The format queried
        - decks: List of deck dicts with name, meta_share, url, colors
        - count: Number of decks returned

        or {"error": message} on failure.
    """
    try:
        client = _get_mtggoldfish()
        decks = client.get_metagame(format_name)
        return {
            "format": format_name.lower(),
            "decks": decks,
            "count": len(decks),
        }
    except Exception as e:
        logger.error(f"Metagame lookup error: {e}")
        return {"error": str(e)}


# Entry point for running as module
if __name__ == "__main__":
    from arenamcp.logging_config import configure_logging

    configure_logging(console=False)
    mcp.run()
