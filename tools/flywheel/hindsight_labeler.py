"""Loop 2: Offline Hindsight Auto-Labeler (``B3-Auto``).

Takes privacy-scrubbed hard-case candidates harvested by
``tools/flywheel/harvester.py``, constructs rich hindsight prompts containing
what the opponent actually played on the next 1-2 turns, final match outcome,
and optional ``Delta V``, queries a configurable teacher backend (single
high-effort call or N-sample consensus majority vote), applies symbolic
legality and self-harm checks, and emits schema-valid ``B3-Auto`` label JSON
directly consumable by ``tools/decision_benchmark.py --labels``.
"""

from __future__ import annotations

import argparse
import collections
import hashlib
import json
import math
import os
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from tools.flywheel._common import (
    assert_no_pii,
    bootstrap_repo_paths,
    card_is_land,
    card_is_removal,
    extract_life_totals,
    extract_seats,
    extract_turn_number,
)

LABEL_SCHEMA_VERSION = 2

_SYSTEM_PROMPT = (
    "You are a Mythic-level Magic: The Gathering rules judge and hindsight game reviewer. "
    "You are given a decision snapshot, legal options, and hindsight information about what "
    "happened on the next 1-2 turns and the final match result. "
    "Evaluate decisions fairly based on information available AT THE DECISION POINT, using "
    "hindsight only to detect overlooked threats, missed lethals, or unforced blunders (never "
    "require psychic knowledge of hidden cards unless telegraphed by open mana/posture). "
    "Return ONLY strict JSON with keys: "
    '{"status": "labelled"|"abstain", "pivotal": true|false, '
    '"acceptable": [["option_id", ...]], "blunders": [["option_id", ...]], "reason": "..."}.'
)

_HARMFUL_TARGET_RE = re.compile(
    r"\b(?:destroy|exile|sacrifice)\s+(?:up to \w+\s+)?(?:another\s+)?target\b"
    r"|\bdeals?\s+(?:\d+|x)\s+damage\s+to\s+(?:any target|target)\b"
    r"|\bgets?\s+[-−]\d+/[-−][1-9]",
    re.I,
)
_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.S)


class TeacherBackend(Protocol):
    """Minimal pluggable teacher interface for offline hindsight labeling."""

    model_name: str

    def complete(self, system_prompt: str, user_prompt: str, *, temperature: float = 0.0) -> str: ...


class OpenAICompatibleTeacher:
    """OpenAI-compatible chat-completions backend (vLLM / LiteLLM / OpenAI / proxy)."""

    def __init__(
        self,
        *,
        base_url: str,
        model: str,
        api_key: str = "",
        reasoning_effort: str | None = "high",
        timeout_s: float = 120.0,
    ):
        self.base_url = base_url.rstrip("/")
        self.model_name = model
        self.api_key = api_key
        self.reasoning_effort = reasoning_effort
        self.timeout_s = timeout_s

    def complete(self, system_prompt: str, user_prompt: str, *, temperature: float = 0.0) -> str:
        url = (
            self.base_url
            if self.base_url.endswith("/chat/completions")
            else f"{self.base_url}/chat/completions"
        )
        body: dict[str, Any] = {
            "model": self.model_name,
            "temperature": float(temperature),
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }
        if self.reasoning_effort:
            body["reasoning_effort"] = self.reasoning_effort
        data = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(url, data=data, method="POST")
        req.add_header("Content-Type", "application/json")
        req.add_header("User-Agent", "mtgacoach-flywheel-labeler/1.0")
        if self.api_key:
            req.add_header("Authorization", f"Bearer {self.api_key}")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            snippet = exc.read().decode("utf-8", errors="replace")[:200]
            raise RuntimeError(f"Teacher HTTP {exc.code}: {snippet}") from exc
        except urllib.error.URLError as exc:
            raise RuntimeError(f"Teacher network error: {exc.reason}") from exc
        choices = payload.get("choices") or []
        if not choices:
            raise RuntimeError("Teacher response contained no choices")
        return str((choices[0].get("message") or {}).get("content") or "")


