"""Autopilot telemetry, debug info, bug reporting, and takeover tracking mixin.

Extracted from autopilot.py: methods are mixed back into AutopilotEngine, plus
module-level structured takeover event tracking for match bundles.
"""

from __future__ import annotations

import copy
import logging
import threading
import time
from collections import OrderedDict
from typing import Any

from arenamcp.action_planner import ActionType, GameAction

logger = logging.getLogger(__name__)

TAKEOVER_ATTRIBUTIONS = frozenset({"human_override", "human_recovery", "unknown"})
MAX_TAKEOVER_EVENTS_PER_MATCH = 50
MAX_TRACKED_MATCHES = 20

_RECOVERY_TRIGGER_TOKENS = (
    "stuck",
    "recovery",
    "manual_required",
    "manual_recovery",
    "pause_recovery",
    "timeout",
    "stall",
    "no_progress",
    "loop",
    "fallback",
    "automatic_capture",
)

_ACTION_TYPE_ALIASES = {
    "cast": "cast_spell",
    "play": "play_land",
    "activate": "activate_ability",
    "attack": "declare_attackers",
    "block": "declare_blockers",
    "pass": "pass_priority",
}

_FORBIDDEN_TELEMETRY_KEYS = frozenset(
    {
        "player_names",
        "opponent_name",
        "opponent_screen_name",
        "playerName",
        "screenName",
        "userId",
        "sessionId",
        "clientId",
        "machineId",
        "screenshots",
        "screenshot_error",
        "screenshot_path",
        "speech_transcript",
        "raw_gre_events",
        "recent_logs",
        "bepinex_log",
        "mtga_log",
        "settings",
        "llm_context",
        "voice_advice",
        "planned_voice_advice",
        "email",
        "license_key",
        "api_key",
    }
)

_TAKEOVER_LOCK = threading.Lock()
_TAKEOVER_EVENTS_BY_MATCH: OrderedDict[str, list[dict[str, Any]]] = OrderedDict()


def _normalize_action_type(value: Any) -> str:
    raw = str(getattr(value, "value", value) or "").strip().lower()
    return _ACTION_TYPE_ALIASES.get(raw, raw)


def _strip_forbidden(obj: Any, *, depth: int = 0) -> Any:
    if depth > 6:
        return None
    if isinstance(obj, dict):
        return {
            k: _strip_forbidden(v, depth=depth + 1)
            for k, v in obj.items()
            if isinstance(k, str) and k not in _FORBIDDEN_TELEMETRY_KEYS
        }
    if isinstance(obj, list):
        return [_strip_forbidden(v, depth=depth + 1) for v in obj[:30]]
    if isinstance(obj, (str, int, float, bool)) or obj is None:
        return obj
    return str(obj)[:200]


