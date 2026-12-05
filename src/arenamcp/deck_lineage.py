"""Persistent deck revision lineage and before/after win-rate progression."""

from __future__ import annotations

import json
import logging
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT_LINEAGE_PATH = Path.home() / ".arenamcp" / "deck_lineage.json"
_LINEAGE_LOCK = threading.Lock()
_MAX_REVISIONS_PER_DECK = 100

_RESULT_MAP = {
    "win": "W",
    "w": "W",
    "loss": "L",
    "l": "L",
}


def _resolve_path(path: Path | None) -> Path:
    return path if path is not None else DEFAULT_LINEAGE_PATH


def _read_store(target: Path) -> dict[str, Any]:
    if not target.is_file():
        return {"decks": {}}
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError) as exc:
        logger.debug("Could not read deck lineage at %s: %s", target, exc)
        return {"decks": {}}
    if not isinstance(raw, dict):
        return {"decks": {}}
    decks = raw.get("decks")
    if not isinstance(decks, dict):
        return {"decks": {}}
    return {"decks": dict(decks)}


def _write_store(target: Path, data: dict[str, Any]) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
    tmp.replace(target)


def _rec_attr(rec: Any, key: str, default: Any = "") -> Any:
    if isinstance(rec, dict):
        return rec.get(key, default)
    return getattr(rec, key, default)


def _wl_counts(records: list[Any]) -> tuple[int, int]:
    wins = 0
    losses = 0
    for rec in records:
        code = _RESULT_MAP.get(str(_rec_attr(rec, "result", "") or "").strip().lower())
        if code == "W":
            wins += 1
        elif code == "L":
            losses += 1
    return wins, losses


def _stats_summary(wins: int, losses: int, *, identity: str = "") -> dict[str, Any]:
    total = wins + losses
    win_rate = round(wins / total, 4) if total > 0 else None
    out: dict[str, Any] = {
        "wins": wins,
        "losses": losses,
        "total": total,
        "win_rate": win_rate,
    }
    if identity:
        out["identity"] = identity
    return out