class DryRunHeuristicTeacher:
    """Zero-network deterministic offline teacher for ``--dry-run`` and smoke tests.

    Labels trivial/symbolic-clear cases conservatively and abstains on
    ambiguous decisions so offline dry runs exercise prompt generation,
    consensus voting, symbolic checks, and B3-Auto serialization end-to-end.
    """

    model_name = "dry-run-heuristic-v1"

    def complete(self, system_prompt: str, user_prompt: str, *, temperature: float = 0.0) -> str:
        # Extract option IDs listed in prompt to ensure valid structured dry-run output.
        option_ids = re.findall(r"^\s*-\s*\[([^\]]+)\]", user_prompt, re.M)
        if not option_ids:
            return json.dumps(
                {
                    "status": "abstain",
                    "pivotal": False,
                    "acceptable": [],
                    "blunders": [],
                    "reason": "dry-run: no options",
                }
            )
        if len(option_ids) == 1:
            return json.dumps(
                {
                    "status": "labelled",
                    "pivotal": False,
                    "acceptable": [[option_ids[0]]],
                    "blunders": [],
                    "reason": "dry-run: forced single option",
                }
            )
        return json.dumps(
            {
                "status": "abstain",
                "pivotal": True,
                "acceptable": [],
                "blunders": [],
                "reason": "dry-run: multi-option decision requires live teacher model",
            }
        )


@dataclass(frozen=True)
class LabelerConfig:
    """Controls consensus voting, symbolic checks, and B3-Auto output metadata."""

    n_samples: int = 1
    consensus_ratio: float = 0.6
    temperature: float = 0.2
    max_cases: int | None = None
    corpus_file: str = "candidates.jsonl"


# ---------------------------------------------------------------------------
# Hindsight Prompt Builder
# ---------------------------------------------------------------------------


def _summarize_cards(cards: list[dict[str, Any]], *, limit: int = 18) -> list[str]:
    out: list[str] = []
    for c in cards[:limit]:
        if not isinstance(c, dict):
            continue
        name = str(c.get("name") or "?")
        stats = ""
        if c.get("power") is not None and c.get("toughness") is not None:
            stats = f" {c['power']}/{c['toughness']}"
        tapped = " [tapped]" if c.get("is_tapped") else ""
        mc = f" {c['mana_cost']}" if c.get("mana_cost") else ""
        out.append(f"{name}{mc}{stats}{tapped} (id={c.get('instance_id')})")
    return out