def compact_action_summary(action: Any) -> dict[str, Any] | None:
    """Project a GameAction, action dict, or string into a compact non-PII summary."""
    if action is None:
        return None
    if isinstance(action, str):
        text = action.strip()
        if not text:
            return None
        return {"action_type": _normalize_action_type(text[:64]), "detail": text[:160]}
    if isinstance(action, dict):
        action_type = _normalize_action_type(
            action.get("action_type") or action.get("action") or action.get("type") or ""
        )
        card_name = str(action.get("card_name") or action.get("card") or "").strip()
        out: dict[str, Any] = {}
        if action_type:
            out["action_type"] = action_type
        if card_name:
            out["card_name"] = card_name[:120]
        targets = action.get("target_names") or action.get("targets") or action.get("target")
        if isinstance(targets, str) and targets.strip():
            out["target_names"] = [targets.strip()[:120]]
        elif isinstance(targets, list):
            clean_targets = [str(t).strip()[:120] for t in targets[:8] if str(t).strip()]
            if clean_targets:
                out["target_names"] = clean_targets
        attackers = action.get("attacker_names") or action.get("attackers")
        if isinstance(attackers, list):
            clean_atk = [str(a).strip()[:120] for a in attackers[:16] if str(a).strip()]
            if clean_atk:
                out["attacker_names"] = clean_atk
        blockers = action.get("blocker_assignments") or action.get("blockers")
        if isinstance(blockers, dict) and blockers:
            out["blocker_assignments"] = {str(k)[:120]: str(v)[:120] for k, v in list(blockers.items())[:16]}
        select_cards = action.get("select_card_names") or action.get("selected_cards")
        if isinstance(select_cards, list):
            clean_sel = [str(c).strip()[:120] for c in select_cards[:12] if str(c).strip()]
            if clean_sel:
                out["select_card_names"] = clean_sel
        instance_ids = action.get("instance_ids")
        if isinstance(instance_ids, list):
            clean_ids = [i for i in instance_ids[:16] if isinstance(i, int) and not isinstance(i, bool)]
            if clean_ids:
                out["instance_ids"] = clean_ids
        for num_key in ("modal_index", "numeric_value", "x"):
            val = action.get(num_key)
            if isinstance(val, int) and not isinstance(val, bool):
                out["numeric_value" if num_key == "x" else num_key] = val
        detail = action.get("detail") or action.get("label")
        if isinstance(detail, str) and detail.strip() and "card_name" not in out:
            out["detail"] = detail.strip()[:160]
        return out or None

    # GameAction-like object
    action_type = _normalize_action_type(getattr(action, "action_type", None))
    card_name = str(getattr(action, "card_name", "") or "").strip()
    out = {}
    if action_type:
        out["action_type"] = action_type
    if card_name:
        out["card_name"] = card_name[:120]
    target_names = getattr(action, "target_names", None) or []
    if target_names:
        out["target_names"] = [str(t)[:120] for t in list(target_names)[:8]]
    attacker_names = getattr(action, "attacker_names", None) or []
    if attacker_names:
        out["attacker_names"] = [str(a)[:120] for a in list(attacker_names)[:16]]
    blocker_assignments = getattr(action, "blocker_assignments", None) or {}
    if isinstance(blocker_assignments, dict) and blocker_assignments:
        out["blocker_assignments"] = {
            str(k)[:120]: str(v)[:120] for k, v in list(blocker_assignments.items())[:16]
        }
    select_names = getattr(action, "select_card_names", None) or []
    if select_names:
        out["select_card_names"] = [str(c)[:120] for c in list(select_names)[:12]]
    modal_index = getattr(action, "modal_index", None)
    if isinstance(modal_index, int) and not isinstance(modal_index, bool):
        out["modal_index"] = modal_index
    numeric_value = getattr(action, "numeric_value", None)
    if isinstance(numeric_value, int) and not isinstance(numeric_value, bool):
        out["numeric_value"] = numeric_value
    return out or None


def _card_label(card: Any) -> str:
    if isinstance(card, str):
        return card.strip()[:100]
    if isinstance(card, dict):
        for key in ("name", "card_name", "title"):
            val = card.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()[:100]
        grp = card.get("grp_id") or card.get("grpId")
        if grp is not None:
            return f"Card#{grp}"
    return ""


