"""Bounded, local capture of an autopilot failure and the player's recovery."""

from __future__ import annotations

import hashlib
import json
import re
import threading
import time
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_iso_ts(value: Any) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    if isinstance(value, str) and value.strip():
        text = value.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    return None


def _card_names_multiset(cards: Any, limit: int = 40) -> list[str]:
    if not isinstance(cards, list):
        return []
    out: list[str] = []
    for item in cards[:limit]:
        if isinstance(item, str) and item.strip():
            out.append(item.strip()[:100])
        elif isinstance(item, dict):
            name = item.get("name") or item.get("card_name") or item.get("title")
            if isinstance(name, str) and name.strip():
                out.append(name.strip()[:100])
            elif item.get("grp_id") is not None or item.get("grpId") is not None:
                out.append(f"Card#{item.get('grp_id') or item.get('grpId')}")
    return out


def _multiset_diff(before: list[str], after: list[str]) -> tuple[list[str], list[str]]:
    counts: dict[str, int] = {}
    for item in before:
        counts[item] = counts.get(item, 0) + 1
    added: list[str] = []
    for item in after:
        if counts.get(item, 0) > 0:
            counts[item] -= 1
        else:
            added.append(item)
    removed: list[str] = []
    for item, rem in counts.items():
        if rem > 0:
            removed.extend([item] * rem)
    return added[:12], removed[:12]


def _zone_list(state: dict[str, Any], zone_key: str) -> list[str]:
    direct = state.get(zone_key)
    if isinstance(direct, list):
        return _card_names_multiset(direct)
    zones = state.get("zones")
    if isinstance(zones, dict):
        if zone_key == "hand":
            cand = zones.get("my_hand") if isinstance(zones.get("my_hand"), list) else zones.get("hand")
        else:
            cand = zones.get(zone_key)
        if isinstance(cand, list):
            return _card_names_multiset(cand)
    return []


def _compact_event_item(item: Any) -> dict[str, Any] | None:
    if isinstance(item, str) and item.strip():
        return {"detail": item.strip()[:140]}
    if not isinstance(item, dict):
        return None
    out: dict[str, Any] = {}
    for key in ("type", "event", "action", "card", "card_name", "zone", "phase", "instance_id"):
        val = item.get(key)
        if val is not None and val != "":
            out[key] = val if isinstance(val, (int, float, bool)) else str(val)[:120]
    return out or None


def _extract_planned_action_from_report(report: dict[str, Any]) -> dict[str, Any] | None:
    from arenamcp.autopilot_telemetry import compact_action_summary

    ap = report.get("autopilot")
    if not isinstance(ap, dict):
        return None
    for plan_key in ("committed_plan", "current_plan"):
        plan = ap.get(plan_key)
        if isinstance(plan, dict):
            actions = plan.get("actions")
            if isinstance(actions, list) and actions:
                summary = compact_action_summary(actions[0])
                if summary:
                    return summary
    for single_key in ("pending_plan", "plan"):
        plan = ap.get(single_key)
        if isinstance(plan, dict):
            summary = compact_action_summary(plan)
            if summary:
                return summary
    return None