def build_hindsight_prompt(candidate: dict[str, Any]) -> str:
    """Render a compact, high-signal hindsight labeling prompt from a harvested candidate."""
    snap = candidate.get("state_snapshot") or candidate.get("snapshot") or {}
    state = snap.get("state") if isinstance(snap.get("state"), dict) else {}
    pending = candidate.get("pending_decision") or candidate.get("decision") or {}
    hindsight = candidate.get("hindsight_next_turns") or {}

    local, opp = extract_seats(state)
    hero_life, opp_life = extract_life_totals(state)
    turn = candidate.get("turn")
    if turn is None:
        turn = extract_turn_number(state)
    turn_obj = state.get("turn") if isinstance(state.get("turn"), dict) else {}
    phase = f"{turn_obj.get('phase', '')}/{turn_obj.get('step', '')}".strip("/")

    bf = [c for c in (state.get("battlefield") or []) if isinstance(c, dict)]
    hero_bf = [c for c in bf if local is None or c.get("controller_seat_id") == local]
    opp_bf = [
        c
        for c in bf
        if (opp is not None and c.get("controller_seat_id") == opp)
        or (local is not None and c.get("controller_seat_id") not in (None, local))
    ]
    hand = [c for c in (state.get("hand") or []) if isinstance(c, dict)]
    stack = [c for c in (state.get("stack") or []) if isinstance(c, dict)]
    zones = state.get("zones") if isinstance(state.get("zones"), dict) else {}

    lines = [
        f"FORMAT: {candidate.get('format_name', 'unknown')} | ARCHETYPE: {candidate.get('archetype', 'unknown')}",
        f"TURN: {turn} ({phase or 'main'}) | PLAY/DRAW: {candidate.get('play_or_draw', 'unknown')}",
        f"LIFE: Hero {int(hero_life)} vs Opp {int(opp_life)} | Opp hand count: {zones.get('opponent_hand_count', '?')}",
        f"TRIGGERS: {', '.join(candidate.get('trigger_tags') or [])}",
    ]
    if candidate.get("trigger_evidence"):
        lines.append("TRIGGER EVIDENCE: " + " ; ".join(str(x) for x in candidate["trigger_evidence"][:3]))

    lines.append("HERO BATTLEFIELD: " + (", ".join(_summarize_cards(hero_bf)) or "(empty)"))
    lines.append("OPP BATTLEFIELD: " + (", ".join(_summarize_cards(opp_bf)) or "(empty)"))
    if stack:
        lines.append("STACK: " + ", ".join(_summarize_cards(stack, limit=8)))
    lines.append("HERO HAND: " + (", ".join(_summarize_cards(hand, limit=12)) or "(empty)"))

    req_type = pending.get("request_type", "unknown")
    options = pending.get("options") or []
    lines.append(f"\nPENDING DECISION ({req_type}, {len(options)} legal options):")
    for opt in options:
        if not isinstance(opt, dict):
            continue
        oid = str(opt.get("option_id") or "")
        label = str(opt.get("label") or opt.get("description") or oid)
        lines.append(f"  - [{oid}] {label}")

    lines.append(f"\nAUTOPILOT CHOSE: {json.dumps(candidate.get('chosen_options') or [])}")

    # Hindsight section
    lines.append("\nHINDSIGHT (NEXT 1-2 TURNS & OUTCOME):")
    lines.append(
        f"  Final match result: {candidate.get('match_result', hindsight.get('final_match_result', 'unknown'))} "
        f"| Turns remaining: {hindsight.get('turns_remaining', '?')}"
    )
    if candidate.get("v_before") is not None or hindsight.get("delta_v") is not None:
        v_b = candidate.get("v_before", hindsight.get("v_before"))
        dv = candidate.get("delta_v", hindsight.get("delta_v"))
        lines.append(f"  Value model: V_before={v_b}, Delta_V={dv}")
    if hindsight:
        lines.append(
            f"  Life trajectory (T{hindsight.get('from_turn')}->T{hindsight.get('to_turn')}): "
            f"Hero {hindsight.get('hero_life_before')}->{hindsight.get('hero_life_after')} "
            f"({hindsight.get('hero_life_delta', 0):+d}), "
            f"Opp {hindsight.get('opp_life_before')}->{hindsight.get('opp_life_after')} "
            f"({hindsight.get('opp_life_delta', 0):+d})"
        )
        revealed = hindsight.get("opponent_cards_revealed") or []
        if revealed:
            rev_str = ", ".join(f"T{r.get('turn')} {r.get('name')} ({r.get('zone')})" for r in revealed[:8])
            lines.append(f"  Opponent played/revealed next: {rev_str}")
        else:
            lines.append("  Opponent played/revealed next: (none observed)")

    lines.append("\nRespond with ONLY the JSON object.")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Symbolic Legality & Self-Harm Verification
# ---------------------------------------------------------------------------


def validate_selection_legality(pending_decision: dict[str, Any], selection: list[str]) -> bool:
    """Verify *selection* uses valid option IDs and satisfies decision cardinality rules."""
    if not isinstance(selection, list) or not all(isinstance(x, str) for x in selection):
        return False
    options = pending_decision.get("options") or []
    valid_ids = {
        str(o.get("option_id")) for o in options if isinstance(o, dict) and o.get("option_id") is not None
    }
    if not valid_ids:
        return False
    if any(x not in valid_ids for x in selection):
        return False
    if len(selection) != len(set(selection)):
        return False

    # Use native arenamcp typed_decisions validator when available.
    bootstrap_repo_paths()
    try:
        from tools.decision_benchmark import typed_decision

        return bool(typed_decision(pending_decision).selection_is_valid(selection))
    except Exception:
        pass

    # Fallback cardinality bounds.
    req_type = str(pending_decision.get("request_type") or "")
    min_sel = pending_decision.get("min_selections", pending_decision.get("min_targets"))
    max_sel = pending_decision.get("max_selections", pending_decision.get("max_targets"))
    if req_type in {"ActionsAvailable", "Mulligan", "OptionalAction", "CastingTimeOptions"}:
        return len(selection) == 1
    if isinstance(min_sel, int) and len(selection) < min_sel:
        return False
    if isinstance(max_sel, int) and max_sel > 0 and len(selection) > max_sel:
        return False
    if req_type in {"SelectTargets", "SelectN", "Search", "Group"} and min_sel is None and not selection:
        return False
    return True


