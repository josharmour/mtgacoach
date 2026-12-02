"""Loop 2: Streaming Trigger Harvester (Tesla "Shadow Mode Triggers").

Incrementally scans MTGA Coach ``match_bundles`` behind a stateful SQLite or
JSON watermark cursor, extracts six high-signal failure/learning triggers,
attaches privacy-scrubbed next-turn hindsight context, deduplicates by
``case_id``, and writes JSONL records compatible with ``tools/decision_benchmark.py``
and ``tools/flywheel/hindsight_labeler.py``.
"""

from __future__ import annotations

import argparse
import collections
import hashlib
import json
import re
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from tools.flywheel._common import (
    DEFAULT_BUNDLES_DIR,
    anonymous_match_group,
    archetype_label,
    assert_no_pii,
    bundle_day,
    bundle_format,
    bundle_match_id,
    bundle_result,
    card_is_creature,
    discover_pii_identities,
    extract_life_totals,
    extract_seats,
    extract_turn_number,
    infer_play_or_draw,
    is_mulligan_away,
    iter_bundle_paths,
    load_bundle,
    scrub_pii,
    scrub_text,
)
from tools.flywheel.value_model import ValueModel, compute_match_delta_v

TRIGGER_TYPES = (
    "outcome_cliff",
    "human_takeover",
    "board_contradiction",
    "infra_fallback",
    "close_combat_loss",
    "mulligan_disagreement",
)

# Log / trace pattern matchers for trigger classification.
_BOARD_CONTRADICTION_RE = re.compile(
    r"contradicts_board"
    r"|typed-decision fallback \(the model's pick was set aside\)"
    r"|\bset[_\s]aside\b"
    r"|GamePlan validation \([^)]*\): .*rejected",
    re.I,
)
_INFRA_FALLBACK_RE = re.compile(
    r"\bbusy[_\s]block\b"
    r"|\bmodel[_\s]unavailable\b"
    r"|FirstTokenTimeout"
    r"|no first token within"
    r"|hop[_\s]limit"
    r"|Backend returned error sentinel",
    re.I,
)
_MULLIGAN_KEEP_RE = re.compile(r"Mulligan guard:\s*KEEP", re.I)
_TAKEOVER_LOG_RE = re.compile(r"\b(?:user[_\s]?takeover|human[_\s]?takeover|takeover_event)\b", re.I)
_COMBAT_REQUEST_TYPES = frozenset({"DeclareAttackers", "DeclareBlockers", "AssignDamage"})
_COMBAT_STEPS = frozenset(
    {
        "begincombat",
        "declareattack",
        "declareattackers",
        "declareblock",
        "declareblockers",
        "combatdamage",
        "firststrikedamage",
        "endcombat",
    }
)


# ---------------------------------------------------------------------------
# Stateful Watermark Store (SQLite or JSON)
# ---------------------------------------------------------------------------