def extract_recovery_action_diffs(
    events: list[dict[str, Any]],
    *,
    max_diffs: int = 20,
) -> list[dict[str, Any]]:
    """Compute compact, redacted-safe state/action diffs from recovery JSONL records."""
    from arenamcp.autopilot_telemetry import compact_action_summary

    if not isinstance(events, list) or len(events) < 2:
        return []

    diffs: list[dict[str, Any]] = []
    prev_state: dict[str, Any] = (
        events[0].get("game_state")
        if isinstance(events[0], dict) and isinstance(events[0].get("game_state"), dict)
        else {}
    )
    prev_actions_len = (
        len(prev_state.get("action_history") or [])
        if isinstance(prev_state.get("action_history"), list)
        else 0
    )
    prev_events_len = (
        len(prev_state.get("recent_events") or []) if isinstance(prev_state.get("recent_events"), list) else 0
    )

    for record in events[1:]:
        if len(diffs) >= max_diffs:
            break
        if not isinstance(record, dict):
            continue
        cur_state = record.get("game_state")
        if not isinstance(cur_state, dict):
            continue

        cur_actions = (
            cur_state.get("action_history") if isinstance(cur_state.get("action_history"), list) else []
        )
        if len(cur_actions) > prev_actions_len:
            raw_new_actions = cur_actions[prev_actions_len:]
        elif cur_actions and cur_actions != (prev_state.get("action_history") or []):
            raw_new_actions = cur_actions[-5:]
        else:
            raw_new_actions = []
        new_actions = [a for a in (compact_action_summary(x) for x in raw_new_actions[:8]) if a]
        prev_actions_len = len(cur_actions)

        cur_events = (
            cur_state.get("recent_events") if isinstance(cur_state.get("recent_events"), list) else []
        )
        if len(cur_events) > prev_events_len:
            raw_new_events = cur_events[prev_events_len:]
        elif cur_events and cur_events != (prev_state.get("recent_events") or []):
            raw_new_events = cur_events[-5:]
        else:
            raw_new_events = []
        new_events = [e for e in (_compact_event_item(x) for x in raw_new_events[:10]) if e]
        prev_events_len = len(cur_events)

        zone_deltas: dict[str, list[str]] = {}
        for zone in ("hand", "battlefield", "graveyard", "stack"):
            added, removed = _multiset_diff(_zone_list(prev_state, zone), _zone_list(cur_state, zone))
            if added:
                zone_deltas[f"{zone}_added"] = added
            if removed:
                zone_deltas[f"{zone}_removed"] = removed

        pd_before = prev_state.get("pending_decision")
        pd_after = cur_state.get("pending_decision")
        pd_before_str = str(pd_before)[:120] if pd_before is not None else None
        pd_after_str = str(pd_after)[:120] if pd_after is not None else None
        pd_changed = pd_before_str != pd_after_str

        if new_actions or new_events or zone_deltas or pd_changed:
            turn_info = cur_state.get("turn") or cur_state.get("turn_info") or {}
            if not isinstance(turn_info, dict):
                turn_info = {}
            diff: dict[str, Any] = {
                "elapsed_s": record.get("elapsed_s"),
                "event": str(record.get("event") or "state_change")[:64],
                "turn": turn_info.get("turn_number"),
                "phase": str(turn_info.get("phase"))[:80] if turn_info.get("phase") else None,
            }
            if pd_changed:
                diff["pending_decision_before"] = pd_before_str
                diff["pending_decision_after"] = pd_after_str
            if new_actions:
                diff["new_actions"] = new_actions
            if new_events:
                diff["new_events"] = new_events
            if zone_deltas:
                diff["zone_deltas"] = zone_deltas
            diffs.append(diff)

        prev_state = cur_state

    return diffs


def _primary_human_action_from_diffs(diffs: list[dict[str, Any]]) -> dict[str, Any] | None:
    for diff in diffs:
        new_actions = diff.get("new_actions")
        if isinstance(new_actions, list) and new_actions:
            first = new_actions[0]
            if isinstance(first, dict) and first:
                return dict(first)
    for diff in diffs:
        new_events = diff.get("new_events")
        if isinstance(new_events, list) and new_events:
            first_ev = new_events[0]
            if isinstance(first_ev, dict) and first_ev:
                out: dict[str, Any] = {
                    "action_type": str(first_ev.get("type") or first_ev.get("action") or "observed_event")[
                        :64
                    ]
                }
                card = first_ev.get("card_name") or first_ev.get("card")
                if card:
                    out["card_name"] = str(card)[:120]
                if first_ev.get("instance_id") is not None:
                    out["instance_ids"] = [first_ev["instance_id"]]
                return out
    for diff in diffs:
        deltas = diff.get("zone_deltas")
        if isinstance(deltas, dict) and deltas:
            for key in ("stack_added", "battlefield_added", "graveyard_added", "hand_removed"):
                items = deltas.get(key)
                if isinstance(items, list) and items:
                    return {"action_type": f"zone_{key}", "card_name": str(items[0])[:120]}
    for diff in diffs:
        before = diff.get("pending_decision_before")
        after = diff.get("pending_decision_after")
        if before and before != after:
            return {
                "action_type": "resolved_decision",
                "detail": f"{before} -> {after or 'cleared'}"[:160],
            }
    return None


