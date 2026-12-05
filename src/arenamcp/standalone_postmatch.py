"""Post-match analysis helpers for StandaloneCoach, extracted from standalone.py.

Pure move: methods are unchanged and mixed back into StandaloneCoach."""

import contextlib
import importlib
import json
import logging
import threading
from collections import OrderedDict
from copy import deepcopy
from datetime import datetime, timedelta
from pathlib import Path

from arenamcp.game_plan import accepted_call_kwargs
from arenamcp.logging_config import LOG_DIR, LOG_FILE
from arenamcp.standalone_loss_streak import LossStreakMixin

logger = logging.getLogger(__name__)

# The automatic small post-match calls (advice-quality score, 1-10 rating):
# background priority and the proxy's one-at-a-time background lane, so they
# never compete with the first decisions of the next match.
POSTMATCH_BACKGROUND_CALL_CLASS = "background.postmatch"

# Matches the loop watched in play (whose game ends it records) and recorded
# game ids, both bounded.
_WATCHED_MATCHES_KEPT = 4
_RECORDED_GAMES_KEPT = 32


# The bundle context of the game being played, on disk, so a coach restarted
# mid-game bundles the whole game (ledger #72, 2026-10-19 match 115944ce: the
# 11:14:23 restart's bundle sliced the coach log and Player.log from the
# restart, without T1-T7 or the room event naming the opponent).
_LIVE_BUNDLE_FILE = "live_context.json"
# A saved context older than this is from another session, not a restart.
_LIVE_BUNDLE_MAX_AGE_S = 6 * 3600


def _live_bundle_path() -> Path:
    from arenamcp import match_bundle

    return Path(match_bundle.BUNDLE_DIR) / _LIVE_BUNDLE_FILE