class WatermarkStore:
    """Persistent incremental cursor tracking processed bundles and emitted ``case_id``s.

    Automatically uses SQLite when *path* ends with ``.db`` / ``.sqlite`` /
    ``.sqlite3``, and JSON otherwise.
    """

    def __init__(self, path: str | Path | None = None):
        self.path = Path(path) if path is not None else None
        self._is_sqlite = bool(
            self.path is not None and self.path.suffix.lower() in {".db", ".sqlite", ".sqlite3"}
        )
        self._bundles: dict[str, dict[str, Any]] = {}
        self._seen_cases: set[str] = set()
        self._conn: sqlite3.Connection | None = None
        if self.path is not None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            if self._is_sqlite:
                self._init_sqlite()
            else:
                self._load_json()

    def _init_sqlite(self) -> None:
        assert self.path is not None
        self._conn = sqlite3.connect(str(self.path))
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS harvester_watermark (
                bundle_key TEXT PRIMARY KEY,
                mtime REAL NOT NULL,
                size INTEGER NOT NULL,
                sha256 TEXT NOT NULL,
                emitted INTEGER NOT NULL DEFAULT 0,
                processed_at REAL NOT NULL
            )
            """
        )
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS harvester_cases (
                case_id TEXT PRIMARY KEY,
                first_seen_at REAL NOT NULL
            )
            """
        )
        self._conn.commit()
        for row in self._conn.execute(
            "SELECT bundle_key, mtime, size, sha256, emitted FROM harvester_watermark"
        ):
            self._bundles[str(row[0])] = {
                "mtime": float(row[1]),
                "size": int(row[2]),
                "sha256": str(row[3]),
                "emitted": int(row[4]),
            }
        for row in self._conn.execute("SELECT case_id FROM harvester_cases"):
            self._seen_cases.add(str(row[0]))

    def _load_json(self) -> None:
        assert self.path is not None
        if not self.path.exists():
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if isinstance(data, dict):
            self._bundles = dict(data.get("bundles") or {})
            self._seen_cases = set(data.get("seen_cases") or [])

    def is_processed(self, bundle_key: str, *, mtime: float, size: int) -> bool:
        rec = self._bundles.get(bundle_key)
        if not rec:
            return False
        return abs(float(rec.get("mtime", -1.0)) - float(mtime)) < 1e-3 and int(rec.get("size", -1)) == int(
            size
        )

    def has_case(self, case_id: str) -> bool:
        return case_id in self._seen_cases

    def mark_case(self, case_id: str) -> None:
        if case_id in self._seen_cases:
            return
        self._seen_cases.add(case_id)
        if self._conn is not None:
            self._conn.execute(
                "INSERT OR IGNORE INTO harvester_cases (case_id, first_seen_at) VALUES (?, ?)",
                (case_id, time.time()),
            )

    def mark_bundle(self, bundle_key: str, *, mtime: float, size: int, sha256: str, emitted: int) -> None:
        now = time.time()
        self._bundles[bundle_key] = {
            "mtime": float(mtime),
            "size": int(size),
            "sha256": sha256,
            "emitted": int(emitted),
            "processed_at": now,
        }
        if self._conn is not None:
            self._conn.execute(
                """
                INSERT INTO harvester_watermark (bundle_key, mtime, size, sha256, emitted, processed_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(bundle_key) DO UPDATE SET
                    mtime = excluded.mtime,
                    size = excluded.size,
                    sha256 = excluded.sha256,
                    emitted = excluded.emitted,
                    processed_at = excluded.processed_at
                """,
                (bundle_key, float(mtime), int(size), sha256, int(emitted), now),
            )

    def flush(self) -> None:
        if self.path is None:
            return
        if self._conn is not None:
            self._conn.commit()
            return
        payload = {
            "schema_version": 1,
            "updated_at": time.time(),
            "bundles": self._bundles,
            "seen_cases": sorted(self._seen_cases),
        }
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
        tmp.replace(self.path)

    def close(self) -> None:
        self.flush()
        if self._conn is not None:
            self._conn.close()
            self._conn = None


# ---------------------------------------------------------------------------
# Hindsight Next-Turns Context Builder
# ---------------------------------------------------------------------------


def _opp_public_cards(state: dict[str, Any]) -> dict[tuple[str, int], dict[str, Any]]:
    """Map ``(zone, instance_id) -> card`` for public opponent objects in *state*."""
    local, opp = extract_seats(state)
    out: dict[tuple[str, int], dict[str, Any]] = {}
    for zone in ("battlefield", "stack", "graveyard", "exile", "command"):
        for card in state.get(zone) or ():
            if not isinstance(card, dict):
                continue
            owner = card.get("owner_seat_id")
            ctrl = card.get("controller_seat_id")
            is_opp = (opp is not None and (owner == opp or ctrl == opp)) or (
                local is not None and (owner not in (None, local) or ctrl not in (None, local))
            )
            if not is_opp:
                continue
            iid = card.get("instance_id")
            if isinstance(iid, int) and card.get("name"):
                out[(zone, iid)] = card
    return out


def _board_power_totals(state: dict[str, Any]) -> tuple[int, int]:
    local, opp = extract_seats(state)
    hero_pow = 0
    opp_pow = 0
    for c in state.get("battlefield") or ():
        if not isinstance(c, dict) or not card_is_creature(c):
            continue
        p = int(c.get("power") or 0)
        ctrl = c.get("controller_seat_id")
        if local is not None and ctrl == local:
            hero_pow += p
        elif (opp is not None and ctrl == opp) or (local is not None and ctrl not in (None, local)):
            opp_pow += p
    return hero_pow, opp_pow