def extract_recovery_summary(
    report: dict[str, Any],
    events: list[dict[str, Any]],
) -> dict[str, Any]:
    """Build a compact, non-PII takeover summary + recovery action diffs from a capture.

    Never includes screenshots, speech transcripts, local file paths, raw logs,
    settings, or player names.
    """
    from arenamcp.autopilot_telemetry import (
        build_compact_state_snapshot,
        classify_takeover_attribution,
    )

    recovery = report.get("manual_recovery") if isinstance(report.get("manual_recovery"), dict) else {}
    initial_state = report.get("game_state") if isinstance(report.get("game_state"), dict) else {}
    turn_info = initial_state.get("turn") or initial_state.get("turn_info") or {}
    if not isinstance(turn_info, dict):
        turn_info = {}

    automatic = bool(report.get("automatic", False))
    stuck = report.get("stuck_detection") if isinstance(report.get("stuck_detection"), dict) else {}
    if automatic:
        trigger_reason = str(stuck.get("reason") or "autopilot_stuck")[:120]
    else:
        trigger_reason = "user_autopilot_pause"

    planned_action = _extract_planned_action_from_report(report)
    diffs = extract_recovery_action_diffs(events)
    human_action = _primary_human_action_from_diffs(diffs)
    attribution = classify_takeover_attribution(
        trigger_reason,
        planned_action,
        human_action,
        automatic=automatic,
    )

    ts = (
        _parse_iso_ts(report.get("captured_at"))
        or _parse_iso_ts(recovery.get("started_at"))
        or _parse_iso_ts(report.get("timestamp"))
        or time.time()
    )
    raw_seq = initial_state.get("decision_seq")
    decision_seq = (
        raw_seq if isinstance(raw_seq, int) and not isinstance(raw_seq, bool) and raw_seq >= 0 else None
    )

    return {
        "timestamp": ts,
        "capture_id": str(recovery.get("capture_id") or "")[:100],
        "match_id": str(initial_state.get("match_id") or "").strip(),
        "turn": turn_info.get("turn_number"),
        "phase": str(turn_info.get("phase"))[:80] if turn_info.get("phase") else None,
        "decision_seq": decision_seq,
        "automatic": automatic,
        "trigger_reason": trigger_reason,
        "finish_reason": str(recovery.get("finish_reason") or "")[:64] or None,
        "elapsed_s": recovery.get("elapsed_s"),
        "autopilot_planned_action": planned_action,
        "human_observed_action": human_action,
        "state_snapshot_compact": build_compact_state_snapshot(initial_state),
        "attribution": attribution,
        "recovery_action_diffs": diffs,
    }


def _read_recovery_events(events_path: Path | None, *, max_lines: int = 260) -> list[dict[str, Any]]:
    if events_path is None:
        return []
    try:
        if not events_path.is_file():
            return []
        lines = events_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    out: list[dict[str, Any]] = []
    for line in lines[:max_lines]:
        if not line.strip():
            continue
        try:
            parsed = json.loads(line)
        except ValueError:
            continue
        if isinstance(parsed, dict):
            out.append(parsed)
    return out


def load_recovery_summary_from_files(report_path: Path) -> dict[str, Any] | None:
    """Load an ``autopilot_bug_<id>.json`` + sibling ``_recovery.jsonl`` into a compact summary."""
    path = Path(report_path)
    try:
        report = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except Exception:
        return None
    if not isinstance(report, dict):
        return None

    events_path = path.parent / f"{path.stem}_recovery.jsonl"
    if not events_path.is_file():
        raw_ev = (
            (report.get("manual_recovery") or {}).get("events_path")
            if isinstance(report.get("manual_recovery"), dict)
            else None
        )
        if isinstance(raw_ev, str) and raw_ev.strip():
            candidate = Path(raw_ev)
            try:
                if candidate.resolve().parent == path.resolve().parent and candidate.is_file():
                    events_path = candidate
            except OSError:
                pass
    events = _read_recovery_events(events_path)
    return extract_recovery_summary(report, events)