def is_symbolic_self_harm(
    state: dict[str, Any],
    pending_decision: dict[str, Any],
    selection: list[str],
) -> tuple[bool, str]:
    """Detect obvious symbolic self-harm (e.g., aiming hostile removal at own permanent when opponent targets exist)."""
    req_type = str(pending_decision.get("request_type") or "")
    if req_type != "SelectTargets" or not selection:
        return False, ""

    # Determine if the source spell/ability is unambiguously hostile removal.
    source_text = str(
        pending_decision.get("source_oracle_text")
        or pending_decision.get("prompt_text")
        or (pending_decision.get("metadata") or {}).get("source_oracle_text")
        or ""
    )
    if not source_text:
        stack = state.get("stack") or []
        if stack and isinstance(stack[-1], dict):
            source_text = str(stack[-1].get("oracle_text") or "")
    if not source_text:
        return False, ""
    if not (
        _HARMFUL_TARGET_RE.search(source_text)
        or card_is_removal({"oracle_text": source_text, "type_line": "Instant"})
    ):
        return False, ""

    local, opp = extract_seats(state)
    if local is None:
        return False, ""

    # Map battlefield instance_id -> controller_seat_id
    ctrl_by_iid: dict[int, int] = {}
    for card in state.get("battlefield") or ():
        if (
            isinstance(card, dict)
            and isinstance(card.get("instance_id"), int)
            and isinstance(card.get("controller_seat_id"), int)
        ):
            if not card_is_land(card):
                ctrl_by_iid[card["instance_id"]] = card["controller_seat_id"]

    options = pending_decision.get("options") or []
    opt_by_id = {str(o.get("option_id")): o for o in options if isinstance(o, dict)}

    def _target_controller(oid: str) -> int | None:
        opt = opt_by_id.get(oid) or {}
        meta = opt.get("metadata") if isinstance(opt.get("metadata"), dict) else {}
        iid = meta.get("instance_id", meta.get("targetInstanceId"))
        if iid is None and oid.startswith("tgt:"):
            try:
                iid = int(oid.split(":", 1)[1])
            except ValueError:
                iid = None
        if isinstance(iid, int):
            return ctrl_by_iid.get(iid)
        return None

    has_opp_target = any(
        (c := _target_controller(oid)) is not None and (c == opp if opp is not None else c != local)
        for oid in opt_by_id
    )
    if not has_opp_target:
        return False, ""

    for chosen_oid in selection:
        ctrl = _target_controller(chosen_oid)
        if ctrl == local:
            return (
                True,
                f"symbolic_self_harm: hostile removal targeting hero permanent {chosen_oid} while opponent targets exist",
            )
    return False, ""


def _parse_teacher_json(raw_text: str) -> dict[str, Any] | None:
    text = str(raw_text or "").strip()
    if not text:
        return None
    m = _JSON_FENCE_RE.search(text)
    if m:
        text = m.group(1).strip()
    else:
        first = text.find("{")
        last = text.rfind("}")
        if first != -1 and last > first:
            text = text[first : last + 1]
    try:
        obj = json.loads(text)
    except ValueError:
        return None
    return obj if isinstance(obj, dict) else None


def _normalize_selection_list(raw: Any) -> list[tuple[str, ...]]:
    if not isinstance(raw, list):
        return []
    out: list[tuple[str, ...]] = []
    seen: set[tuple[str, ...]] = set()
    for item in raw:
        if isinstance(item, str):
            sel = (item,)
        elif isinstance(item, list) and all(isinstance(x, str) for x in item):
            sel = tuple(sorted(item))
        else:
            continue
        if sel not in seen:
            seen.add(sel)
            out.append(sel)
    return out


# ---------------------------------------------------------------------------
# Single-Case Consensus Labeling & Batch Pipeline
# ---------------------------------------------------------------------------