def build_compact_state_snapshot(game_state: dict[str, Any] | None) -> dict[str, Any] | None:
    """Build a compact, strictly non-PII board summary for takeover telemetry."""
    if not isinstance(game_state, dict) or not game_state:
        return None
    turn_raw = game_state.get("turn") or game_state.get("turn_info") or {}
    turn_dict = turn_raw if isinstance(turn_raw, dict) else {}

    snapshot: dict[str, Any] = {}
    if turn_dict.get("turn_number") is not None:
        snapshot["turn"] = turn_dict.get("turn_number")
    if turn_dict.get("phase"):
        snapshot["phase"] = str(turn_dict.get("phase"))[:80]
    if turn_dict.get("step"):
        snapshot["step"] = str(turn_dict.get("step"))[:80]
    if turn_dict.get("active_player") is not None:
        snapshot["active_player"] = turn_dict.get("active_player")
    if game_state.get("local_seat_id") is not None:
        snapshot["local_seat_id"] = game_state.get("local_seat_id")

    players = game_state.get("players")
    if isinstance(players, list) and players:
        life_totals = []
        for p in players[:4]:
            if not isinstance(p, dict):
                continue
            entry: dict[str, Any] = {}
            for k in ("seat_id", "system_seat_id", "life_total", "life", "is_local"):
                if k in p:
                    entry[k] = p[k]
            if entry:
                life_totals.append(entry)
        if life_totals:
            snapshot["life_totals"] = life_totals

    zones = game_state.get("zones") if isinstance(game_state.get("zones"), dict) else {}
    hand_raw = game_state.get("hand")
    if not isinstance(hand_raw, list):
        hand_raw = zones.get("my_hand") if isinstance(zones.get("my_hand"), list) else zones.get("hand")
    if isinstance(hand_raw, list):
        hand_names = [label for label in (_card_label(c) for c in hand_raw[:15]) if label]
        snapshot["hand_count"] = len(hand_raw)
        if hand_names:
            snapshot["hand"] = hand_names

    bf_raw = game_state.get("battlefield")
    if not isinstance(bf_raw, list):
        bf_raw = zones.get("battlefield")
    if isinstance(bf_raw, list) and bf_raw:
        permanents = []
        for perm in bf_raw[:30]:
            label = _card_label(perm)
            if not label:
                continue
            if isinstance(perm, dict):
                item: dict[str, Any] = {"name": label}
                if perm.get("owner_seat_id") is not None:
                    item["owner"] = perm.get("owner_seat_id")
                elif perm.get("controller_seat_id") is not None:
                    item["owner"] = perm.get("controller_seat_id")
                if perm.get("is_tapped") or perm.get("tapped"):
                    item["tapped"] = True
                if perm.get("power") is not None and perm.get("toughness") is not None:
                    item["pt"] = f"{perm.get('power')}/{perm.get('toughness')}"
                permanents.append(item)
            else:
                permanents.append({"name": label})
        if permanents:
            snapshot["battlefield"] = permanents

    stack_raw = game_state.get("stack")
    if not isinstance(stack_raw, list):
        stack_raw = zones.get("stack")
    if isinstance(stack_raw, list) and stack_raw:
        stack_names = [label for label in (_card_label(c) for c in stack_raw[:10]) if label]
        if stack_names:
            snapshot["stack"] = stack_names

    gy_raw = game_state.get("graveyard")
    if not isinstance(gy_raw, list):
        gy_raw = zones.get("graveyard")
    if isinstance(gy_raw, list):
        snapshot["graveyard_count"] = len(gy_raw)

    if game_state.get("pending_decision") is not None:
        pd = game_state.get("pending_decision")
        snapshot["pending_decision"] = str(pd)[:120] if not isinstance(pd, dict) else _strip_forbidden(pd)
    if game_state.get("decision_context") is not None:
        snapshot["decision_context"] = _strip_forbidden(game_state.get("decision_context"))
    if game_state.get("_bridge_request_type"):
        snapshot["bridge_request_type"] = str(game_state.get("_bridge_request_type"))[:80]

    legal = game_state.get("legal_actions")
    if isinstance(legal, list) and legal:
        snapshot["legal_actions"] = [str(a)[:100] for a in legal[:20]]

    return snapshot or None


def _actions_semantically_equal(
    planned: dict[str, Any] | None,
    observed: dict[str, Any] | None,
) -> bool:
    if not planned or not observed:
        return False
    p_type = _normalize_action_type(planned.get("action_type"))
    o_type = _normalize_action_type(observed.get("action_type"))
    if p_type and o_type and p_type != o_type:
        return False
    p_card = str(planned.get("card_name") or "").strip().lower()
    o_card = str(observed.get("card_name") or "").strip().lower()
    if p_card and o_card and p_card != o_card:
        return False
    if p_type == "declare_attackers" or o_type == "declare_attackers":
        p_atk = {str(a).strip().lower() for a in (planned.get("attacker_names") or []) if str(a).strip()}
        o_atk = {str(a).strip().lower() for a in (observed.get("attacker_names") or []) if str(a).strip()}
        if p_atk and o_atk and p_atk != o_atk:
            return False
    p_num = planned.get("numeric_value")
    o_num = observed.get("numeric_value")
    if p_num is not None and o_num is not None and p_num != o_num:
        return False
    p_mod = planned.get("modal_index")
    o_mod = observed.get("modal_index")
    if p_mod is not None and o_mod is not None and p_mod != o_mod:
        return False
    return bool(p_type or p_card) and bool(o_type or o_card)


def classify_takeover_attribution(
    trigger_reason: str,
    autopilot_planned_action: dict[str, Any] | None,
    human_observed_action: dict[str, Any] | None,
    *,
    automatic: bool | None = None,
) -> str:
    """Distinguish ``human_override``, ``human_recovery``, and ``unknown``.

    - ``unknown``: no human action was observed (e.g. plan expiration alone).
    - ``human_recovery``: autopilot stalled/paused (or had no conflicting plan /
      failed to execute the planned move) and the human recovered the state.
    - ``human_override``: autopilot had a concrete planned action and the human
      took a different legal action instead.
    """
    if not human_observed_action:
        return "unknown"
    if automatic is True:
        return "human_recovery"
    reason_lower = str(trigger_reason or "").strip().lower()
    if any(token in reason_lower for token in _RECOVERY_TRIGGER_TOKENS):
        return "human_recovery"
    if not autopilot_planned_action:
        return "human_recovery"
    if _actions_semantically_equal(autopilot_planned_action, human_observed_action):
        return "human_recovery"
    return "human_override"