def capture_mtga_screenshot(directory: Path, stem: str) -> dict[str, str]:
    """Capture only Arena's window rectangle, using the existing desktop locator."""
    import sys

    from arenamcp.screen_capture import require_screen_capture_access

    require_screen_capture_access()

    from PIL import ImageGrab

    from arenamcp.desktop.window_tracking import get_mtga_window_rect

    rect = get_mtga_window_rect()
    if rect is None:
        return {}
    left, top, width, height = rect
    if width <= 0 or height <= 0:
        return {}
    directory.mkdir(parents=True, exist_ok=True)
    kwargs = {"all_screens": True} if sys.platform == "win32" else {}
    image = ImageGrab.grab(bbox=(left, top, left + width, top + height), **kwargs)
    path = directory / f"{stem}_mtga.png"
    image.save(str(path), "PNG")
    return {"mtga": str(path)}


class AutopilotBugCapture:
    """Persist the initial diagnostics plus observed manual-recovery transitions.

    State transitions are observations, not claims about which mouse click caused
    an action. Arena's action_history/recent_events remain attached as evidence.
    There is no input interception, screen video, model call, or network upload.
    """

    def __init__(
        self,
        report_dir: Path,
        *,
        max_duration_s: float = 120.0,
        max_events: int = 240,
        max_bytes: int = 8 * 1024 * 1024,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.report_dir = Path(report_dir)
        self.max_duration_s = max_duration_s
        self.max_events = max_events
        self.max_bytes = max_bytes
        self._clock = clock
        self._lock = threading.RLock()
        self._active = False
        self._capture_id = ""
        self._report: dict[str, Any] = {}
        self.report_path: Path | None = None
        self._events_path: Path | None = None
        self._started = 0.0
        self._event_count = 0
        self._bytes = 0
        self._last_signature = ""
        self._match_id: Any = None

    @property
    def active(self) -> bool:
        return self._active

    @property
    def status(self) -> dict[str, Any]:
        with self._lock:
            recovery = self._report.get("manual_recovery", {})
            return {
                "capture_id": self._capture_id,
                "automatic": bool(self._report.get("automatic", False)),
                "phase": "recording" if self._active else "completed",
                "path": str(self.report_path or ""),
                "event_count": self._event_count,
                "elapsed_s": round(max(0.0, self._clock() - self._started), 1),
                "finish_reason": recovery.get("finish_reason"),
                "message": (
                    "Autopilot paused — recording your recovery for up to two minutes. Resume autopilot when finished."
                    if self._active
                    else "Recovery capture saved locally."
                ),
            }

    def begin(self, capture_id: str, initial_report: dict[str, Any]) -> Path:
        with self._lock:
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", capture_id):
                raise ValueError("Invalid autopilot bug capture ID")
            if capture_id == self._capture_id and self.report_path is not None:
                return self.report_path
            if self._active:
                self.finish("superseded")
            self.report_dir.mkdir(parents=True, exist_ok=True)
            self._capture_id = capture_id
            self.report_path = self.report_dir / f"autopilot_bug_{capture_id}.json"
            self._events_path = self.report_dir / f"autopilot_bug_{capture_id}_recovery.jsonl"
            # Serialize now: later mutation/clearing of the planner must not
            # change what was captured before the pause.
            self._report = json.loads(json.dumps(initial_report, default=str))
            from arenamcp import __version__

            self._report.setdefault("version", __version__)
            self._report.setdefault("timestamp", _now())
            self._report["reason"] = "Autopilot bug — manual recovery capture"
            self._report["manual_recovery"] = {
                "capture_id": capture_id,
                "status": "recording",
                "started_at": _now(),
                "events_path": str(self._events_path),
                "max_duration_s": self.max_duration_s,
                "max_events": self.max_events,
                "max_bytes": self.max_bytes,
                "observation_source": "Arena game state, action history, and recent events while autopilot is paused",
            }
            self._started = self._clock()
            self._event_count = 0
            self._bytes = 0
            self._last_signature = ""
            self._match_id = (self._report.get("game_state") or {}).get("match_id")
            self._events_path.write_text("", encoding="utf-8")
            self._active = True
            try:
                self._write_report()
                self._append_state(self._report.get("game_state") or {}, "initial")
            except Exception:
                self._active = False
                raise
            return self.report_path

    def attach_screenshots(self, capture_id: str, screenshots: dict[str, str], *, error: str = "") -> bool:
        with self._lock:
            if capture_id != self._capture_id or self.report_path is None:
                return False
            self._report.setdefault("screenshots", {}).update(screenshots)
            if error:
                self._report["screenshot_error"] = error
            self._write_report()
            return True

    def observe(self, game_state: dict[str, Any], *, autopilot_active: bool = False) -> bool:
        """Record a changed state; return true only when this call finalizes capture."""
        with self._lock:
            if not self._active:
                return False
            match_id = game_state.get("match_id")
            if match_id and self._match_id and match_id != self._match_id:
                self.finish("match_changed")
                return True
            if autopilot_active:
                self._append_state(game_state, "autopilot_resuming")
                self.finish("autopilot_resumed")
                return True
            if self._clock() - self._started >= self.max_duration_s:
                self.finish("time_limit")
                return True
            if self._match_id is None and match_id:
                self._match_id = match_id
            self._append_state(game_state, "state_change")
            if not self._active:
                return True
            if (
                game_state.get("game_over")
                or game_state.get("last_game_result")
                or (self._match_id is not None and "match_id" in game_state and match_id is None)
            ):
                self.finish("match_ended")
                return True
            return False

    def finish(self, reason: str) -> Path | None:
        with self._lock:
            if not self._active:
                return self.report_path
            self._active = False
            self._report["manual_recovery"].update(
                {
                    "status": "completed",
                    "finished_at": _now(),
                    "finish_reason": reason,
                    "elapsed_s": round(max(0.0, self._clock() - self._started), 3),
                    "event_count": self._event_count,
                    "bytes": self._bytes,
                }
            )
            self._write_report()
            return self.report_path

    def _append_state(self, game_state: dict[str, Any], event: str) -> None:
        # Immutable deck definitions are in the initial report. Keep each
        # subsequent board/decision/action snapshot small enough to write fast.
        state = {
            key: value
            for key, value in game_state.items()
            if key not in {"deck_cards", "sideboard_cards", "library_summary", "deck_context"}
        }
        packed = json.dumps(state, sort_keys=True, separators=(",", ":"), default=str)
        signature = hashlib.sha256(packed.encode()).hexdigest()
        if signature == self._last_signature:
            return
        record = {
            "timestamp": _now(),
            "elapsed_s": round(max(0.0, self._clock() - self._started), 3),
            "event": event,
            "game_state": state,
        }
        line = (json.dumps(record, separators=(",", ":"), default=str) + "\n").encode("utf-8")
        if self._event_count >= self.max_events or self._bytes + len(line) > self.max_bytes:
            self.finish("event_limit" if self._event_count >= self.max_events else "size_limit")
            return
        assert self._events_path is not None
        with self._events_path.open("ab") as stream:
            stream.write(line)
        self._last_signature = signature
        self._event_count += 1
        self._bytes += len(line)

    def get_recovery_summary(self) -> dict[str, Any]:
        """Return a compact, non-PII takeover summary and recovery action diffs."""
        with self._lock:
            report_copy = json.loads(json.dumps(self._report, default=str)) if self._report else {}
            events = _read_recovery_events(self._events_path)
        return extract_recovery_summary(report_copy, events)

    def _write_report(self) -> None:
        assert self.report_path is not None
        temporary = self.report_path.with_suffix(".tmp")
        temporary.write_text(json.dumps(self._report, indent=2, default=str), encoding="utf-8")
        temporary.replace(self.report_path)