def label_candidate(
    candidate: dict[str, Any],
    teacher: TeacherBackend,
    *,
    config: LabelerConfig | None = None,
    index: int = 0,
) -> dict[str, Any]:
    """Label one harvested candidate using consensus voting + symbolic verification."""
    cfg = config or LabelerConfig()
    snap = candidate.get("state_snapshot") or candidate.get("snapshot") or {}
    state = snap.get("state") if isinstance(snap.get("state"), dict) else {}
    pending = candidate.get("pending_decision") or candidate.get("decision") or {}
    req_type = str(pending.get("request_type") or "unknown")
    strata = [str(s) for s in (candidate.get("trigger_tags") or candidate.get("strata") or [])]
    primary_stratum = str(candidate.get("primary_stratum") or (strata[0] if strata else "unclassified"))

    prompt = build_hindsight_prompt(candidate)
    n_samples = max(1, int(cfg.n_samples))
    temp = 0.0 if n_samples == 1 else float(cfg.temperature)

    valid_votes = 0
    labelled_votes = 0
    pivotal_votes = 0
    acc_counter: collections.Counter[tuple[str, ...]] = collections.Counter()
    blunder_counter: collections.Counter[tuple[str, ...]] = collections.Counter()
    reasons: list[str] = []
    symbolic_rejections: list[str] = []

    for _ in range(n_samples):
        try:
            raw = teacher.complete(_SYSTEM_PROMPT, prompt, temperature=temp)
        except Exception as exc:
            symbolic_rejections.append(f"teacher_error: {type(exc).__name__}")
            continue
        parsed = _parse_teacher_json(raw)
        if parsed is None:
            symbolic_rejections.append("invalid_json")
            continue
        valid_votes += 1
        status = str(parsed.get("status") or "abstain").strip().lower()
        if parsed.get("pivotal") is True:
            pivotal_votes += 1
        reason = str(parsed.get("reason") or "").strip()
        if reason:
            reasons.append(reason)
        if status != "labelled":
            continue

        vote_acc = _normalize_selection_list(parsed.get("acceptable"))
        vote_blun = _normalize_selection_list(parsed.get("blunders"))

        legal_acc: list[tuple[str, ...]] = []
        for sel in vote_acc:
            sel_list = list(sel)
            if not validate_selection_legality(pending, sel_list):
                symbolic_rejections.append(f"illegal_acceptable:{sel_list}")
                continue
            harmful, harm_reason = is_symbolic_self_harm(state, pending, sel_list)
            if harmful:
                symbolic_rejections.append(harm_reason)
                # Self-harm option can never be acceptable; record as blunder vote instead.
                blunder_counter[sel] += 1
                continue
            legal_acc.append(sel)

        legal_blun: list[tuple[str, ...]] = []
        for sel in vote_blun:
            sel_list = list(sel)
            if validate_selection_legality(pending, sel_list):
                legal_blun.append(sel)
            else:
                symbolic_rejections.append(f"illegal_blunder:{sel_list}")

        if legal_acc:
            labelled_votes += 1
            for sel in legal_acc:
                acc_counter[sel] += 1
            for sel in legal_blun:
                if sel not in legal_acc:
                    blunder_counter[sel] += 1

    min_votes = max(1, int(math.ceil(n_samples * float(cfg.consensus_ratio))))
    acceptable = [list(sel) for sel, cnt in acc_counter.most_common() if cnt >= min_votes]
    acceptable_set = {tuple(sel) for sel in acceptable}
    blunders = [
        list(sel)
        for sel, cnt in blunder_counter.most_common()
        if cnt >= min_votes and sel not in acceptable_set
    ]

    if labelled_votes >= min_votes and acceptable:
        final_status = "labelled"
        confidence = round(labelled_votes / max(1, valid_votes), 4)
    else:
        final_status = "abstain"
        acceptable = []
        blunders = []
        confidence = 0.0

    pivotal = (pivotal_votes >= math.ceil(max(1, valid_votes) * 0.5)) if valid_votes > 0 else None
    reason_out = reasons[0][:400] if reasons else ("; ".join(symbolic_rejections[:2]) or "abstained")

    row = {
        "index": int(index),
        "request_type": req_type,
        "primary_stratum": primary_stratum,
        "strata": strata,
        "status": final_status,
        "pivotal": pivotal,
        "acceptable": acceptable,
        "blunders": blunders,
        "reason": reason_out,
        "confidence": confidence,
        "consensus_votes": {
            "requested": n_samples,
            "valid": valid_votes,
            "labelled": labelled_votes,
            "threshold": min_votes,
        },
        "symbolic_rejections": symbolic_rejections[:5],
        "teacher_model": getattr(teacher, "model_name", type(teacher).__name__),
    }
    assert_no_pii(row)
    return row