def _resolve_active_trace_field(key: str) -> Any:
    try:
        from arenamcp.backends.proxy import get_trace_context

        return get_trace_context().get(key)
    except Exception:
        return None


def _record_takeover_event_internal(
    *,
    timestamp: float | None = None,
    match_id: str | None = None,
    turn: int | None = None,
    phase: str | None = None,
    decision_seq: int | None = None,
    trigger_reason: str = "",
    autopilot_planned_action: Any = None,
    human_observed_action: Any = None,
    state_snapshot_compact: dict[str, Any] | None = None,
    game_state: dict[str, Any] | None = None,
    attribution: str | None = None,
    automatic: bool | None = None,
    capture_id: str | None = None,
    recovery_action_diffs: list[dict[str, Any]] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Internal helper returning ``(live_stored_record, public_copy)``."""
    gs = game_state if isinstance(game_state, dict) else {}
    turn_info = gs.get("turn") or gs.get("turn_info") or {}
    if not isinstance(turn_info, dict):
        turn_info = {}

    resolved_match_id = str(
        match_id or gs.get("match_id") or _resolve_active_trace_field("match_id") or ""
    ).strip()
    resolved_turn = turn if turn is not None else turn_info.get("turn_number")
    resolved_phase = phase if phase is not None else turn_info.get("phase")
    if decision_seq is None:
        raw_seq = gs.get("decision_seq")
        if raw_seq is None:
            raw_seq = _resolve_active_trace_field("decision_seq")
        decision_seq = (
            raw_seq if isinstance(raw_seq, int) and not isinstance(raw_seq, bool) and raw_seq >= 0 else None
        )
    elif isinstance(decision_seq, bool) or not isinstance(decision_seq, int) or decision_seq < 0:
        decision_seq = None

    planned_compact = compact_action_summary(autopilot_planned_action)
    observed_compact = compact_action_summary(human_observed_action)
    snapshot = (
        _strip_forbidden(state_snapshot_compact)
        if isinstance(state_snapshot_compact, dict)
        else build_compact_state_snapshot(gs)
    )
    if attribution in TAKEOVER_ATTRIBUTIONS:
        resolved_attribution = attribution
    else:
        resolved_attribution = classify_takeover_attribution(
            trigger_reason,
            planned_compact,
            observed_compact,
            automatic=automatic,
        )

    record: dict[str, Any] = {
        "timestamp": float(timestamp if timestamp is not None else time.time()),
        "match_id": resolved_match_id,
        "turn": resolved_turn,
        "phase": str(resolved_phase) if resolved_phase is not None else None,
        "decision_seq": decision_seq,
        "trigger_reason": str(trigger_reason or ""),
        "autopilot_planned_action": planned_compact,
        "human_observed_action": observed_compact,
        "state_snapshot_compact": snapshot,
        "attribution": resolved_attribution,
    }
    if capture_id:
        record["capture_id"] = str(capture_id)[:100]
    if recovery_action_diffs:
        record["recovery_action_diffs"] = [_strip_forbidden(d) for d in recovery_action_diffs[:20]]

    bucket_key = resolved_match_id or "__unknown__"
    with _TAKEOVER_LOCK:
        bucket = _TAKEOVER_EVENTS_BY_MATCH.get(bucket_key)
        if bucket is None:
            bucket = []
            _TAKEOVER_EVENTS_BY_MATCH[bucket_key] = bucket
        else:
            _TAKEOVER_EVENTS_BY_MATCH.move_to_end(bucket_key)

        replaced = False
        if capture_id:
            for idx, existing in enumerate(bucket):
                if existing.get("capture_id") == record["capture_id"]:
                    bucket[idx] = record
                    replaced = True
                    break
        if not replaced:
            bucket.append(record)
            if len(bucket) > MAX_TAKEOVER_EVENTS_PER_MATCH:
                del bucket[:-MAX_TAKEOVER_EVENTS_PER_MATCH]

        while len(_TAKEOVER_EVENTS_BY_MATCH) > MAX_TRACKED_MATCHES:
            _TAKEOVER_EVENTS_BY_MATCH.popitem(last=False)

    return record, _public_takeover_record(record)


def record_takeover_event(
    *,
    timestamp: float | None = None,
    match_id: str | None = None,
    turn: int | None = None,
    phase: str | None = None,
    decision_seq: int | None = None,
    trigger_reason: str = "",
    autopilot_planned_action: Any = None,
    human_observed_action: Any = None,
    state_snapshot_compact: dict[str, Any] | None = None,
    game_state: dict[str, Any] | None = None,
    attribution: str | None = None,
    automatic: bool | None = None,
    capture_id: str | None = None,
    recovery_action_diffs: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Record a structured, redacted-safe takeover event for *match_id*."""
    _, public = _record_takeover_event_internal(
        timestamp=timestamp,
        match_id=match_id,
        turn=turn,
        phase=phase,
        decision_seq=decision_seq,
        trigger_reason=trigger_reason,
        autopilot_planned_action=autopilot_planned_action,
        human_observed_action=human_observed_action,
        state_snapshot_compact=state_snapshot_compact,
        game_state=game_state,
        attribution=attribution,
        automatic=automatic,
        capture_id=capture_id,
        recovery_action_diffs=recovery_action_diffs,
    )
    return public


def _public_takeover_record(record: dict[str, Any]) -> dict[str, Any]:
    return copy.deepcopy({k: v for k, v in record.items() if not str(k).startswith("_")})


def get_takeover_events_for_match(
    match_id: str | None,
    *,
    arena_match_id: str | None = None,
    include_self_recovered: bool = False,
) -> list[dict[str, Any]]:
    """Return structured takeover events recorded for *match_id* (and optional *arena_match_id*)."""
    keys = []
    for candidate in (match_id, arena_match_id):
        key = str(candidate or "").strip()
        if key and key not in keys:
            keys.append(key)
    if not keys:
        return []

    seen_capture_ids: set[str] = set()
    seen_ids: set[int] = set()
    out: list[dict[str, Any]] = []
    with _TAKEOVER_LOCK:
        for key in keys:
            for rec in _TAKEOVER_EVENTS_BY_MATCH.get(key, ()):
                if not include_self_recovered and rec.get("_self_recovered"):
                    continue
                cid = rec.get("capture_id")
                if cid:
                    if cid in seen_capture_ids:
                        continue
                    seen_capture_ids.add(cid)
                elif id(rec) in seen_ids:
                    continue
                seen_ids.add(id(rec))
                out.append(_public_takeover_record(rec))
    out.sort(key=lambda item: float(item.get("timestamp") or 0.0))
    return out[-MAX_TAKEOVER_EVENTS_PER_MATCH:]


def clear_takeover_events(match_id: str | None = None) -> None:
    """Clear stored takeover events for one match or all matches."""
    with _TAKEOVER_LOCK:
        if match_id is None:
            _TAKEOVER_EVENTS_BY_MATCH.clear()
        else:
            _TAKEOVER_EVENTS_BY_MATCH.pop(str(match_id).strip(), None)


def _mark_takeover_self_recovered(record_ref: dict[str, Any] | None) -> None:
    if record_ref is None:
        return
    with _TAKEOVER_LOCK:
        record_ref["_self_recovered"] = True


def _infer_human_observed_action(
    game_state: dict[str, Any],
    last_exec_success_ts: float,
) -> dict[str, Any] | None:
    """Extract a concrete observed human action from *game_state* only when clearly fresh."""
    if not isinstance(game_state, dict) or not game_state:
        return None
    explicit = game_state.get("human_observed_action")
    if explicit is not None:
        return compact_action_summary(explicit)

    history = game_state.get("action_history")
    if not isinstance(history, list) or not history:
        return None
    local_seat = game_state.get("local_seat_id")
    cur_turn = (game_state.get("turn") or {}).get("turn_number")
    now = time.time()

    for entry in reversed(history[-5:]):
        if not isinstance(entry, dict):
            continue
        seat = entry.get("seat_id")
        if local_seat is not None and seat is not None and seat != local_seat:
            continue
        if entry.get("is_local") is False:
            continue
        entry_turn = entry.get("turn")
        if cur_turn is not None and entry_turn is not None and entry_turn != cur_turn:
            continue
        ts = entry.get("timestamp")
        if isinstance(ts, (int, float)) and not isinstance(ts, bool):
            if ts <= last_exec_success_ts or (now - float(ts)) > 15.0:
                continue
        elif not entry.get("manual") and entry.get("source") != "human":
            # Without a fresh timestamp or explicit human marker, do not guess.
            continue
        compact = compact_action_summary(entry)
        if compact:
            return compact
    return None


class _AutopilotTelemetryMixin:
    """Telemetry, debug info, bug report buffering, and statistics collection."""

    def stats(self) -> dict[str, int]:
        """Execution statistics."""
        return {
            "executed": self._actions_executed,
            "skipped": self._actions_skipped,
            "plans": self._plans_completed,
        }

    @property
    def path_stats(self) -> dict[str, int]:
        """Execution path usage statistics."""
        return dict(self._path_stats)

    def get_debug_info(self) -> dict[str, Any]:
        """Collect comprehensive autopilot state for bug reports."""
        info: dict[str, Any] = {
            "state": self._state.value,
            "config": {
                "dry_run": self._config.dry_run,
                "afk_mode": self._config.afk_mode,
                "land_drop_mode": self._config.land_drop_mode,
                "auto_pass_priority": self._config.auto_pass_priority,
                "auto_resolve": self._config.auto_resolve,
                "auto_execute_delay": self._config.auto_execute_delay,
                "planning_timeout": self._config.planning_timeout,
            },
            "stats": {
                "actions_executed": self._actions_executed,
                "actions_skipped": self._actions_skipped,
                "plans_completed": self._plans_completed,
                "consecutive_failed_verifications": self._consecutive_failed_verifications,
                "consecutive_plan_failures": self._consecutive_plan_failures,
                "effective_planning_timeout": self._effective_planning_timeout,
                "path_stats": dict(self._path_stats),
            },
            "current_action_idx": self._current_action_idx,
            "land_drop_last_turn": self._land_drop_last_turn,
            "gre_bridge_connected": self._gre_bridge.connected,
            "blocked_actions": [list(key) for key in self._blocked_action_keys],
        }

        guard = getattr(self, "_progress_guard", None)
        if guard is not None:
            info["semantic_progress"] = guard.snapshot()

        # Current plan details
        plan = self._current_plan
        if plan:
            info["current_plan"] = {
                "trigger": plan.trigger,
                "turn_number": plan.turn_number,
                "strategy": plan.overall_strategy,
                "num_actions": len(plan.actions),
                "actions": [
                    {
                        "type": a.action_type.value,
                        "card_name": a.card_name,
                        "target_names": a.target_names,
                        "reasoning": a.reasoning,
                        "confidence": a.confidence,
                        "has_gre_ref": a.gre_action_ref is not None,
                    }
                    for a in plan.actions
                ],
            }
        else:
            info["current_plan"] = None

        trace = getattr(self._planner, "get_last_decision_trace", None)
        if callable(trace):
            info["last_typed_decision"] = trace()

        # Planner backend info
        try:
            backend = self._planner._backend
            info["planner_backend"] = type(backend).__name__
            info["planner_model"] = getattr(backend, "model", "unknown")
        except Exception as e:
            logger.debug(f"Could not read planner state: {e}")
            info["planner_backend"] = "unavailable"

        return info

    def _record_autopilot_decision(
        self,
        game_state: dict[str, Any],
        trigger: str,
        action_type: str,
        summary: str,
    ) -> None:
        """Emit a synthetic advice-history entry for an autopilot decision."""
        fn = getattr(self, "_advice_recorder", None)
        if not callable(fn):
            return
        try:
            fn(
                advice=f"[autopilot] {action_type}: {summary}",
                trigger=trigger,
                game_state=game_state,
            )
        except Exception as e:
            logger.debug(f"_record_autopilot_decision failed: {e}")

    def _report_fallback_bug(
        self,
        action: GameAction,
        game_state: dict[str, Any],
        reason_tag: str,
    ) -> None:
        """Immediately dispatch a deduped bridge-miss bug report."""
        if self._bug_report_fn is None:
            return

        if reason_tag == "planner_action_stale":
            return

        req_type = game_state.get("_bridge_request_type") or ""
        req_class = game_state.get("_bridge_request_class") or ""
        if (
            game_state.get("_bridge_in_intermission")
            or game_state.get("match_ended")
            or req_type.startswith("Intermission")
            or req_class.startswith("Intermission")
        ):
            return

        dedupe_key = (reason_tag,) + self._action_block_key(action, game_state)
        if dedupe_key in self._reported_bridge_bug_keys:
            return
        self._reported_bridge_bug_keys.add(dedupe_key)

        gre_ref = getattr(action, "gre_action_ref", None)
        ref_info = None
        if gre_ref is not None:
            try:
                ref_info = (
                    gre_ref.to_dict()
                    if hasattr(gre_ref, "to_dict")
                    else {
                        "action_type": getattr(gre_ref, "action_type", ""),
                        "grp_id": getattr(gre_ref, "grp_id", 0),
                        "instance_id": getattr(gre_ref, "instance_id", 0),
                    }
                )
            except Exception:
                ref_info = None

        bridge_info = {
            "connected": getattr(self._gre_bridge, "connected", False),
            "failed_methods": sorted(self._gre_bridge_failed_methods),
        }

        extra = {
            "auto_fallback_bug": {
                "reason_tag": reason_tag,
                "action_type": action.action_type.value,
                "card_name": action.card_name or "",
                "target_names": list(action.target_names or []),
                "attacker_names": list(action.attacker_names or []),
                "blocker_assignments": dict(action.blocker_assignments or {}),
                "select_card_names": list(action.select_card_names or []),
                "modal_index": action.modal_index,
                "numeric_value": action.numeric_value,
                "gre_action_ref": ref_info,
                "bridge": bridge_info,
                "bridge_request_type": game_state.get("_bridge_request_type"),
                "bridge_request_class": game_state.get("_bridge_request_class"),
                "decision_context": game_state.get("decision_context"),
                "turn": (game_state.get("turn") or {}).get("turn_number"),
                "phase": (game_state.get("turn") or {}).get("phase"),
                "timestamp": time.time(),
            }
        }
        reason = (
            f"auto: bridge fallback ({reason_tag}) on "
            f"{action.action_type.value} {action.card_name or ''}".strip()
        )
        try:
            threading.Thread(
                target=self._bug_report_fn,
                args=(reason, extra),
                daemon=True,
            ).start()
        except Exception as e:
            logger.debug(f"fallback-bug dispatch failed: {e}")

    def record_takeover_event(
        self,
        *,
        game_state: dict[str, Any] | None = None,
        trigger_reason: str = "",
        autopilot_planned_action: Any = None,
        human_observed_action: Any = None,
        decision_seq: int | None = None,
        match_id: str | None = None,
        attribution: str | None = None,
        automatic: bool | None = None,
        capture_id: str | None = None,
        recovery_action_diffs: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Record a structured takeover event on the shared match telemetry store."""
        return record_takeover_event(
            match_id=match_id,
            decision_seq=decision_seq,
            trigger_reason=trigger_reason,
            autopilot_planned_action=autopilot_planned_action,
            human_observed_action=human_observed_action,
            game_state=game_state,
            attribution=attribution,
            automatic=automatic,
            capture_id=capture_id,
            recovery_action_diffs=recovery_action_diffs,
        )

    def get_takeover_events_for_match(
        self,
        match_id: str | None = None,
        *,
        arena_match_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Return structured takeover events for *match_id*."""
        resolved = match_id or _resolve_active_trace_field("match_id")
        return get_takeover_events_for_match(resolved, arena_match_id=arena_match_id)

    def _record_user_takeover(
        self,
        plan: Any,
        game_state: dict[str, Any],
        reason: str,
        *,
        human_observed_action: Any = None,
        decision_seq: int | None = None,
    ) -> None:
        """Record a plan expiration or observed human takeover/recovery event.

        Expiration alone without an observed human action keeps attribution as
        ``"unknown"``. Keeps the legacy telemetry key for existing report readers.
        """
        actions = getattr(plan, "actions", None) or []
        first = actions[0] if actions else None
        action_type = getattr(first, "action_type", None)
        action_type_str = action_type.value if action_type else "?"
        card_name = getattr(first, "card_name", "") or ""

        if action_type in (ActionType.PASS_PRIORITY, ActionType.RESOLVE, None):
            logger.debug(
                f"user takeover ({reason}) on planned {action_type_str} — benign, not buffering a bug report"
            )
            return

        if time.time() - self._last_exec_success_ts < 10.0:
            logger.debug(
                f"plan stale ({reason}) but autopilot executed "
                f"{time.time() - self._last_exec_success_ts:.1f}s ago — own "
                "action advanced the state, not a user takeover"
            )
            return

        gs = game_state if isinstance(game_state, dict) else {}
        planned_compact = compact_action_summary(first)
        observed_compact = (
            compact_action_summary(human_observed_action)
            if human_observed_action is not None
            else _infer_human_observed_action(gs, self._last_exec_success_ts)
        )
        attribution = classify_takeover_attribution(reason, planned_compact, observed_compact)
        now = time.time()

        # Store structured takeover event for match-bundle telemetry (regardless of bug_report_fn).
        stored_ref, _ = _record_takeover_event_internal(
            timestamp=now,
            decision_seq=decision_seq,
            trigger_reason=reason,
            autopilot_planned_action=planned_compact,
            human_observed_action=observed_compact,
            game_state=gs,
            attribution=attribution,
        )

        if self._bug_report_fn is None:
            self._recent_takeovers.append(
                {
                    "ts": now,
                    "action_type": action_type_str,
                    "card_name": card_name.strip().lower(),
                    "extra": {},
                    "takeover_ref": stored_ref,
                }
            )
            del self._recent_takeovers[:-10]
            return

        extra = {
            "auto_user_takeover": {
                "reason_tag": reason,
                "attribution": attribution,
                "planned_action": action_type_str,
                "planned_card": card_name,
                "human_observed_action": observed_compact,
                "planned_strategy": getattr(plan, "overall_strategy", ""),
                "planned_voice_advice": getattr(plan, "voice_advice", ""),
                "num_planned_actions": len(actions),
                "bridge_connected": getattr(self._gre_bridge, "connected", False),
                "bridge_request_type": gs.get("_bridge_request_type"),
                "bridge_request_class": gs.get("_bridge_request_class"),
                "decision_context": gs.get("decision_context"),
                "turn": (gs.get("turn") or {}).get("turn_number"),
                "phase": (gs.get("turn") or {}).get("phase"),
                "timestamp": now,
            }
        }
        reason_str = f"auto: plan expired ({reason}) — planned {action_type_str} {card_name}".strip()
        self._pending_fallback_bugs.append((reason_str, extra))
        self._recent_takeovers.append(
            {
                "ts": now,
                "action_type": action_type_str,
                "card_name": card_name.strip().lower(),
                "extra": extra,
                "takeover_ref": stored_ref,
            }
        )
        del self._recent_takeovers[:-10]

    def _reclassify_matching_takeovers(self, action: GameAction) -> None:
        """Relabel provisional takeovers this verified execution disproves."""
        action_type = getattr(action, "action_type", None)
        name = (getattr(action, "card_name", "") or "").strip().lower()
        atype_str = action_type.value if action_type else ""
        now = time.time()
        for rec in self._recent_takeovers:
            if now - rec["ts"] > 30.0:
                continue
            if rec["action_type"] != atype_str:
                continue
            if rec["card_name"] and name and rec["card_name"] != name:
                continue
            _mark_takeover_self_recovered(rec.get("takeover_ref"))
            tk = rec["extra"].get("auto_user_takeover")
            if isinstance(tk, dict) and tk.get("reason_tag") != "self_recovered_replan":
                tk["original_reason_tag"] = tk.get("reason_tag")
                tk["reason_tag"] = "self_recovered_replan"
                logger.info(
                    f"Reclassified takeover record ({atype_str} {name!r}) — "
                    "autopilot executed it moments later"
                )

    def flush_fallback_bugs_for_match(self) -> int:
        """Dispatch up to N sampled fallback bugs from the current match."""
        buf = self._pending_fallback_bugs
        self._pending_fallback_bugs = []
        buf = [
            (reason, extra)
            for reason, extra in buf
            if (extra.get("auto_user_takeover") or {}).get("reason_tag") != "self_recovered_replan"
        ]
        if not buf or self._bug_report_fn is None:
            return 0

        import random

        cap = max(1, int(self._max_fallback_bugs_per_match))
        if len(buf) <= cap:
            picked = list(buf)
        else:
            picked = random.sample(buf, cap)

        logger.info(f"Flushing {len(picked)}/{len(buf)} fallback bug(s) from this match (max {cap})")
        for reason, extra in picked:
            try:
                threading.Thread(
                    target=self._bug_report_fn,
                    args=(reason, extra),
                    daemon=True,
                ).start()
            except Exception as e:
                logger.debug(f"flush-bug dispatch failed: {e}")
        return len(picked)
