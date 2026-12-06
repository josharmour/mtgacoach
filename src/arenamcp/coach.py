"""Read-only spoken coaching loop tailing MTGA's Player.log."""

from __future__ import annotations

import logging
import threading
import time
from collections import deque
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any

from arenamcp.draft_eval import evaluate_pack, format_pick_recommendation
from arenamcp.draftstate import DraftState, create_draft_handler
from arenamcp.gamestate import GameState, create_game_state_handler
from arenamcp.llm_backend import LLMBackend, create_backend
from arenamcp.mtgadb import MTGADatabase
from arenamcp.parser import LogParser
from arenamcp.scryfall import ScryfallCache
from arenamcp.watcher import MTGALogWatcher

logger = logging.getLogger(__name__)

SYSTEM_PROMPT = (
    "You are a concise Magic: The Gathering Arena voice coach. "
    "Give clear, spoken-friendly advice in 2 short sentences: state the best play first, "
    "then briefly explain why. Never use markdown bullets or headings."
)


class CoachEngine:
    """Coordinates Player.log tailing, board/draft tracking, and spoken advice."""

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
        self._backend = backend

        self.game_state = GameState()
        self.draft_state = DraftState()
        self.parser = LogParser()
        self.parser.register_handler("GreToClientEvent", create_game_state_handler(self.game_state))
        self.parser.register_handler("GameStateMessage", create_game_state_handler(self.game_state))
        self.parser.register_handler("MulliganReq", create_game_state_handler(self.game_state))
        self.parser.register_handler(
            "MatchGameRoomStateChangedEvent", create_game_state_handler(self.game_state)
        )
        draft_handler = create_draft_handler(self.draft_state)
        for ev in (
            "Draft.Notify",
            "DraftPack",
            "CardsInPack",
            "DraftStatus",
            "BotDraft_DraftPick",
            "Draft.MakeHumanDraftPick",
            "Event_PlayerDraftMakePick",
            "EventName",
        ):
            self.parser.register_handler(ev, lambda p, _ev=ev: draft_handler(_ev, p))

        self.watcher = MTGALogWatcher(log_path=log_path, callback=self._on_log_chunk)
        self._running = False
        self._thread: threading.Thread | None = None
        self._last_advice: str = ""
        self._last_trigger_key: tuple[int, int, str, str] | None = None
        self._last_draft_pack: tuple[int, int, tuple[int, ...]] | None = None
        self._lock = threading.Lock()
        self._advice_lock = threading.Lock()
        self._recent_llm_calls: deque[dict[str, Any]] = deque(maxlen=10)

    def set_backend(self, backend: LLMBackend) -> None:
        with self._lock:
            self._backend = backend
            self._last_trigger_key = None

    def _get_backend(self) -> LLMBackend:
        with self._lock:
            if self._backend is None:
                self._backend = create_backend()
            return self._backend

    def _emit_status(self, msg: str) -> None:
        if self._on_status:
            self._on_status(msg)

    def _record_llm_call(self, entry: dict[str, Any]) -> None:
        with self._lock:
            self._recent_llm_calls.append(entry)

    def get_recent_llm_calls(self) -> list[dict[str, Any]]:
        """Return recent advice requests and responses for debug reports."""
        with self._lock:
            return [dict(item) for item in self._recent_llm_calls]

    def _emit_advice(self, text: str) -> None:
        clean = " ".join((text or "").split()).strip()
        if not clean:
            return
        self._last_advice = clean
        if self._on_advice:
            self._on_advice(clean)

    def _on_log_chunk(self, chunk: str) -> None:
        self.parser.process_chunk(chunk)
        snap = self.game_state.get_snapshot()
        if self._on_state:
            self._on_state(snap)

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self.watcher.start()
        self._emit_status(f"Watching Arena log: {self.watcher.log_path}")
        self._thread = threading.Thread(target=self._loop, daemon=True, name="open-coach-loop")
        self._thread.start()

    def stop(self) -> None:
        self._running = False
        self.watcher.stop()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)

    def request_advice(self, *, force: bool = False) -> str:
        if not self._advice_lock.acquire(blocking=False):
            if force:
                self._emit_status("Already thinking — waiting for current response…")
            return ""
        try:
            snap = self.game_state.get_snapshot()
            if not snap.get("turn", {}).get("turn_number") and not snap.get("pending_decision"):
                if force:
                    self._emit_status("Waiting for an active Arena match in Player.log.")
                return ""
            summary = self.game_state.format_board_summary()
            prompt = f"Current MTGA board state:\n{summary}\n\nWhat is the best play right now?"
            ts = datetime.now(timezone.utc).isoformat()
            started = time.monotonic()
            provider = ""
            model = ""
            try:
                backend = self._get_backend()
                provider = str(getattr(backend, "provider_name", "") or "")
                model = str(getattr(backend, "model", "") or "")
                self._emit_status(f"Thinking with {provider} ({model})…")
                advice = backend.chat(SYSTEM_PROMPT, prompt)
                elapsed_ms = round((time.monotonic() - started) * 1000.0, 1)
                self._record_llm_call(
                    {
                        "timestamp_utc": ts,
                        "provider": provider,
                        "model": model,
                        "force": force,
                        "elapsed_ms": elapsed_ms,
                        "board_summary": summary,
                        "prompt": prompt,
                        "advice": advice or "",
                        "error": "" if advice else "empty_response",
                    }
                )
                if not advice:
                    self._emit_status("Model returned empty advice — try another model or press F5.")
                    return ""
                self._emit_advice(advice)
                self._emit_status(f"Advice ready ({model})")
                return advice
            except Exception as exc:
                elapsed_ms = round((time.monotonic() - started) * 1000.0, 1)
                self._record_llm_call(
                    {
                        "timestamp_utc": ts,
                        "provider": provider,
                        "model": model,
                        "force": force,
                        "elapsed_ms": elapsed_ms,
                        "board_summary": summary,
                        "prompt": prompt,
                        "advice": "",
                        "error": str(exc),
                    }
                )
                self._emit_status(f"Model error: {exc}")
                logger.warning("Advice request failed: %s", exc)
                return ""
        finally:
            self._advice_lock.release()

    def repeat_last_advice(self) -> str:
        if self._last_advice and self._on_advice:
            self._on_advice(self._last_advice)
        return self._last_advice

    def _check_draft_pack(self) -> None:
        if not self.draft_state.is_active or not self.draft_state.current_pack:
            return
        key = (
            self.draft_state.pack_number,
            self.draft_state.pick_number,
            tuple(self.draft_state.current_pack),
        )
        if key == self._last_draft_pack:
            return
        self._last_draft_pack = key
        try:
            evals = evaluate_pack(
                self.draft_state.current_pack,
                self.draft_state.picked_cards,
                self.draft_state.set_code,
                ScryfallCache(),
                MTGADatabase(),
            )
            rec = format_pick_recommendation(
                evals, self.draft_state.pack_number, self.draft_state.pick_number
            )
            self._emit_advice(rec)
        except Exception as exc:
            logger.debug("Draft evaluation skipped: %s", exc)

    def _loop(self) -> None:
        while self._running:
            try:
                self.watcher.poll()
                self._check_draft_pack()
                snap = self.game_state.get_snapshot()
                turn = snap["turn"]
                local = snap["local_seat_id"]
                is_your_decision = (
                    not snap["game_over"]
                    and turn["turn_number"] > 0
                    and (turn["priority_player"] == local or bool(snap["pending_decision"]))
                )
                trigger_key = (
                    turn["turn_number"],
                    turn["priority_player"],
                    turn["phase"],
                    snap["pending_decision"],
                )
                if is_your_decision and trigger_key != self._last_trigger_key:
                    self._last_trigger_key = trigger_key
                    self.request_advice()
            except Exception as exc:
                logger.debug("Coach loop tick error: %s", exc)
            time.sleep(0.5)