def label_candidates(
    candidates: list[dict[str, Any]],
    teacher: TeacherBackend,
    *,
    config: LabelerConfig | None = None,
) -> dict[str, Any]:
    """Build a complete ``B3-Auto`` labels document compatible with ``decision_benchmark.py --labels``."""
    cfg = config or LabelerConfig()
    items = candidates[: cfg.max_cases] if cfg.max_cases is not None else list(candidates)

    labels: dict[str, dict[str, Any]] = {}
    by_primary: collections.Counter[str] = collections.Counter()
    by_req: collections.Counter[str] = collections.Counter()
    labelled_count = 0
    abstain_count = 0

    for idx, cand in enumerate(items):
        cid = str(cand.get("case_id") or "")
        if not cid or cid in labels:
            continue
        row = label_candidate(cand, teacher, config=cfg, index=idx)
        labels[cid] = row
        by_primary[row["primary_stratum"]] += 1
        by_req[row["request_type"]] += 1
        if row["status"] == "labelled":
            labelled_count += 1
        else:
            abstain_count += 1

    corpus_digest = hashlib.sha256(
        json.dumps([c.get("case_id") for c in items], separators=(",", ":")).encode("utf-8")
    ).hexdigest()

    doc = {
        "schema_version": LABEL_SCHEMA_VERSION,
        "benchmark": "B3-Auto",
        "generated_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "teacher_model": getattr(teacher, "model_name", type(teacher).__name__),
        "consensus_samples": cfg.n_samples,
        "corpus_file": cfg.corpus_file,
        "corpus_sha256": corpus_digest,
        "counts": {
            "total": len(labels),
            "labelled": labelled_count,
            "abstain": abstain_count,
            "by_primary_stratum": dict(by_primary),
            "by_request_type": dict(by_req),
        },
        "labels": labels,
    }
    assert_no_pii(doc)
    return doc


def load_candidates_jsonl(path: str | Path) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    with Path(path).open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            records.append(json.loads(line))
    return records


def label_jsonl_file(
    candidates_jsonl: str | Path,
    output_labels_json: str | Path,
    teacher: TeacherBackend,
    *,
    config: LabelerConfig | None = None,
) -> dict[str, Any]:
    """Read harvested candidates JSONL, auto-label into ``B3-Auto``, and write output JSON."""
    cands = load_candidates_jsonl(candidates_jsonl)
    cfg = config or LabelerConfig(corpus_file=Path(candidates_jsonl).name)
    doc = label_candidates(cands, teacher, config=cfg)
    out = Path(output_labels_json)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(doc, indent=2, sort_keys=True), encoding="utf-8")
    return doc


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Offline hindsight auto-labeler producing B3-Auto labels.")
    parser.add_argument("--candidates", type=Path, required=True, help="Input harvested candidates JSONL")
    parser.add_argument("--out", type=Path, required=True, help="Output B3-Auto labels JSON path")
    parser.add_argument(
        "--base-url",
        default=os.environ.get("ARENAMCP_TEACHER_URL", "http://127.0.0.1:8000/v1"),
        help="OpenAI-compatible teacher endpoint ($ARENAMCP_TEACHER_URL)",
    )
    parser.add_argument(
        "--model",
        default=os.environ.get("ARENAMCP_TEACHER_MODEL", "teacher-high"),
        help="Teacher model ID ($ARENAMCP_TEACHER_MODEL)",
    )
    parser.add_argument("--api-key", default=os.environ.get("ARENAMCP_TEACHER_API_KEY", ""), help="API key")
    parser.add_argument("--reasoning-effort", default="high", help="Teacher reasoning effort")
    parser.add_argument("--samples", type=int, default=1, help="Consensus samples per candidate (N)")
    parser.add_argument("--consensus-ratio", type=float, default=0.6, help="Min fraction of votes to accept")
    parser.add_argument("--max-cases", type=int, default=None, help="Cap number of candidates labeled")
    parser.add_argument("--dry-run", action="store_true", help="Use offline deterministic heuristic teacher")
    args = parser.parse_args(argv)

    teacher: TeacherBackend
    if args.dry_run:
        teacher = DryRunHeuristicTeacher()
    else:
        teacher = OpenAICompatibleTeacher(
            base_url=args.base_url,
            model=args.model,
            api_key=args.api_key,
            reasoning_effort=args.reasoning_effort,
        )

    cfg = LabelerConfig(
        n_samples=max(1, args.samples),
        consensus_ratio=args.consensus_ratio,
        max_cases=args.max_cases,
        corpus_file=args.candidates.name,
    )
    doc = label_jsonl_file(args.candidates, args.out, teacher, config=cfg)
    print(
        json.dumps({"benchmark": doc["benchmark"], "counts": doc["counts"], "out": str(args.out)}, indent=2)
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