def build_hindsight_next_turns(
    decisions: list[dict[str, Any]],
    decision_index: int,
    *,
    final_turn: int | None,
    match_result: str,
    delta_v_by_index: dict[int, dict[str, Any]] | None = None,
    horizon_turns: int = 2,
) -> dict[str, Any]:
    """Summarize what actually happened over the next 1-2 turns after *decision_index*."""
    cur_dec = decisions[decision_index]
    cur_state = ((cur_dec.get("state_snapshot") or {}).get("state")) or {}
    cur_turn = extract_turn_number(cur_state)
    cur_hero_life, cur_opp_life = extract_life_totals(cur_state)
    cur_opp_cards = _opp_public_cards(cur_state)
    seen_opp_ids = {iid for _, iid in cur_opp_cards}

    opp_revealed_next: list[dict[str, Any]] = []
    seen_revealed_names_by_turn: set[tuple[int, str, str]] = set()
    latest_turn = cur_turn
    latest_hero_life = cur_hero_life
    latest_opp_life = cur_opp_life
    latest_hero_pow, latest_opp_pow = _board_power_totals(cur_state)

    for nxt_idx in range(decision_index + 1, len(decisions)):
        nxt = decisions[nxt_idx]
        if not isinstance(nxt, dict):
            continue
        nst = (nxt.get("state_snapshot") or {}).get("state")
        if not isinstance(nst, dict):
            continue
        nturn = extract_turn_number(nst)
        if nturn > cur_turn + horizon_turns:
            break
        latest_turn = max(latest_turn, nturn)
        latest_hero_life, latest_opp_life = extract_life_totals(nst)
        latest_hero_pow, latest_opp_pow = _board_power_totals(nst)

        nxt_opp = _opp_public_cards(nst)
        for (zone, iid), card in nxt_opp.items():
            if iid in seen_opp_ids:
                continue
            seen_opp_ids.add(iid)
            name = str(card.get("name") or "")
            if not name:
                continue
            dedup_key = (nturn, zone, name)
            if dedup_key in seen_revealed_names_by_turn:
                continue
            seen_revealed_names_by_turn.add(dedup_key)
            opp_revealed_next.append(
                {
                    "turn": nturn,
                    "zone": zone,
                    "name": name,
                    "type_line": str(card.get("type_line") or ""),
                    "mana_cost": str(card.get("mana_cost") or ""),
                }
            )

    dv_info = (delta_v_by_index or {}).get(decision_index) or {}
    turns_remaining = max(0, int(final_turn) - cur_turn) if isinstance(final_turn, int) else None

    return {
        "from_turn": cur_turn,
        "to_turn": latest_turn,
        "horizon_turns": horizon_turns,
        "final_match_result": match_result,
        "turns_remaining": turns_remaining,
        "opponent_cards_revealed": opp_revealed_next[:16],
        "hero_life_before": int(cur_hero_life),
        "hero_life_after": int(latest_hero_life),
        "hero_life_delta": int(latest_hero_life - cur_hero_life),
        "opp_life_before": int(cur_opp_life),
        "opp_life_after": int(latest_opp_life),
        "opp_life_delta": int(latest_opp_life - cur_opp_life),
        "hero_power_after": latest_hero_pow,
        "opp_power_after": latest_opp_pow,
        "v_before": dv_info.get("v_before"),
        "v_after": dv_info.get("v_after"),
        "delta_v": dv_info.get("delta_v"),
    }


# ---------------------------------------------------------------------------
# Trigger Extraction Per Bundle
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class HarvestConfig:
    """Tunables for Shadow Mode trigger extraction."""

    outcome_cliff_opp_life_max: int = 5
    delta_v_drop_threshold: float = 0.25
    early_mulligan_loss_turn_max: int = 7
    low_mulligan_ev_threshold: float = 0.42
    close_combat_life_gap_max: int = 8
    close_combat_low_life_max: int = 10
    hindsight_horizon_turns: int = 2
    max_candidates_per_bundle: int = 12