def _save_live_bundle_context(ctx) -> None:
    """Persist where game *ctx* started in the logs (never raises)."""
    if ctx is None:
        return
    try:
        path = _live_bundle_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "bundle_id": ctx.bundle_id,
            "match_id": ctx.match_id,
            "game_number": ctx.game_number,
            "started_at": ctx.started_at,
            "coach_log_path": str(ctx.coach_log_path or ""),
            "coach_log_start": int(ctx.coach_log_start or 0),
            "player_log_path": str(ctx.player_log_path or ""),
            "player_log_start": int(ctx.player_log_start or 0),
        }
        tmp = path.with_name(f".{path.name}.{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps(payload), encoding="utf-8")
        tmp.replace(path)
    except Exception as e:
        logger.debug(f"[BUNDLE] could not persist the match context: {e}")


def _clear_live_bundle_context(bundle_id: str) -> None:
    path = _live_bundle_path()
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if isinstance(saved, dict) and saved.get("bundle_id") == bundle_id:
        with contextlib.suppress(OSError):
            path.unlink()


def _resume_bundle_context(ctx):
    """*ctx* with the log offsets and start time a coach before a restart saved for the same game.

    Kept only when that context names this game, is recent, and both logs are
    the same files and at least as long as its offsets (a rotated or new log
    starts over from *ctx*).
    """
    try:
        saved = json.loads(_live_bundle_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ctx
    if not isinstance(saved, dict) or saved.get("bundle_id") != ctx.bundle_id:
        return ctx
    try:
        started_at = float(saved.get("started_at") or 0)
        coach_start = int(saved.get("coach_log_start") or 0)
        player_start = int(saved.get("player_log_start") or 0)
    except (TypeError, ValueError):
        return ctx
    if not 0 < started_at <= ctx.started_at or ctx.started_at - started_at > _LIVE_BUNDLE_MAX_AGE_S:
        return ctx
    same_coach = saved.get("coach_log_path") == str(ctx.coach_log_path or "")
    same_player = saved.get("player_log_path") == str(ctx.player_log_path or "")
    if not (same_coach and same_player):
        return ctx
    if coach_start > ctx.coach_log_start or player_start > ctx.player_log_start:
        return ctx  # a log is shorter than the saved offset: it was rotated or replaced
    ctx.started_at = started_at
    ctx.coach_log_start = coach_start
    ctx.player_log_start = player_start
    logger.info(
        f"[BUNDLE] resumed {ctx.bundle_id}'s context from before the restart (game began "
        f"{datetime.fromtimestamp(started_at):%H:%M:%S}): its bundle covers the whole game"
    )
    return ctx


def _background_priority() -> int:
    """The proxy's background vLLM priority (10 when the proxy can't be imported)."""
    try:
        from arenamcp.backends.proxy import BACKGROUND_PRIORITY
    except Exception:  # pragma: no cover - the proxy ships with the app
        return 10
    return BACKGROUND_PRIORITY


class _PostMatchMixin(LossStreakMixin):
    # -- match bundles (arenamcp.match_bundle) ------------------------------------

    def _begin_match_bundle(self, match_id: str | None, game_number: int = 1) -> None:
        """Remember where the logs stand when game *game_number* of *match_id* starts (never raises)."""
        self._match_bundle_ctx = None
        self._bundle_game_number = max(1, int(game_number or 1))
        if not match_id:
            return
        try:
            from arenamcp import match_bundle

            player_log_path = None
            player_log_offset = None
            server = getattr(getattr(self, "_mcp", None), "_server", None)
            watcher = getattr(server, "watcher", None)
            if watcher is not None:
                player_log_path = Path(str(getattr(watcher, "log_path", "") or "")) or None
                player_log_offset = getattr(watcher, "file_position", None)
            ctx = match_bundle.begin_match(
                str(match_id),
                coach_log_path=LOG_FILE,
                player_log_path=player_log_path if player_log_path and str(player_log_path) != "." else None,
                player_log_offset=player_log_offset,
                game_number=self._bundle_game_number,
            )
            self._match_bundle_ctx = _resume_bundle_context(ctx)
            _save_live_bundle_context(self._match_bundle_ctx)
        except Exception as e:
            logger.debug(f"[BUNDLE] could not start match context: {e}")

    def _begin_next_game_bundle(self, match_id: str | None) -> None:
        """A new game of the same (Bo3) match started: bundle the previous game, arm the next.

        Called from the turn-drop ("New game detected") path. The game-end
        signal has normally already consumed the previous game's context; when
        it has not and there is explicit game-end evidence, the pending context
        is finished here first. Without such evidence the turn drop is a resync
        of the same game and nothing changes. The match packet is restarted
        under the per-game id so games 2/3 record their decisions too.
        """
        if not match_id:
            return
        pending = getattr(self, "_match_bundle_ctx", None)
        if pending is not None:
            try:
                ended = bool(self._has_explicit_game_end_evidence())
            except Exception:
                ended = False
            if not ended:
                return
            result = self._detect_match_result()
            packet_path = None
            try:
                from arenamcp.match_packets import stop_match_packet

                packet_path = self._finalize_match_packet(stop_match_packet(), result)
            except Exception as e:
                logger.warning(f"Failed to save match packet on turn-drop: {e}")
            self._finish_match_bundle(
                result=result, final_state=None, packet_path=packet_path, reason="turn-drop"
            )
        next_game = int(getattr(self, "_bundle_game_number", 1) or 1) + 1
        self._begin_match_bundle(match_id, game_number=next_game)
        ctx = getattr(self, "_match_bundle_ctx", None)
        if ctx is None:
            return
        try:
            from arenamcp.match_packets import get_current_packet, start_match_packet

            if get_current_packet() is None:
                packet = start_match_packet(ctx.bundle_id)
                coach = getattr(self, "_coach", None)
                if packet is not None and coach is not None:
                    packet.deck_strategy = getattr(coach, "_deck_strategy", None)
        except Exception as e:
            logger.debug(f"[BUNDLE] could not restart the match packet for game {next_game}: {e}")
        logger.info(f"[BUNDLE] game {next_game} of {match_id} started; bundling it separately")

    def _start_game_recording(self, match_id: str, game_number: int | None) -> None:
        """A match id appeared: arm the packet and bundle for its current game (never raises).

        Game n of a Bo3 gets ``<match>-g<n>``, like the turn-drop path. A game
        whose end is already recorded (Arena re-binds the finished match id
        after MatchCompleted) or that is already being recorded (Arena resumes
        a game after a mid-start reset) is left alone. So is a game whose
        packet an earlier coach saved: 2026-10-19 09:53:35 and 10:06:23 the
        restarted coach restored the finished matches 92c09c7a and 6175f002,
        armed a packet and a bundle for each, and at the next match boundary
        saved and uploaded an empty "unknown" bundle over the real one (#29).
        """
        from arenamcp.match_bundle import game_bundle_id

        game_id = game_bundle_id(match_id, game_number)
        if game_id in self._recorded_games():
            return
        try:
            from arenamcp.match_packets import is_match_finalized

            if is_match_finalized(game_id):
                logger.info(f"Not recording {game_id} again: its packet was saved before (finished game)")
                return
        except Exception as e:
            logger.debug(f"finalized-game check failed for {game_id}: {e}")
        try:
            from arenamcp.match_packets import get_current_packet, start_match_packet

            current = get_current_packet()
            if current is None or current.match_id != game_id:
                packet = start_match_packet(game_id)
                coach = getattr(self, "_coach", None)
                if packet and coach:
                    packet.deck_strategy = coach._deck_strategy
        except Exception as e:
            logger.warning(f"Failed to start match packet: {e}")
        ctx = getattr(self, "_match_bundle_ctx", None)
        if ctx is not None and getattr(ctx, "bundle_id", None) == game_id:
            return
        if ctx is not None:
            # Its game never ended in view (no signal, no move to another match).
            self._finish_match_bundle(
                result="unknown", final_state=None, packet_path=None, reason="superseded"
            )
        self._begin_match_bundle(match_id, game_number=game_number or 1)

    # -- game ends (the parser's match-scoped signal) -------------------------------

    def _recorded_games(self) -> OrderedDict:
        """Game ids (``game_bundle_id``) whose end this coach recorded -> result, oldest first."""
        recorded = getattr(self, "_recorded_game_ends", None)
        if recorded is None:
            recorded = self._recorded_game_ends = OrderedDict()
        return recorded

    def _remember_recorded_game(self, game_id: str, result: str) -> None:
        recorded = self._recorded_games()
        recorded.pop(game_id, None)
        recorded[game_id] = result
        while len(recorded) > _RECORDED_GAMES_KEPT:
            recorded.popitem(last=False)

    def _watched_games(self) -> OrderedDict:
        """Match ids observed live (including before turn 1) -> last seen game number."""
        watched = getattr(self, "_watched_match_games", None)
        if watched is None:
            watched = self._watched_match_games = OrderedDict()
        return watched

    def _note_watched_game(self, match_id: str | None, game_number: int | None) -> None:
        """The loop saw *match_id* live: its game ends are this coach's to record."""
        if not match_id:
            return
        watched = self._watched_games()
        known = watched.pop(match_id, None)
        watched[match_id] = game_number or known
        while len(watched) > _WATCHED_MATCHES_KEPT:
            watched.popitem(last=False)

    def _take_game_end_signal(self, gs, curr_state: dict) -> bool:
        """Take the parser's game-end record and, when it is a watched game's, record that game.

        The record names its match and game. It is recorded only for a match
        this loop observed live, including its pre-turn room/mulligan state:
        a record from the log catch-up on startup
        (a game that ended before the coach watched it) is discarded, and a
        record is never applied to another match. Each game is recorded
        once; a later finalMatchResult that disagrees corrects the record.
        The W/L record, the packet and the bundle are written whether or not
        there is advice; only the LLM analysis needs advice history.

        2026-10-19 (autopilot): the event was taken only with advice history,
        so game ends went unrecorded and the event stayed set into the next
        game, where a concede offer's advice released it mid-game as that
        game's result ("win vs Doki" recorded 07:52:11 for a game lost at
        07:52:28). Real ends that raced the match-boundary reset were
        discarded as "stale on startup" (07:22:51, 07:29:46, ...).
        Returns True when a game end was recorded.
        """
        from arenamcp.match_bundle import game_bundle_id

        record = gs.take_game_end()
        if not record:
            return False
        watched = self._watched_games()
        match_id = record.get("match_id") or (next(reversed(watched)) if watched else None)
        result = record.get("result") or "unknown"
        if not match_id or match_id not in watched:
            logger.info(
                f"Discarded stale game-end event (result={result}, match={match_id}): "
                f"not a game this coach watched in play"
            )
            return False
        game_id = game_bundle_id(match_id, record.get("game_number") or watched.get(match_id))
        recorded = self._recorded_games()
        if game_id in recorded:
            previous = recorded[game_id]
            # finalMatchResult's correction, or a concrete result for a game
            # recorded as "unknown" (the bridge-driven end can beat the log).
            if (record.get("correction") or previous == "unknown") and result not in ("unknown", previous):
                self._remember_recorded_game(game_id, result)
                logger.info(f"Corrected game result for {game_id}: {previous} -> {result}")
                try:
                    from arenamcp.match_history import MatchHistory

                    MatchHistory().set_result(game_id, result)
                except Exception as e:
                    logger.warning(f"Could not correct the match record for {game_id}: {e}")
            else:
                logger.info(f"Ignored repeated game-end event for {game_id} (result={result})")
            return False

        self._remember_recorded_game(game_id, result)
        self._game_end_handled = True
        logger.info(f"Game ended (event signal): {result} (game {game_id})")
        # Use the pre-reset snapshot (full final state) if available,
        # otherwise fall back to current (already-reset) state
        final_state = record.get("snapshot") or dict(curr_state)
        self._stage_post_match_analysis(
            match_result=result,
            final_state=final_state,
            replay_path=self._get_latest_replay_path(),
            match_id=game_id,
            reason="event-signal",
        )
        packet_path = None
        try:
            from arenamcp.match_packets import get_current_packet, stop_match_packet

            current = get_current_packet()
            if current is not None and current.match_id == game_id:
                packet_path = self._finalize_match_packet(stop_match_packet(), result, final_state)
        except Exception as e:
            logger.warning(f"Failed to save match packet on event-signal: {e}")
        ctx = getattr(self, "_match_bundle_ctx", None)
        if ctx is None or getattr(ctx, "bundle_id", None) == game_id:
            self._finish_match_bundle(
                result=result,
                final_state=final_state,
                packet_path=packet_path,
                reason="event-signal",
            )
        return True

    def _finalize_match_packet(
        self, packet, result: str | None, final_state: dict | None = None
    ) -> Path | None:
        """Fill the packet's end-of-match fields and save it; returns the saved path.

        The opponent comes from the final state, as in the match history
        (Arena's room event, reservedPlayers playerName). 2026-10-19 (#47):
        it was only read from replay cosmetics, so every packet that day said
        None while the history named the opponent ("aaronkp" for a51dea64).
        """
        if packet is None:
            return None
        packet.result = result or "unknown"
        packet.replay_path = self._get_latest_replay_path()
        coach = getattr(self, "_coach", None)
        if coach is not None:
            packet.deck_strategy = getattr(coach, "_deck_strategy", None)
        if isinstance(final_state, dict):
            name = final_state.get("opponent_name") or final_state.get("opponent_screen_name")
            if isinstance(name, str) and name.strip():
                packet.opponent_name = name
        if packet.replay_path:
            try:
                from arenamcp.match_history import parse_replay_cosmetics

                cosmetics = parse_replay_cosmetics(packet.replay_path)
                if cosmetics:
                    # Header shape: {Local, Opponent:{ScreenName,...}, BattlefieldId}
                    screen_name = (cosmetics.get("Opponent") or {}).get("ScreenName")
                    packet.opponent_name = screen_name or packet.opponent_name
            except Exception:
                pass
        return packet.save()

    def _bundle_config(self) -> dict:
        """Non-identifying run configuration for the match bundle."""
        config: dict = {}
        for key, attr in (
            ("backend", "backend_name"),
            ("draft_mode", "draft_mode"),
            ("set_code", "set_code"),
        ):
            with contextlib.suppress(Exception):
                config[key] = getattr(self, attr, None)
        with contextlib.suppress(Exception):
            config["served_model"] = self._get_served_model()
        with contextlib.suppress(Exception):
            config["autopilot_engine"] = type(self._autopilot).__name__ if self._autopilot else None
        return config

    def _finish_match_bundle(
        self,
        *,
        result: str | None,
        final_state: dict | None,
        packet_path: Path | None,
        reason: str,
    ) -> None:
        """Build and upload this match's bundle on a background thread (never raises).

        The context captured by ``_begin_match_bundle`` is consumed here, so
        the second game-end path (event signal, then match boundary) is a no-op.
        """
        ctx = getattr(self, "_match_bundle_ctx", None)
        self._match_bundle_ctx = None
        if ctx is not None:
            _clear_live_bundle_context(ctx.bundle_id)
        if ctx is None:
            # Normal after the event signal consumed it (the match boundary
            # follows every game end); anything else is a gap worth seeing.
            level = logging.DEBUG if reason == "match-boundary" else logging.INFO
            logger.log(level, f"[BUNDLE] skipped: no match context ({reason})")
            return
        try:
            from arenamcp import match_bundle

            match_bundle.schedule_upload(
                ctx,
                settings=self.settings,
                result=result or "unknown",
                final_state=final_state,
                packet_path=packet_path,
                advice_history=list(getattr(self, "_advice_history", None) or []),
                config=self._bundle_config(),
                bug_dir=LOG_DIR / "bug_reports",
            )
            logger.debug(f"[BUNDLE] scheduled for {ctx.bundle_id} ({reason})")
        except Exception as e:
            logger.warning(f"[BUNDLE] could not schedule match bundle: {e}")

    def set_share_match_logs(self, enabled: bool) -> bool:
        """Turn match-log sharing on or off (saved)."""
        enabled = bool(enabled)
        self.settings.set("share_match_logs", enabled)
        logger.info("[BUNDLE] match log sharing turned %s", "on" if enabled else "off")
        return enabled

    def _stage_post_match_analysis(
        self,
        *,
        match_result: str | None,
        final_state: dict | None,
        replay_path: str | None,
        match_id: str | None = None,
        advice_history: list[dict] | None = None,
        missed_decisions: list[dict] | None = None,
        reason: str,
        announce_ready: bool = True,
        auto_start: bool | None = None,
    ) -> bool:
        """Persist completed-match data so analysis can be run later."""
        # End-of-match telemetry: sample up to 5 bridge-fallback bugs
        # collected during the match and save them locally. Automatic
        # telemetry never publishes to GitHub.
        try:
            if self._autopilot is not None and hasattr(self._autopilot, "flush_fallback_bugs_for_match"):
                n = self._autopilot.flush_fallback_bugs_for_match()
                if n:
                    logger.info(f"Saved {n} sampled fallback bug(s) locally from match")
        except Exception as e:
            logger.debug(f"flush_fallback_bugs_for_match failed: {e}")

        mid = str(match_id) if match_id is not None else f"match_{self._match_number}"

        # Always record W/L + metadata at game end (even when there's no
        # advice history to analyze) so the Performance tab reflects the
        # last few matches. Written session reviews use saved action evidence.
        try:
            self._write_performance_record(mid, match_result, final_state, replay_path)
        except Exception as e:
            logger.debug(f"performance record write failed: {e}")

        staged_history = list(self._advice_history if advice_history is None else advice_history)
        try:
            self._capture_loss_evidence(
                mid,
                final_state,
                staged_history,
                self._missed_decisions if missed_decisions is None else missed_decisions,
            )
        except Exception:
            logger.exception("Could not capture loss-streak evidence")
        if not staged_history:
            logger.info(f"Skipping post-match staging ({reason}): no advice history")
            return False
        staged = {
            "advice_history": staged_history,
            "missed_decisions": list(
                self._missed_decisions if missed_decisions is None else missed_decisions
            ),
            "result": match_result or "unknown",
            "final_state": deepcopy(final_state) if isinstance(final_state, dict) else final_state,
            "replay_path": replay_path,
        }
        self._staged_analyses[mid] = staged

        # Session feedback uses recorded decisions, not uncalibrated advice scores.

        # Cap at last 3; evict oldest with log
        while len(self._staged_analyses) > 3:
            oldest_key = next(iter(self._staged_analyses))
            logger.info("Evicting oldest staged analysis (%s) — cap of 3 reached", oldest_key)
            del self._staged_analyses[oldest_key]

        logger.info(
            "Staged post-match analysis (%s): entries=%s result=%s replay=%s auto=%s",
            reason,
            len(staged["advice_history"]),
            staged["result"],
            replay_path or "none",
            self._auto_post_match_analysis if auto_start is None else auto_start,
        )

        should_auto_start = self._auto_post_match_analysis if auto_start is None else auto_start
        if should_auto_start:
            return self._start_post_match_analysis_worker(reason=f"{reason}/auto")

        if announce_ready:
            self.ui.status("ANALYSIS", "Ready")
            self.ui.log("[cyan]Match analysis ready. Use Analyze Match or /analyze to run it.[/]")
        return True

    def _start_post_match_analysis_worker(self, reason: str) -> bool:
        """Launch the post-match worker if saved data is available."""
        if self._post_match_analysis_running:
            logger.info(f"Post-match analysis already running; skipping launch ({reason})")
            return False

        # Find a staged analysis to run (prefer most-recently-added)
        mid = None
        staged = None
        if self._staged_analyses:
            mid = next(reversed(self._staged_analyses))
            staged = self._staged_analyses[mid]

        if not staged or not staged.get("advice_history"):
            logger.info(f"No saved post-match data; skipping launch ({reason})")
            return False

        self._post_match_analysis_running = True
        thread = threading.Thread(
            target=self._post_match_analysis_worker,
            daemon=True,
            name="post-match-analysis",
            args=(mid,),
            kwargs={"automatic": reason.endswith("/auto")},
        )
        thread.start()
        logger.info(f"Started post-match analysis worker ({reason})")
        return True

    def _detect_match_result(self) -> str:
        """Detect win/loss from game state.

        Checks multiple sources in priority order:
        1. Persistent ``last_game_result`` field on GameState (survives reset)
        2. Pre-reset snapshot's ``last_game_result``
        3. ``recent_events`` (may be cleared by reset)

        Returns "win", "loss", "draw", or "unknown".
        """
        try:
            from arenamcp.server import game_state as gs

            # Preferred: persistent field set when game_end annotation fires
            if gs.last_game_result:
                return gs.last_game_result

            # Fallback 1: pre-reset snapshot
            if gs._pre_reset_snapshot:
                snap_result = gs._pre_reset_snapshot.get("last_game_result")
                if snap_result:
                    return snap_result

            # Fallback 2: scan recent_events from snapshot (live ones may be cleared)
            snapshot = gs._pre_reset_snapshot or {}
            recent = snapshot.get("recent_events", [])
            if not recent:
                # Try live recent_events
                game_state_dict = self._mcp.get_game_state()
                recent = game_state_dict.get("recent_events", [])
            for event in reversed(recent):
                if event.get("type") == "game_end":
                    return event.get("result", "unknown")
        except Exception as e:
            logger.debug(f"Could not detect match result: {e}")
        return "unknown"

    def _has_explicit_game_end_evidence(self) -> bool:
        """Return True only when GameState has explicit match-end evidence."""
        try:
            server_mod = importlib.import_module("arenamcp.server")
            gs = getattr(server_mod, "game_state", None)
            if gs is None:
                return False
            if gs.game_ended_event.is_set():
                return True
            if getattr(gs, "last_game_result", None):
                return True
            if getattr(gs, "_pre_reset_snapshot", None):
                return True
        except Exception as e:
            logger.debug(f"Could not inspect game-end evidence: {e}")
        return False

    def _extract_replay_context(self, replay_path: str | None) -> str | None:
        """Parse a replay file and extract decision-point context for analysis.

        Returns a compact text summary of key decision points from the replay:
        - Actions the player submitted (OUT messages)
        - Decision requests the GRE sent (ActionsAvailable, SelectTargets, etc.)
        - Turn/phase context for each decision

        Returns None if replay is unavailable or unparseable.
        """
        if not replay_path:
            return None
        try:
            from pathlib import Path

            from arenamcp.arena_replay import ArenaReplay

            rp = Path(replay_path)
            if not rp.exists():
                logger.debug(f"Replay file not found: {replay_path}")
                return None

            replay = ArenaReplay(rp)
            if not replay.load():
                logger.warning(f"Failed to load replay: {replay_path}")
                return None

            lines = [f"REPLAY FILE: {rp.name} ({replay.get_message_count()} messages)"]

            # Extract player submissions (OUT messages) and GRE decision requests
            turn = 0
            phase = ""
            decision_count = 0
            action_count = 0
            max_entries = 80  # Cap to avoid prompt bloat

            for msg in replay.iter_messages():
                if decision_count + action_count >= max_entries:
                    lines.append(f"[...truncated at {max_entries} entries]")
                    break

                # Track turn/phase from game state messages
                gs_msg = msg.get("gameStateMessage", {})
                turn_info = gs_msg.get("turnInfo", {})
                if turn_info:
                    new_turn = turn_info.get("turnNumber", turn)
                    new_phase = turn_info.get("phase", phase)
                    if new_turn != turn or new_phase != phase:
                        turn = new_turn
                        phase = new_phase

                # GRE decision requests (server → client)
                direction = msg.get("_direction", "")
                msg_type = msg.get("type", "")

                if "ActionsAvailableReq" in msg_type:
                    actions_req = msg.get("actionsAvailableReq", {})
                    action_list = actions_req.get("actions", [])
                    cast_names = []
                    for a in action_list:
                        if isinstance(a, dict):
                            at = a.get("actionType", "")
                            grp = a.get("grpId", 0)
                            if "Cast" in str(at) and grp:
                                try:
                                    from arenamcp import server

                                    info = server.get_card_info(grp)
                                    cast_names.append(info.get("name", f"#{grp}"))
                                except Exception:
                                    cast_names.append(f"#{grp}")
                    summary = (
                        f"castable: {', '.join(cast_names)}" if cast_names else f"{len(action_list)} actions"
                    )
                    lines.append(f"  T{turn} {phase}: GRE ActionsAvailable ({summary})")
                    decision_count += 1

                elif "SelectTargetsReq" in msg_type or "SelectNReq" in msg_type:
                    lines.append(f"  T{turn} {phase}: GRE {msg_type.replace('GREMessageType_', '')}")
                    decision_count += 1

                # Player submissions (client → server)
                elif direction == "out":
                    client_msg = msg.get("clientToGREMessage", msg)
                    resp_type = client_msg.get("type", "")
                    if "PerformActionResp" in resp_type or "ActionResp" in resp_type:
                        lines.append(f"  T{turn} {phase}: PLAYER submitted action")
                        action_count += 1
                    elif "PassResp" in resp_type or "PassPriorityResp" in resp_type:
                        pass  # Too noisy
                    elif resp_type and "Resp" in resp_type:
                        lines.append(
                            f"  T{turn} {phase}: PLAYER {resp_type.replace('ClientMessageType_', '')}"
                        )
                        action_count += 1

            lines.append(f"Total: {decision_count} decision points, {action_count} player actions")
            context = "\n".join(lines)
            logger.info(f"Extracted replay context: {len(context)} chars from {rp.name}")
            return context

        except Exception as e:
            logger.warning(f"Failed to extract replay context: {e}", exc_info=True)
            return None

    def _post_match_analysis_worker(self, match_id: str, automatic: bool = False) -> None:
        """Background worker: generate post-match strategic analysis.

        Spawned when a match ends. Uses a dedicated backend to avoid
        lock contention with real-time coaching. ``automatic`` (started by
        auto_post_match_analysis, not the Analyze Match button): the call runs
        at the proxy's background vLLM priority, so the next match's mulligan
        and first decisions go first (review 2026-10-07). It keeps the
        foreground 'coach.postmatch' class: the background lane would drop or
        hold this long call, or have it superseded by the advice score.
        """
        # Pop our match_id from staged so no other worker can claim it.
        # This isolates each match's analysis from BO3 clobbering.
        if match_id not in self._staged_analyses:
            logger.info(f"No staged analysis for match_id={match_id}")
            self._post_match_analysis_running = False
            return
        staged = self._staged_analyses.pop(match_id)

        try:
            advice_history = staged["advice_history"]
            match_result = staged["result"]
            final_state = staged["final_state"]
            replay_path = staged["replay_path"]
            missed_decisions = staged["missed_decisions"]

            if not advice_history:
                logger.info("No advice history for post-match analysis")
                return

            if not self._coach:
                logger.warning("No coach engine for post-match analysis")
                return

            logger.info(
                f"Post-match analysis started: {len(advice_history)} entries, "
                f"result={match_result}, replay={replay_path or 'none'}"
            )
            self.ui.status("ANALYSIS", "Generating post-match analysis...")

            # Structured review runs FIRST and independently of the LLM —
            # deterministic detectors over the match's own artifacts, so the
            # analyze button always yields verifiable, actionable findings
            # even if the prose analysis times out or hallucinates.
            try:
                self._run_match_review(match_id, match_result, advice_history)
            except Exception as e:
                logger.warning(f"match-review failed: {e}")

            # Parse replay file for decision-point context
            replay_context = self._extract_replay_context(replay_path)

            # Compute match duration from advice snapshots
            turns = [
                e.get("game_snapshot", {}).get("turn_number", 0)
                for e in advice_history
                if e.get("game_snapshot")
            ]
            match_duration = max(turns) if turns else 0

            # Extract final life totals
            final_life = {}
            if final_state:
                for p in final_state.get("players", []):
                    final_life[p.get("seat_id")] = p.get("life_total")

            # Extract opponent played cards (names from battlefield/graveyard)
            opponent_cards = []
            if final_state:
                opp_cards = final_state.get("opponent_played_cards", [])
                for card in opp_cards:
                    name = card.get("name") if isinstance(card, dict) else str(card)
                    if name:
                        opponent_cards.append(name)

            # Get deck strategy
            deck_strategy = getattr(self._coach, "_deck_strategy", "") or ""

            # Reuse the existing coaching backend — the match is over so
            # there's no lock contention risk, and the warm connection
            # avoids cold-start timeouts on the proxy server.
            analysis = self._coach.generate_post_match_analysis(
                advice_history=advice_history,
                match_result=match_result,
                match_duration_turns=match_duration,
                deck_strategy=deck_strategy,
                final_life_totals=final_life,
                opponent_played_cards=opponent_cards,
                missed_decisions=missed_decisions,
                replay_context=replay_context,
                **({"priority": _background_priority()} if automatic else {}),
            )

            if not analysis:
                logger.warning("Post-match analysis returned empty")
                self.ui.log(
                    "[yellow]Post-match analysis failed (timeout or empty response). "
                    "Try 'Analyze Match' button to retry.[/]"
                )
                self.ui.status("ANALYSIS", "")
                # Don't clear saved data so manual retry can use it
                return

            # Split off the SPOKEN: summary for TTS
            spoken_summary = ""
            display_analysis = analysis
            if "SPOKEN:" in analysis:
                parts = analysis.rsplit("SPOKEN:", 1)
                display_analysis = parts[0].strip()
                spoken_summary = parts[1].strip()

            # Display in UI
            result_label = (
                "VICTORY"
                if match_result == "win"
                else "DEFEAT"
                if match_result == "loss"
                else "DRAW"
                if match_result == "draw"
                else "MATCH ENDED"
            )
            self.ui.log("")
            self.ui.log(f"[bold cyan]{'═' * 50}[/]")
            self.ui.log(f"[bold green]  POST-MATCH ANALYSIS — {result_label}[/]")
            self.ui.log(f"[bold cyan]{'═' * 50}[/]")
            self.ui.log(display_analysis)
            self.ui.log(f"[bold cyan]{'═' * 50}[/]")
            self.ui.log("")

            self.ui.status("ANALYSIS", f"Match analysis complete ({match_result})")

            # Speak the short summary via TTS
            if spoken_summary:
                self.speak_advice(spoken_summary, blocking=False)

            logger.info(f"Post-match analysis complete: {len(analysis)} chars")

            # Store analysis for inclusion in /bugreport
            # Bug A: deep-copy live game state at completion time so F7
            # bug reports don't mix games in a BO3.
            try:
                self._post_match_snapshot = deepcopy(self._mcp.get_game_state())
            except Exception:
                self._post_match_snapshot = None
            self._post_match_analysis_text = display_analysis
            self._post_match_result = match_result

            # Do not overwrite legacy advice ratings with player-performance grades.
            emit_feedback_request = getattr(self.ui, "emit_post_match_feedback_request", None)
            if callable(emit_feedback_request):
                emit_feedback_request(display_analysis, match_result)
            else:
                self.ui.log(
                    "[bold yellow]Type /bugreport to save a diagnostic report; "
                    "public filing requires an explicit confirmation[/]"
                )

            # Save vision-watchdog detections locally; never file them publicly.
            self._offer_missed_decision_issue(missed_decisions=missed_decisions)

        except Exception as e:
            logger.error(f"Post-match analysis error: {e}", exc_info=True)
            self.ui.log(f"[red]Post-match analysis failed: {e}[/]")
            self.ui.status("ANALYSIS", "")
        finally:
            self._post_match_analysis_running = False

    def _run_match_review(
        self,
        match_id: str,
        match_result: str,
        advice_history: list[dict],
    ) -> None:
        """Deterministic post-match review: detect real, evidenced problems.

        The review is always saved locally. It is never filed publicly on its
        own: high-severity findings are evidence for a human decision, not
        consent to publish. A user who wants to file one can use /bugreport,
        which shows the destination and contents before asking for confirmation.
        """
        from arenamcp.match_review import (
            read_log_slice,
            run_match_review,
            save_review,
            should_file_issue,
        )

        # Log slice from just before the first advice entry.
        since = None
        for e in advice_history or []:
            try:
                since = datetime.fromisoformat(e["timestamp"])
                break
            except (KeyError, ValueError, TypeError):
                continue
        log_slice = ""
        if since is not None:
            log_slice = read_log_slice(LOG_FILE, since - timedelta(seconds=90))

        # Match packet (decisions + FSM outcomes), if one was recorded.
        packet = None
        try:
            packets_dir = Path.home() / ".arenamcp" / "match_packets"
            candidates = sorted(
                packets_dir.glob(f"*{match_id}*.json"),
                key=lambda p: p.stat().st_mtime,
            )
            if candidates:
                with open(candidates[-1], encoding="utf-8") as f:
                    packet = json.load(f)
        except Exception as e:
            logger.debug(f"match-review packet load failed: {e}")

        findings = run_match_review(
            advice_history=advice_history,
            match_result=match_result,
            log_slice=log_slice,
            packet=packet,
        )
        review_path = save_review(match_id, match_result, findings)
        if not findings:
            logger.info("match-review: no findings")
            return

        sev = {"high": 0, "medium": 0, "low": 0}
        for f in findings:
            sev[f.severity] = sev.get(f.severity, 0) + 1
        logger.info(
            f"match-review: {len(findings)} findings "
            f"(high={sev['high']} med={sev['medium']} low={sev['low']}) "
            f"saved={review_path}"
        )
        self.ui.log(
            f"[bold yellow]Match review: {len(findings)} verified finding(s) "
            f"({sev['high']} high, {sev['medium']} medium, {sev['low']} low)[/]"
        )
        for f in findings:
            self.ui.log(f"  [{f.severity}] {f.category}: {f.title}")

        if not should_file_issue(findings):
            self.ui.log("[yellow]Low-severity only — saved locally.[/]")
            return

        # High-severity findings are still only evidence for a human decision.
        # Never read a token or publish here: /bugreport is the explicit,
        # confirmed path for public filing.
        self.ui.log(
            "[yellow]High-severity findings saved locally. Public filing requires "
            "an explicit /bugreport confirmation.[/]"
        )
        logger.info("match-review: findings saved locally; public filing requires explicit consent")

    def _offer_missed_decision_issue(self, missed_decisions: list[dict] | None = None) -> None:
        """Save vision-watchdog detections locally; never file them publicly.

        The watchdog is automatic telemetry. Its detections are useful local
        diagnostics, but they are not consent to publish. A user who wants to
        file one can use /bugreport, which shows the destination and contents
        before asking for confirmation.

        Accepts missed_decisions directly to avoid coupling to instance state.
        Falls back to getattr for callers that still use the old singleton pattern.
        """
        missed = (
            missed_decisions if missed_decisions is not None else getattr(self, "_saved_missed_decisions", [])
        )
        if not missed:
            return

        count = len(missed)
        self.ui.log("")
        self.ui.log(f"[bold yellow]Vision watchdog detected {count} missed decision point(s) this match.[/]")

        try:
            path = self._save_missed_decisions_local(missed)
            self.ui.log(
                f"[yellow]Saved locally: {path}. Public filing requires an explicit "
                "/bugreport confirmation.[/]"
            )
        except Exception as e:
            logger.error(f"Failed to save missed decisions locally: {e}")
            self.ui.log(f"[red]Failed to save missed decisions locally: {e}[/]")

    def _save_missed_decisions_local(self, missed: list[dict]) -> Path:
        """Save missed decisions to a local file (the only automatic destination)."""
        bug_dir = LOG_DIR / "bug_reports"
        bug_dir.mkdir(exist_ok=True)
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        path = bug_dir / f"missed_decisions_{timestamp}.json"
        with open(path, "w") as f:
            json.dump({"missed_decisions": missed, "timestamp": timestamp}, f, indent=2)
        self.ui.log(f"[yellow]Saved missed decisions locally: {path}[/]")
        logger.info(f"Saved {len(missed)} missed decisions to {path}")
        return path

    def trigger_match_analysis(self) -> None:
        """Manually trigger post-match analysis (from Analyze Match button).

        Prefer the most recently completed match if one was staged already.
        """
        if self._post_match_analysis_running:
            self.ui.log("[yellow]Analysis already in progress...[/]")
            return

        _staged_count = len(self._staged_analyses)
        has_saved = _staged_count > 0
        has_current = bool(self._advice_history)

        if has_saved:
            self.ui.log("[cyan]Analyzing the most recently completed match...[/]")
        elif not has_current:
            self.ui.log("[yellow]No advice history to analyze.[/]")
            return
        else:
            self.ui.log("[cyan]Analyzing the current match snapshot...[/]")
            try:
                game_state = self._mcp.get_game_state() if self._mcp else None
            except Exception as e:
                logger.debug(f"Could not capture final game state for post-match: {e}")
                game_state = None

            self._stage_post_match_analysis(
                match_result=self._detect_match_result(),
                final_state=game_state,
                replay_path=self._get_latest_replay_path(),
                reason="manual-current",
                announce_ready=False,
                auto_start=False,
            )

        self._start_post_match_analysis_worker(reason="manual")

    def _write_performance_record(self, match_id, result, final_state, replay_path) -> None:
        """Persist a match into performance history (W/L + metadata)."""
        from arenamcp.match_history import MatchHistory, parse_replay_cosmetics, record_from_game_end

        opponent_cards = []
        if isinstance(final_state, dict):
            opponent_cards = final_state.get("opponent_played_cards", []) or []

        # Mirror the advisor/autopilot labelling used at game end: a paused
        # autopilot did not play this game.
        paused = getattr(getattr(getattr(self, "_autopilot", None), "state", None), "value", None) == "paused"
        autopilot = bool(getattr(self, "_autopilot_enabled", False)) and not paused

        rec = record_from_game_end(
            match_id=match_id or "",
            result=str(result) if result else "unknown",
            game_state_snapshot=final_state or {},
            opponent_cards=opponent_cards,
            replay_path=replay_path or "",
            autopilot=autopilot,
        )
        if isinstance(final_state, dict):
            for key in ("format_name", "event_id", "event_name", "super_format", "match_format"):
                if final_state.get(key) and not rec.format_name:
                    rec.format_name = str(final_state[key]).replace("_", " ").replace("Play ", "").strip()
                    break
        # Best-effort display name: match the recorded deck identity against
        # the deck library parsed from the player log (no bridge round-trip
        # in the game-end path).
        if not rec.deck_name and rec.deck_identity:
            try:
                from arenamcp.deck_library import load_log_decks

                for deck_record in load_log_decks().values():
                    if deck_record.identity() == rec.deck_identity:
                        rec.deck_name = deck_record.name
                        break
            except Exception as error:
                logger.debug("Deck name lookup failed: %s", error)
        if replay_path:
            try:
                cos = parse_replay_cosmetics(replay_path)
                if cos and isinstance(cos.get("Opponent"), dict):
                    rec.opponent_name = cos["Opponent"].get("ScreenName") or rec.opponent_name
            except Exception:
                pass
        history = MatchHistory()
        history.add_record(rec)
        try:
            from arenamcp import cloud_sync

            cloud_sync.sync_match_async(rec)
        except Exception as error:
            logger.debug("Cloud match sync skipped: %s", error)
        try:
            self._maybe_upload_light_replay(rec, final_state)
        except Exception as error:
            logger.debug("Match replay upload skipped: %s", error)
        brief = None
        try:
            brief = self._emit_between_match_brief(history, rec)
        except Exception as error:
            logger.debug("Between-match brief unavailable: %s", error)
        try:
            self._offer_deck_building(history, rec, brief=brief)
        except Exception as error:
            logger.debug("Deck-building invitation unavailable: %s", error)
        try:
            self._maybe_emit_manual_loss_intervention(history, rec, brief=brief)
        except Exception as error:
            logger.debug("Manual loss-streak intervention skipped: %s", error)

    def _maybe_upload_light_replay(self, rec, final_state) -> None:
        """Upload a compact replay when the subscriber opted in for this match mode."""
        from arenamcp import cloud_sync
        from arenamcp.match_replay import should_upload_replay

        replay_mode = str(self.settings.get("replay_mode", "off") or "off").strip().lower()
        if not should_upload_replay(replay_mode, rec.autopilot):
            return
        recorder = getattr(self, "_replay_recorder", None)
        if recorder is None:
            return
        if isinstance(final_state, dict):
            with contextlib.suppress(Exception):
                recorder.record_snapshot(final_state)
        if recorder.step_count <= 0:
            return
        scryfall_cache = None
        with contextlib.suppress(Exception):
            from arenamcp.server import _get_scryfall

            scryfall_cache = _get_scryfall()
        payload = recorder.build_payload(
            match_id=rec.match_id,
            result=rec.result,
            format_name=rec.format_name,
            deck_name=rec.deck_name,
            deck_colors="".join(rec.local_deck_colors or []),
            opponent_colors="".join(rec.opponent_colors_seen or []),
            autopilot=rec.autopilot,
            advice_history=list(getattr(self, "_advice_history", None) or []),
            scryfall_cache=scryfall_cache,
            tier="light",
        )
        if payload:
            acct_hash = cloud_sync.hash_arena_account_id(getattr(rec, "local_account_id", ""))
            if acct_hash:
                payload["arena_account_id"] = acct_hash
            cloud_sync.upload_replay_async(payload)

    def _emit_between_match_brief(self, history, record):
        from arenamcp.between_match_coach import BETWEEN_MATCH_LABEL, summarize_between_matches

        if record.result not in ("win", "loss"):
            return None
        streak = getattr(self, "_auto_queue_streak", None) or {}
        consecutive_losses = int(streak.get("losses", 0) or 0) if record.result == "loss" else 0
        brief = summarize_between_matches(
            history.get_recent(history.total_games),
            record,
            consecutive_losses=consecutive_losses,
        )
        if brief is None:
            return None
        advice = getattr(getattr(self, "ui", None), "advice", None)
        if callable(advice):
            advice(brief.message, BETWEEN_MATCH_LABEL)
        return brief

    def _offer_deck_building(self, history, record, *, brief=None) -> None:
        from arenamcp.deck_recommendation import ADVICE_LABEL, claim_invitation, invitation
        from arenamcp.ladder import RankLog, ranked_ladder
        from arenamcp.watcher import DEFAULT_LOG_PATH, _normalize_log_path

        if record.result not in ("win", "loss") or ranked_ladder(record.format_name) != "Constructed":
            return
        # Never nag the player to build a brand-new deck when their current deck
        # is net-positive or they already have a stronger proven deck to switch back to.
        if brief is not None and brief.action in ("keep_queueing", "switch_deck"):
            return
        reader = getattr(self, "_deck_invitation_rank_log", None)
        if reader is None:
            reader = self._deck_invitation_rank_log = RankLog()
        watcher = getattr(getattr(getattr(self, "_mcp", None), "_server", None), "watcher", None)
        path = getattr(watcher, "log_path", None)
        if not path:
            import os

            from arenamcp.android_link import MIRROR_PATH, game_device

            path = (
                MIRROR_PATH
                if game_device() == "android"
                else os.environ.get("MTGA_LOG_PATH") or DEFAULT_LOG_PATH
            )
        # Bound work in the game-end path. On a large log, continue catching up
        # next time rather than using an old rank snapshot.
        for _ in range(8):
            if not reader.read(_normalize_log_path(path)):
                break
        else:
            return
        snap = reader.snapshot or {}
        if snap:
            acct_id = str(
                getattr(reader, "_account_id", "") or getattr(record, "local_account_id", "") or ""
            ).strip()
            rank_key = (
                acct_id,
                snap.get("constructedClass"),
                snap.get("constructedLevel"),
                snap.get("constructedStep"),
                snap.get("constructedPercentile"),
                snap.get("constructedLeaderboardPlace"),
                snap.get("limitedClass"),
                snap.get("limitedLevel"),
                snap.get("limitedStep"),
                snap.get("limitedPercentile"),
                snap.get("limitedLeaderboardPlace"),
            )
            if rank_key != getattr(self, "_last_synced_rank_tuple", None):
                self._last_synced_rank_tuple = rank_key
                try:
                    from arenamcp import cloud_sync

                    cloud_sync.sync_rank_async(dict(snap), arena_account_id=acct_id or None)
                except Exception as error:
                    logger.debug("Post-match rank sync skipped: %s", error)
        offer = invitation(history.get_recent(history.total_games), reader.snapshot)
        if offer is None:
            return
        if not claim_invitation(history._path.with_name("deck_invitation.json"), record.match_id):
            return
        self.ui.advice(offer.message, ADVICE_LABEL)
        self.speak_advice(
            "Your recent win/loss record suggests trying a new deck. Would you like help building one?",
            blocking=False,
            speech_category="workflow",
        )

    def _maybe_emit_manual_loss_intervention(self, history, record, *, brief=None) -> None:
        """Offer deck help after consecutive Constructed/Brawl losses even when Auto-queue is Off."""
        import time

        from arenamcp.ladder import ranked_ladder

        if getattr(record, "result", "") != "loss":
            return
        if bool(getattr(self, "_auto_queue_enabled", False)):
            return
        format_name = str(getattr(record, "format_name", "") or "")
        fmt_norm = format_name.lower().replace("_", " ").replace("-", " ")
        if ranked_ladder(format_name) == "Limited" or any(
            token in fmt_norm for token in ("draft", "sealed", "limited", "jump in", "jumpin")
        ):
            return
        limit_fn = getattr(self, "_loss_limit", None)
        limit = int(limit_fn()) if callable(limit_fn) else 3
        if limit <= 0:
            return
        match_id = str(getattr(record, "match_id", "") or "")
        base_mid = match_id.rsplit("-g", 1)[0] if match_id else ""
        if match_id and getattr(self, "_last_deck_intervention_match_id", None) == match_id:
            return
        if base_mid and getattr(self, "_last_deck_intervention_base_id", None) == base_mid:
            return
        # Guard against Auto-queue pause having just fired for this exact match before postmatch finished.
        last_at = float(getattr(self, "_last_deck_intervention_at", 0.0) or 0.0)
        if last_at and (time.monotonic() - last_at) < 15.0:
            return

        from arenamcp.between_match_coach import (
            build_deck_intervention_payload,
            trailing_session_losses,
        )

        recent = history.get_recent(history.total_games)
        streak = trailing_session_losses(recent, record)
        if streak < limit or (streak - limit) % limit != 0:
            return

        emitter = getattr(getattr(self, "ui", None), "emit_deck_intervention", None)
        if not callable(emitter):
            return

        deck_identity = str(getattr(record, "deck_identity", "") or "")
        deck_name = str(getattr(record, "deck_name", "") or "")
        deck_id = ""
        legality_issues: list[str] = []
        resolver = getattr(self, "_resolve_intervention_deck_context", None)
        if callable(resolver):
            deck_id, legality_issues = resolver(
                deck_identity=deck_identity,
                deck_name=deck_name,
                format_name=format_name,
            )

        payload = build_deck_intervention_payload(
            mode="manual_streak",
            consecutive_losses=streak,
            brief=brief,
            deck_id=deck_id,
            deck_name=deck_name,
            deck_identity=deck_identity,
            format_name=format_name,
            legality_issues=legality_issues,
            match_id=match_id,
        )
        if match_id:
            self._last_deck_intervention_match_id = match_id
            self._last_deck_intervention_base_id = base_mid
        self._last_deck_intervention_at = time.monotonic()
        emitter(payload)
        speak = getattr(self, "speak_advice", None)
        if callable(speak):
            speak(
                f"That's {streak} losses in a row. Want Coach to help modify this deck or choose a stronger one?",
                blocking=False,
                speech_category="workflow",
            )

    def _record_performance_rating(self, match_id, match_result, analysis) -> None:
        """Best-effort 1-10 rating; degrades silently to W/L-only."""
        rating = self._coach_rating_from_analysis(analysis)
        if rating is None and analysis and self._coach is not None:
            rating = self._rate_match_with_llm(match_result, analysis)
        if rating is not None:
            from arenamcp.match_history import MatchHistory

            MatchHistory().set_rating(match_id or "", rating)

    @staticmethod
    def _coach_rating_from_analysis(analysis) -> int | None:
        """Deterministic 1-10 extraction from the analysis prose (no LLM)."""
        import re

        text = analysis or ""
        patterns = [
            r"(?:rating|score)[^0-9]{0,12}(\d{1,2})\s*/\s*10",
            r"(?:rating|score)[^0-9]{0,12}(\d{1,2})\s*(?:/10|out\s*of\s*10)",
        ]
        for pat in patterns:
            m = re.search(pat, text, re.IGNORECASE)
            if m:
                return max(1, min(10, int(m.group(1))))
        return None

    def _rate_match_with_llm(self, match_result, analysis) -> int | None:
        """Small STRICT-JSON rating call when the prose carried no rating."""
        try:
            import json

            be = getattr(self._coach, "_backend", None)
            if be is None:
                return None
            snippet = (analysis or "")[:2500]
            system = (
                "You are an expert MTG coach grader. Given a match result and"
                " the post-match analysis, rate how WELL THE PLAYER PLAYED"
                " from 1 to 10 (5 = average, 10 = excellent). Output STRICT"
                ' JSON only, with a single field: {"rating": int}.'
            )
            user = f"MATCH RESULT: {match_result}\n\nANALYSIS:\n{snippet}"
            resp = be.complete(
                system,
                user,
                max_tokens=60,
                temperature=0.0,
                request_timeout_s=30,
                **accepted_call_kwargs(be, call_class=POSTMATCH_BACKGROUND_CALL_CLASS),
            )
            if not isinstance(resp, str):
                return None
            start, end = resp.find("{"), resp.rfind("}")
            if start == -1 or end == -1:
                return None
            data = json.loads(resp[start : end + 1])
            val = int(data.get("rating") or 0)
            return max(1, min(10, val)) if val else None
        except Exception as e:
            logger.debug(f"rating LLM call failed: {e}")
            return None

    def _start_auto_advice_score(self, match_id, match_result, advice_history) -> None:
        """Kick a background thread to score advice quality for this match."""
        import threading

        thread = threading.Thread(
            target=self._score_match_advice,
            args=(match_id, match_result, advice_history),
            daemon=True,
            name="auto-advice-score",
        )
        thread.start()

    def _score_match_advice(self, match_id, match_result, advice_history) -> None:
        """One small STRICT-JSON LLM call rating the QUALITY OF THE ADVICE.

        Independent of the larger opt-in prose analysis, so every match gets a
        number automatically. Degrades silently (record stays W/L-only) on any
        error.
        """
        try:
            import json

            be = getattr(self._coach, "_backend", None)
            if be is None or not advice_history:
                return
            lines = []
            for entry in (advice_history or [])[:60]:
                snap = entry.get("game_snapshot") or {}
                turn = snap.get("turn_number", "?")
                phase = snap.get("phase", "?")
                advice = str(entry.get("advice") or "").strip()
                if advice:
                    lines.append(f"Turn {turn} {phase}: {advice[:300]}")
            if not lines:
                return
            user = (
                f"MATCH RESULT: {match_result}\n\n"
                f"COACHING ADVICE GIVEN ({len(lines)} decisions):\n" + "\n".join(lines)
            )
            system = (
                "You are an expert MTG coach grader. Given the match result and the list"
                " of coaching advice the assistant gave at each decision point, rate the"
                " QUALITY OF THE ADVICE from 1 to 10 (5 = average, 10 = expert-equivalent)."
                " Penalize illegal, unclear, or strategically wrong advice. Output STRICT"
                " JSON only: " + '{"rating": int, "reason": "one short sentence"}'
            )
            resp = be.complete(
                system,
                user,
                max_tokens=120,
                temperature=0.0,
                request_timeout_s=30,
                **accepted_call_kwargs(be, call_class=POSTMATCH_BACKGROUND_CALL_CLASS),
            )
            if not isinstance(resp, str):
                return
            start, end = resp.find("{"), resp.rfind("}")
            if start == -1 or end == -1:
                return
            data = json.loads(resp[start : end + 1])
            val = int(data.get("rating") or 0)
            if not val:
                return
            reason = str(data.get("reason") or "").strip()
            from arenamcp.match_history import MatchHistory

            MatchHistory().set_rating(match_id or "", max(1, min(10, val)), reason or None)
        except Exception as e:
            logger.debug(f"auto advice score failed: {e}")