def record_deck_revision(
    deck_id: str,
    old_identity: str,
    new_identity: str,
    *,
    label: str = "",
    changes_summary: str = "",
    path: Path | None = None,
) -> dict[str, Any]:
    """Record a deck revision when ``deck_id`` and ``new_identity`` are valid and identity changed."""
    did = str(deck_id or "").strip()
    old_id = str(old_identity or "").strip()
    new_id = str(new_identity or "").strip()
    if not did or not new_id or old_id == new_id:
        return {}

    entry = {
        "deck_id": did,
        "old_identity": old_id,
        "new_identity": new_id,
        "label": str(label or "").strip(),
        "changes_summary": str(changes_summary or "").strip(),
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    target = _resolve_path(path)
    with _LINEAGE_LOCK:
        store = _read_store(target)
        decks = store.setdefault("decks", {})
        history = [dict(item) for item in (decks.get(did) or []) if isinstance(item, dict)]
        history.append(entry)
        decks[did] = history[-_MAX_REVISIONS_PER_DECK:]
        _write_store(target, store)
    return dict(entry)


def load_deck_lineage(deck_id: str, *, path: Path | None = None) -> list[dict[str, Any]]:
    """Return recorded revision entries for ``deck_id`` in chronological order."""
    did = str(deck_id or "").strip()
    if not did:
        return []
    target = _resolve_path(path)
    with _LINEAGE_LOCK:
        store = _read_store(target)
        raw_list = store.get("decks", {}).get(did) or []
        return [dict(item) for item in raw_list if isinstance(item, dict)]


def revision_win_rate_progression(
    deck_id: str,
    current_identity: str,
    match_records: list[Any],
    *,
    path: Path | None = None,
    deck_name: str = "",
) -> dict[str, Any]:
    """Compute last-5 form and before/after tuning win-rate progression across deck revisions."""
    did = str(deck_id or "").strip()
    cur_id = str(current_identity or "").strip()
    lineage = load_deck_lineage(did, path=path)

    known_identities: set[str] = set()
    for rev in lineage:
        old_val = str(rev.get("old_identity") or "").strip()
        new_val = str(rev.get("new_identity") or "").strip()
        if old_val:
            known_identities.add(old_val)
        if new_val:
            known_identities.add(new_val)
    if cur_id:
        known_identities.add(cur_id)
    elif lineage:
        cur_id = str(lineage[-1].get("new_identity") or "").strip()

    records = list(match_records or [])
    name_cf = str(deck_name or "").strip().casefold()
    if not name_cf and lineage:
        for rev in reversed(lineage):
            lbl = str(rev.get("label") or "").strip()
            if lbl:
                name_cf = lbl.casefold()
                break

    matched_for_form: list[Any] = []
    for rec in records:
        code = _RESULT_MAP.get(str(_rec_attr(rec, "result", "") or "").strip().lower())
        if code is None:
            continue
        rec_ident = str(_rec_attr(rec, "deck_identity", "") or "").strip()
        rec_did = str(_rec_attr(rec, "deck_id", "") or "").strip()
        if (rec_ident and rec_ident in known_identities) or (did and (rec_did == did or rec_ident == did)):
            matched_for_form.append(rec)
        elif not rec_ident and name_cf:
            rec_name = str(_rec_attr(rec, "deck_name", "") or "").strip().casefold()
            if rec_name == name_cf:
                matched_for_form.append(rec)

    if not matched_for_form and name_cf:
        for rec in records:
            code = _RESULT_MAP.get(str(_rec_attr(rec, "result", "") or "").strip().lower())
            if code is None:
                continue
            rec_name = str(_rec_attr(rec, "deck_name", "") or "").strip().casefold()
            if rec_name == name_cf:
                matched_for_form.append(rec)

    recent_form: list[str] = []
    for rec in matched_for_form[-5:]:
        code = _RESULT_MAP.get(str(_rec_attr(rec, "result", "") or "").strip().lower())
        if code is not None:
            recent_form.append(code)

    # Find the most recent previous identity with recorded matches.
    prev_candidates: list[str] = []
    for rev in reversed(lineage):
        for key in ("old_identity", "new_identity"):
            cand = str(rev.get(key) or "").strip()
            if cand and cand != cur_id and cand not in prev_candidates:
                prev_candidates.append(cand)

    prev_identity = ""
    prev_records: list[Any] = []
    for cand in prev_candidates:
        cand_recs = [
            rec
            for rec in records
            if str(_rec_attr(rec, "deck_identity", "") or "").strip() == cand
            and _RESULT_MAP.get(str(_rec_attr(rec, "result", "") or "").strip().lower()) is not None
        ]
        if cand_recs:
            prev_identity = cand
            prev_records = cand_recs
            break

    cur_records = (
        [
            rec
            for rec in records
            if str(_rec_attr(rec, "deck_identity", "") or "").strip() == cur_id
            and _RESULT_MAP.get(str(_rec_attr(rec, "result", "") or "").strip().lower()) is not None
        ]
        if cur_id
        else []
    )

    before: dict[str, Any] | None = None
    after: dict[str, Any] | None = None
    summary_text = ""

    if prev_identity and prev_records:
        pw, pl = _wl_counts(prev_records)
        cw, cl = _wl_counts(cur_records)
        before = _stats_summary(pw, pl, identity=prev_identity)
        after = _stats_summary(cw, cl, identity=cur_id)
        before_pct = round((before["win_rate"] or 0.0) * 100)
        if after["total"] > 0 and after["win_rate"] is not None:
            after_pct = round(after["win_rate"] * 100)
            summary_text = (
                f"Before tuning: {before_pct}% ({pw}W-{pl}L) \u2192 After tuning: {after_pct}% ({cw}W-{cl}L)"
            )
        else:
            summary_text = f"Before tuning: {before_pct}% ({pw}W-{pl}L) \u2192 After tuning: 0 games so far"
    elif cur_records:
        cw, cl = _wl_counts(cur_records)
        after = _stats_summary(cw, cl, identity=cur_id)

    return {
        "deck_id": did,
        "current_identity": cur_id,
        "previous_identity": prev_identity,
        "revision_count": len(lineage),
        "recent_form": recent_form,
        "before": before,
        "after": after,
        "summary_text": summary_text,
    }


__all__ = [
    "DEFAULT_LINEAGE_PATH",
    "load_deck_lineage",
    "record_deck_revision",
    "revision_win_rate_progression",
]