def _extract_takeover_events(bundle: dict[str, Any]) -> list[dict[str, Any]]:
    """Collect takeover event dicts from packet, top-level bundle, or bug_reports."""
    events: list[dict[str, Any]] = []
    for source in (
        bundle.get("takeover_events"),
        (bundle.get("packet") or {}).get("takeover_events"),
    ):
        if isinstance(source, list):
            for ev in source:
                if isinstance(ev, dict):
                    events.append(ev)
    for report in bundle.get("bug_reports") or []:
        if not isinstance(report, dict):
            continue
        inner = report.get("report") if isinstance(report.get("report"), dict) else report
        takeover = inner.get("auto_user_takeover")
        if isinstance(takeover, dict) and takeover:
            events.append(takeover)
    return events


def _nearest_decision_index(
    decisions: list[dict[str, Any]],
    *,
    decision_index: int | None = None,
    turn: int | None = None,
    timestamp: float | None = None,
) -> int | None:
    valid_indices = [
        i
        for i, d in enumerate(decisions)
        if isinstance(d, dict)
        and isinstance(d.get("state_snapshot"), dict)
        and isinstance((d.get("state_snapshot") or {}).get("state"), dict)
        and isinstance(d.get("pending_decision"), dict)
    ]
    if not valid_indices:
        return None
    if isinstance(decision_index, int) and decision_index in valid_indices:
        return decision_index
    if isinstance(timestamp, (int, float)):
        best = None
        best_dist = float("inf")
        for i in valid_indices:
            ts = decisions[i].get("timestamp")
            if isinstance(ts, (int, float)):
                dist = abs(float(ts) - float(timestamp))
                if dist < best_dist:
                    best_dist = dist
                    best = i
        if best is not None and best_dist <= 90.0:
            return best
    if isinstance(turn, int):
        same_turn = [
            i for i in valid_indices if extract_turn_number(decisions[i]["state_snapshot"]["state"]) == turn
        ]
        if same_turn:
            return same_turn[-1]
    return valid_indices[-1]


def _is_close_combat_decision(dec: dict[str, Any], cfg: HarvestConfig) -> bool:
    pending = dec.get("pending_decision") or {}
    req_type = str(pending.get("request_type") or "")
    options = pending.get("options") or []
    if len(options) < 2:
        return False
    st = (dec.get("state_snapshot") or {}).get("state") or {}
    turn_obj = st.get("turn") if isinstance(st.get("turn"), dict) else {}
    phase = str(turn_obj.get("phase") or "").lower().removeprefix("phase_")
    step = str(turn_obj.get("step") or "").lower().removeprefix("step_")
    in_combat = (req_type in _COMBAT_REQUEST_TYPES) or ("combat" in phase) or (step in _COMBAT_STEPS)
    if not in_combat:
        return False
    hero_life, opp_life = extract_life_totals(st)
    hero_pow, opp_pow = _board_power_totals(st)
    close_life = (
        abs(hero_life - opp_life) <= cfg.close_combat_life_gap_max
        or min(hero_life, opp_life) <= cfg.close_combat_low_life_max
    )
    contested_board = (hero_pow > 0 and opp_pow > 0) or (
        hero_pow + opp_pow >= 4 and abs(hero_pow - opp_pow) <= 6
    )
    return close_life or contested_board


def harvest_bundle(
    bundle: dict[str, Any],
    *,
    bundle_path: str | Path | None = None,
    value_model: ValueModel | None = None,
    config: HarvestConfig | None = None,
) -> list[dict[str, Any]]:
    """Extract strictly privacy-scrubbed, trigger-tagged candidate records from one *bundle*."""
    cfg = config or HarvestConfig()
    packet = bundle.get("packet") or {}
    decisions = packet.get("decisions") or []
    if not isinstance(decisions, list) or not decisions:
        return []

    raw_match_id = bundle_match_id(bundle, bundle_path)
    match_group = anonymous_match_group(raw_match_id)
    result = bundle_result(bundle)
    fmt = bundle_format(bundle)
    arch = archetype_label(bundle)
    day = bundle_day(bundle)
    play_draw = infer_play_or_draw(decisions)
    identities = discover_pii_identities(bundle)

    final_state = bundle.get("final_state") or {}
    final_turn = extract_turn_number(final_state) if isinstance(final_state, dict) else None
    if not final_turn:
        turns_seen = [
            extract_turn_number((d.get("state_snapshot") or {}).get("state") or {})
            for d in decisions
            if isinstance(d, dict) and isinstance((d.get("state_snapshot") or {}).get("state"), dict)
        ]
        final_turn = max(turns_seen) if turns_seen else 0
    _, final_opp_life = extract_life_totals(final_state) if isinstance(final_state, dict) else (20.0, 20.0)

    coach_lines = [
        str(line) for line in ((bundle.get("coach_log") or {}).get("lines") or []) if isinstance(line, str)
    ]

    # Optional ValueModel Delta-V trajectory
    delta_v_by_index: dict[int, dict[str, Any]] = {}
    if value_model is not None:
        dv_summary = compute_match_delta_v(packet, value_model, archetype=arch)
        for row in dv_summary.get("trajectory") or []:
            delta_v_by_index[int(row["decision_index"])] = row

    # Map decision_index -> (set of trigger tags, list of redacted evidence strings)
    triggers_by_idx: dict[int, set[str]] = collections.defaultdict(set)
    evidence_by_idx: dict[int, list[str]] = collections.defaultdict(list)

    def _tag(idx: int, trigger: str, note: str) -> None:
        triggers_by_idx[idx].add(trigger)
        if note and len(evidence_by_idx[idx]) < 6:
            evidence_by_idx[idx].append(scrub_text(note, identities)[:200])

    # Pre-scan coach_log for bundle-wide signals that correlate with decisions.
    log_mulligan_keep = any(_MULLIGAN_KEEP_RE.search(line) for line in coach_lines)
    log_board_contradictions = [line for line in coach_lines if _BOARD_CONTRADICTION_RE.search(line)]
    log_infra_fallbacks = [line for line in coach_lines if _INFRA_FALLBACK_RE.search(line)]
    log_takeover_lines = [line for line in coach_lines if _TAKEOVER_LOG_RE.search(line)]

    # 1-6: Per-decision trigger scan
    valid_decision_indices: list[int] = []
    mulligan_indices: list[int] = []
    min_opp_life_in_game = float(final_opp_life)

    for idx, dec in enumerate(decisions):
        if not isinstance(dec, dict):
            continue
        snap = dec.get("state_snapshot")
        pending = dec.get("pending_decision")
        if (
            not isinstance(snap, dict)
            or not isinstance(snap.get("state"), dict)
            or not isinstance(pending, dict)
        ):
            continue
        valid_decision_indices.append(idx)
        st = snap["state"]
        req_type = str(pending.get("request_type") or "")
        trace = dec.get("trace") if isinstance(dec.get("trace"), dict) else {}
        outcome_str = str(dec.get("outcome") or "")
        explanation_str = str(dec.get("explanation") or "")
        chosen = list(dec.get("chosen_options") or [])
        _, opp_life = extract_life_totals(st)
        min_opp_life_in_game = min(min_opp_life_in_game, opp_life)

        if req_type == "Mulligan":
            mulligan_indices.append(idx)

        # Trigger 1b: ValueModel Delta-V drop >= threshold
        dv_row = delta_v_by_index.get(idx)
        if dv_row is not None and isinstance(dv_row.get("delta_v"), (int, float)):
            if float(dv_row["delta_v"]) <= -cfg.delta_v_drop_threshold:
                _tag(
                    idx,
                    "outcome_cliff",
                    f"delta_v={dv_row['delta_v']:+.3f} (v_before={dv_row['v_before']:.3f})",
                )

        # Trigger 3: Board contradiction / set_aside / GamePlan rejection on decision
        trace_blob = " ".join(
            str(x)
            for x in (
                trace.get("fallback") or "",
                trace.get("reasoning") or "",
                trace.get("validation_error") or "",
                trace.get("contradicts_board") or "",
                trace.get("set_aside") or "",
                outcome_str,
                explanation_str,
            )
        )
        if (
            trace.get("contradicts_board")
            or trace.get("set_aside")
            or _BOARD_CONTRADICTION_RE.search(trace_blob)
        ):
            _tag(idx, "board_contradiction", f"decision trace/log board contradiction ({req_type})")

        # Trigger 4: Infra fallback (busy_block, model_unavailable, FirstTokenTimeout, hop_limit)
        if (
            trace.get("model_unavailable")
            or trace.get("busy_block")
            or trace.get("hop_limit")
            or _INFRA_FALLBACK_RE.search(trace_blob)
        ):
            _tag(idx, "infra_fallback", f"decision infra fallback ({req_type})")

        # Trigger 5: Close combat loss
        if result == "loss" and _is_close_combat_decision(dec, cfg):
            _tag(
                idx,
                "close_combat_loss",
                f"loss combat decision ({req_type}) at turn {extract_turn_number(st)}",
            )

        # Trigger 6: Mulligan disagreement (auto-kept & early loss, or low predicted Mulligan EV in loss)
        if req_type == "Mulligan" and result == "loss":
            kept = not is_mulligan_away(chosen)
            if kept:
                early_loss = isinstance(final_turn, int) and final_turn <= cfg.early_mulligan_loss_turn_max
                mull_ev = (
                    value_model.predict_mulligan_ev(snap, play_or_draw=play_draw, archetype=arch)
                    if value_model is not None
                    else None
                )
                if log_mulligan_keep and early_loss:
                    _tag(
                        idx,
                        "mulligan_disagreement",
                        f"mulligan_guard auto-kept hand lost early on turn {final_turn}",
                    )
                elif mull_ev is not None and mull_ev < cfg.low_mulligan_ev_threshold:
                    _tag(
                        idx,
                        "mulligan_disagreement",
                        f"kept hand with low V_mull={mull_ev:.3f} in loss (turn {final_turn})",
                    )

    # Trigger 1a: Outcome cliff — lost with opponent <= 5 life (tag pivotal late non-trivial decisions)
    if result == "loss" and min_opp_life_in_game <= cfg.outcome_cliff_opp_life_max and valid_decision_indices:
        # Prefer the last 2 multi-option decisions near the end of the game.
        multi_opt = [
            i
            for i in valid_decision_indices
            if len((decisions[i].get("pending_decision") or {}).get("options") or []) >= 2
        ]
        pivot_pool = multi_opt[-2:] if multi_opt else valid_decision_indices[-1:]
        for idx in pivot_pool:
            _tag(
                idx,
                "outcome_cliff",
                f"lost with opponent at {int(min_opp_life_in_game)} life (<= {cfg.outcome_cliff_opp_life_max})",
            )

    # Trigger 2: Human takeover events
    for ev in _extract_takeover_events(bundle):
        attribution = str(ev.get("attribution") or "").strip().lower()
        # Skip benign "unknown" plan expirations that recorded no observed human action.
        if attribution == "unknown" and not ev.get("human_observed_action"):
            continue
        dec_idx = ev.get("decision_index")
        if dec_idx is None:
            dec_idx = ev.get("decision_seq")
        idx = _nearest_decision_index(
            decisions,
            decision_index=dec_idx,
            turn=ev.get("turn") or ev.get("turn_number"),
            timestamp=ev.get("timestamp"),
        )
        if idx is not None:
            reason = str(
                ev.get("trigger_reason") or ev.get("reason_tag") or ev.get("reason") or "human override"
            )
            prefix = "human recovery" if attribution == "human_recovery" else "human takeover"
            _tag(idx, "human_takeover", f"{prefix}: {reason}")
    if (
        log_takeover_lines
        and valid_decision_indices
        and not any("human_takeover" in t for t in triggers_by_idx.values())
    ):
        _tag(valid_decision_indices[-1], "human_takeover", log_takeover_lines[0])

    # Correlate coach_log board contradictions / infra fallbacks if none were already stamped per decision
    if log_board_contradictions and valid_decision_indices:
        if not any("board_contradiction" in t for t in triggers_by_idx.values()):
            # Anchor on the highest-option non-mulligan decision or last decision
            anchor = next(
                (
                    i
                    for i in reversed(valid_decision_indices)
                    if (decisions[i].get("pending_decision") or {}).get("request_type") != "Mulligan"
                ),
                valid_decision_indices[-1],
            )
            _tag(anchor, "board_contradiction", log_board_contradictions[0])

    if log_infra_fallbacks and valid_decision_indices:
        if not any("infra_fallback" in t for t in triggers_by_idx.values()):
            anchor = next(
                (
                    i
                    for i in reversed(valid_decision_indices)
                    if (decisions[i].get("pending_decision") or {}).get("request_type") != "Mulligan"
                ),
                valid_decision_indices[-1],
            )
            _tag(anchor, "infra_fallback", log_infra_fallbacks[0])

    # Build strictly scrubbed candidate records ordered by priority (most triggers & worst Delta-V first).
    ranked_indices = sorted(
        triggers_by_idx.keys(),
        key=lambda i: (
            -len(triggers_by_idx[i]),
            float((delta_v_by_index.get(i) or {}).get("delta_v") or 0.0),
            i,
        ),
    )[: cfg.max_candidates_per_bundle]

    candidates: list[dict[str, Any]] = []
    for idx in sorted(ranked_indices):
        dec = decisions[idx]
        snap_clean = scrub_pii(dec["state_snapshot"], identities)
        pending_clean = scrub_pii(dec["pending_decision"], identities)
        chosen_clean = scrub_pii(list(dec.get("chosen_options") or []), identities)
        hindsight = build_hindsight_next_turns(
            decisions,
            idx,
            final_turn=final_turn,
            match_result=result,
            delta_v_by_index=delta_v_by_index,
            horizon_turns=cfg.hindsight_horizon_turns,
        )
        hindsight_clean = scrub_pii(hindsight, identities)
        turn = extract_turn_number((snap_clean or {}).get("state") or {})

        core_payload = {
            "snapshot": snap_clean,
            "decision": pending_clean,
            "chosen": chosen_clean,
            "result": result,
        }
        payload_digest = hashlib.sha256(
            json.dumps(core_payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        case_id = hashlib.sha256((match_group + payload_digest).encode("utf-8")).hexdigest()
        split = "test" if int(match_group[:8], 16) % 5 == 0 else "train"

        dv_row = delta_v_by_index.get(idx) or {}
        record = {
            "schema_version": 1,
            "case_id": case_id,
            "match_group": match_group,
            "split": split,
            "day": day,
            "format_name": fmt,
            "archetype": scrub_text(arch, identities),
            "play_or_draw": play_draw,
            "decision_index": idx,
            "turn": turn,
            "match_result": result,
            "trigger_tags": sorted(triggers_by_idx[idx]),
            "trigger_evidence": evidence_by_idx[idx],
            "v_before": dv_row.get("v_before"),
            "delta_v": dv_row.get("delta_v"),
            "state_snapshot": snap_clean,
            "pending_decision": pending_clean,
            "chosen_options": chosen_clean,
            "hindsight_next_turns": hindsight_clean,
        }
        # Fail-closed PII gate before emitting!
        assert_no_pii(record)
        candidates.append(record)

    return candidates


def to_decision_benchmark_case(record: dict[str, Any]) -> dict[str, Any]:
    """Convert a harvested JSONL record into the exact dict shape expected by ``decision_benchmark.py``."""
    return {
        "case_id": record["case_id"],
        "match_group": record["match_group"],
        "split": record.get("split", "train"),
        "snapshot": record["state_snapshot"],
        "pending_decision": record["pending_decision"],
        "decision": record["pending_decision"],
        "chosen": list(record.get("chosen_options") or []),
        "result": record.get("match_result"),
        "strata": list(record.get("trigger_tags") or []),
        "primary_stratum": (record.get("trigger_tags") or ["unclassified"])[0],
    }


def export_benchmark_cases_json(jsonl_path: str | Path, out_json_path: str | Path) -> int:
    """Convert a harvested JSONL file into a ``decision_benchmark.py --cases-file`` JSON list."""
    cases: list[dict[str, Any]] = []
    with Path(jsonl_path).open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            cases.append(to_decision_benchmark_case(json.loads(line)))
    out = Path(out_json_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(cases, indent=2), encoding="utf-8")
    return len(cases)


def harvest_directory(
    bundles_dir: str | Path,
    *,
    output_jsonl: str | Path,
    watermark_path: str | Path | None = None,
    value_model: ValueModel | str | Path | None = None,
    config: HarvestConfig | None = None,
    append: bool = True,
    max_bundles: int | None = None,
) -> dict[str, Any]:
    """Incrementally harvest all new bundles in *bundles_dir* into *output_jsonl*."""
    started = time.perf_counter()
    vm = (
        value_model
        if isinstance(value_model, ValueModel) or value_model is None
        else ValueModel.load(value_model)
    )
    out_path = Path(output_jsonl)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    wm = WatermarkStore(watermark_path)
    paths = iter_bundle_paths(bundles_dir)
    if max_bundles is not None and max_bundles > 0:
        paths = paths[:max_bundles]

    trigger_counts: collections.Counter[str] = collections.Counter()
    bundles_scanned = 0
    bundles_skipped_watermark = 0
    bundles_skipped_invalid = 0
    candidates_emitted = 0
    duplicates_skipped = 0

    mode = "a" if (append and out_path.exists()) else "w"
    try:
        with out_path.open(mode, encoding="utf-8") as out_fh:
            for path in paths:
                stat = path.stat()
                key = str(path.resolve())
                if wm.is_processed(key, mtime=stat.st_mtime, size=stat.st_size):
                    bundles_skipped_watermark += 1
                    continue

                raw_bytes = path.read_bytes()
                file_sha = hashlib.sha256(raw_bytes).hexdigest()
                bundle = load_bundle(path, expand_snapshots=True)
                if bundle is None:
                    bundles_skipped_invalid += 1
                    continue

                bundles_scanned += 1
                candidates = harvest_bundle(
                    bundle,
                    bundle_path=path,
                    value_model=vm,
                    config=config,
                )
                emitted_here = 0
                for rec in candidates:
                    cid = rec["case_id"]
                    if wm.has_case(cid):
                        duplicates_skipped += 1
                        continue
                    wm.mark_case(cid)
                    out_fh.write(json.dumps(rec, separators=(",", ":"), ensure_ascii=False) + "\n")
                    emitted_here += 1
                    candidates_emitted += 1
                    for tag in rec["trigger_tags"]:
                        trigger_counts[tag] += 1

                wm.mark_bundle(
                    key,
                    mtime=stat.st_mtime,
                    size=stat.st_size,
                    sha256=file_sha,
                    emitted=emitted_here,
                )
    finally:
        wm.close()

    return {
        "bundles_total_found": len(paths),
        "bundles_scanned": bundles_scanned,
        "bundles_skipped_watermark": bundles_skipped_watermark,
        "bundles_skipped_invalid": bundles_skipped_invalid,
        "candidates_emitted": candidates_emitted,
        "duplicates_skipped": duplicates_skipped,
        "trigger_counts": dict(trigger_counts),
        "output_jsonl": str(out_path),
        "watermark_path": str(watermark_path) if watermark_path else None,
        "seconds": round(time.perf_counter() - started, 3),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Harvest Shadow Mode trigger candidates from match bundles.")
    parser.add_argument("--bundles", type=Path, default=DEFAULT_BUNDLES_DIR, help="Match bundles directory")
    parser.add_argument("--out", type=Path, required=True, help="Output candidate JSONL path")
    parser.add_argument(
        "--watermark",
        type=Path,
        default=None,
        help="Stateful watermark file (.sqlite/.db or .json) for incremental scanning",
    )
    parser.add_argument("--value-model", type=Path, default=None, help="Optional V(s) model JSON for Delta-V")
    parser.add_argument(
        "--benchmark-cases-out", type=Path, default=None, help="Optional decision_benchmark JSON export"
    )
    parser.add_argument(
        "--delta-v-threshold", type=float, default=0.25, help="Min Delta-V drop for outcome_cliff"
    )
    parser.add_argument("--max-bundles", type=int, default=None, help="Optional cap on bundles processed")
    parser.add_argument(
        "--overwrite", action="store_true", help="Overwrite output JSONL instead of appending"
    )
    args = parser.parse_args(argv)

    cfg = HarvestConfig(delta_v_drop_threshold=args.delta_v_threshold)
    summary = harvest_directory(
        args.bundles,
        output_jsonl=args.out,
        watermark_path=args.watermark,
        value_model=args.value_model,
        config=cfg,
        append=not args.overwrite,
        max_bundles=args.max_bundles,
    )
    if args.benchmark_cases_out is not None:
        summary["benchmark_cases_exported"] = export_benchmark_cases_json(args.out, args.benchmark_cases_out)
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
