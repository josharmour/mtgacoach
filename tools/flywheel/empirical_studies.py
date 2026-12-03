"""Loop 1: Empirical Deck Studies Aggregator (17Lands-style fleet analytics).

Aggregates uploaded ``match_bundles`` grouped by ``deck_identity`` /
``deck_name`` to compute statistically guarded empirical metrics:

- Opening-hand keep win rate by ``(land_count, has_creature, play_or_draw, policy)``
- Turn-length win-rate curve & average turn-to-kill
- Play vs. Draw win rate & matchup win rate by opponent color / macro-archetype
- Compact, PII-free empirical strategy addendum blocks guarded by Wilson 95%
  confidence intervals and strict minimum sample thresholds, ready to merge
  into ``/v1/deck-studies``.
"""

from __future__ import annotations

import argparse
import collections
import copy
import json
import re
import statistics
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from tools.flywheel._common import (
    DEFAULT_BUNDLES_DIR,
    UNKNOWN,
    assert_no_pii,
    bundle_format,
    bundle_match_id,
    bundle_result,
    canonical_color_pair,
    card_is_counterspell,
    card_is_creature,
    card_is_land,
    card_is_removal,
    card_is_sweeper,
    card_mana_value,
    compute_deck_identity,
    extract_seats,
    extract_turn_number,
    infer_deck_colors_from_cards,
    infer_play_or_draw,
    is_mulligan_away,
    iter_bundle_paths,
    load_bundle,
    wilson_interval,
)

_MULLIGAN_GUARD_KEEP_RE = re.compile(r"Mulligan guard:\s*KEEP", re.I)
_MULLIGAN_GUARD_LANDS_RE = re.compile(r"(\d+)\s+lands?", re.I)


@dataclass(frozen=True)
class EmpiricalConfig:
    """Minimum-sample guards preventing noisy small-sample guidance from being emitted."""

    min_deck_matches: int = 15
    min_bucket_samples: int = 8
    max_addendum_lines: int = 10


def _wilson_bucket(wins: int, total: int) -> dict[str, Any]:
    lo, hi = wilson_interval(wins, total)
    wr = (wins / total) if total > 0 else None
    return {
        "wins": int(wins),
        "games": int(total),
        "win_rate": round(wr, 4) if wr is not None else None,
        "wilson_95_low": round(lo, 4),
        "wilson_95_high": round(hi, 4),
    }


def _turn_bucket(turn: int) -> str:
    if turn <= 5:
        return "T1-5"
    if turn <= 8:
        return "T6-8"
    if turn <= 11:
        return "T9-11"
    return "T12+"


def _extract_opening_hand_keep(bundle: dict[str, Any], play_draw: str) -> dict[str, Any] | None:
    """Extract kept opening-hand signature ``(land_count, has_creature, play_or_draw, policy)``."""
    decisions = (bundle.get("packet") or {}).get("decisions") or []
    coach_lines = [
        str(line) for line in ((bundle.get("coach_log") or {}).get("lines") or []) if isinstance(line, str)
    ]
    guard_lines = [line for line in coach_lines if _MULLIGAN_GUARD_KEEP_RE.search(line)]
    had_guard_keep = bool(guard_lines)

    kept_mulligan_dec: dict[str, Any] | None = None
    mulligans_taken = 0
    for dec in decisions:
        if not isinstance(dec, dict):
            continue
        pending = dec.get("pending_decision") or {}
        if pending.get("request_type") != "Mulligan":
            continue
        chosen = list(dec.get("chosen_options") or [])
        if is_mulligan_away(chosen):
            mulligans_taken += 1
            continue
        kept_mulligan_dec = dec
        break

    if kept_mulligan_dec is not None:
        st = (kept_mulligan_dec.get("state_snapshot") or {}).get("state") or {}
        hand = [c for c in (st.get("hand") or []) if isinstance(c, dict)]
        if hand:
            lands = sum(1 for c in hand if card_is_land(c))
            has_creature = any(card_is_creature(c) for c in hand)
            dc = st.get("decision_context") if isinstance(st.get("decision_context"), dict) else {}
            mc = dc.get("mulligan_count", dc.get("mulliganCount"))
            m_count = int(mc) if isinstance(mc, int) else mulligans_taken
            if had_guard_keep:
                policy = f"mulligan_guard_keep_{max(4, 7 - m_count)}"
            else:
                policy = f"planner_keep_{max(4, 7 - m_count)}"
            return {
                "land_count": int(lands),
                "has_creature": bool(has_creature),
                "play_or_draw": play_draw,
                "policy": policy,
                "mulligan_count": m_count,
            }

    # Fallback: parse explicit land count from Mulligan guard KEEP log line.
    if guard_lines:
        m = _MULLIGAN_GUARD_LANDS_RE.search(guard_lines[-1])
        if m:
            return {
                "land_count": int(m.group(1)),
                "has_creature": None,
                "play_or_draw": play_draw,
                "policy": "mulligan_guard_log",
                "mulligan_count": 0,
            }
    return None


def _extract_opponent_profile(bundle: dict[str, Any]) -> tuple[str, str]:
    """Return ``(opp_colors_wubrg, opp_macro_archetype)`` from public opponent cards seen."""
    decisions = (bundle.get("packet") or {}).get("decisions") or []
    seen_cards: dict[int, dict[str, Any]] = {}
    fallback_cards: dict[str, dict[str, Any]] = {}

    for dec in decisions:
        if not isinstance(dec, dict):
            continue
        st = (dec.get("state_snapshot") or {}).get("state")
        if not isinstance(st, dict):
            continue
        local, opp = extract_seats(st)
        for zone in ("battlefield", "stack", "graveyard", "exile", "command"):
            for card in st.get(zone) or ():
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
                if isinstance(iid, int) and iid not in seen_cards:
                    seen_cards[iid] = card
                elif card.get("name"):
                    fallback_cards.setdefault(str(card["name"]), card)

    cards = list(seen_cards.values()) if seen_cards else list(fallback_cards.values())
    colors = infer_deck_colors_from_cards(cards)
    opp_colors = canonical_color_pair(colors) if colors else UNKNOWN
    nonlands = [c for c in cards if not card_is_land(c)]
    if not nonlands:
        return opp_colors, UNKNOWN

    creatures = sum(1 for c in nonlands if card_is_creature(c))
    sweepers = sum(1 for c in nonlands if card_is_sweeper(c))
    counters = sum(1 for c in nonlands if card_is_counterspell(c))
    removals = sum(1 for c in nonlands if card_is_removal(c))
    cmcs = [card_mana_value(c) for c in nonlands]
    avg_cmc = sum(cmcs) / len(cmcs)
    creature_share = creatures / len(nonlands)

    if sweepers >= 1 or counters >= 2 or (creature_share < 0.25 and removals + counters >= 2):
        macro = "control"
    elif avg_cmc <= 2.45 and creature_share >= 0.45:
        macro = "aggro"
    else:
        macro = "midrange"
    return opp_colors, macro


def _build_addendum_block(study_entry: dict[str, Any], cfg: EmpiricalConfig) -> tuple[bool, str, list[str]]:
    """Build a compact, Wilson-guarded empirical strategy addendum block.

    Returns ``(emitted, markdown_block, bullets)``. Emits NOTHING unless the
    deck has at least ``cfg.min_deck_matches`` decided matches and at least
    one statistically supported finding.
    """
    overall = study_entry["overall"]
    if overall["games"] < cfg.min_deck_matches:
        return False, "", []

    bullets: list[str] = []
    wr_pct = 100.0 * float(overall["win_rate"])
    lo_pct = 100.0 * float(overall["wilson_95_low"])
    hi_pct = 100.0 * float(overall["wilson_95_high"])
    bullets.append(
        f"Fleet baseline ({overall['wins']}-{overall['games'] - overall['wins']}, n={overall['games']}): "
        f"{wr_pct:.1f}% WR (95% Wilson [{lo_pct:.1f}%, {hi_pct:.1f}%])."
    )

    # Play vs Draw
    pvd = study_entry["play_vs_draw"]
    play_b = pvd.get("play") or {}
    draw_b = pvd.get("draw") or {}
    if play_b.get("games", 0) >= cfg.min_bucket_samples and draw_b.get("games", 0) >= cfg.min_bucket_samples:
        p_wr = 100.0 * float(play_b["win_rate"])
        d_wr = 100.0 * float(draw_b["win_rate"])
        bullets.append(
            f"Play vs. Draw: {p_wr:.1f}% on play (n={play_b['games']}, CI "
            f"[{100.0 * play_b['wilson_95_low']:.0f}-{100.0 * play_b['wilson_95_high']:.0f}%]) vs. "
            f"{d_wr:.1f}% on draw (n={draw_b['games']}, CI "
            f"[{100.0 * draw_b['wilson_95_low']:.0f}-{100.0 * draw_b['wilson_95_high']:.0f}%])."
        )

    # Opening-hand keeps meeting min_bucket_samples
    keep_rows = [
        row
        for row in study_entry["opening_hand_keeps"]
        if row["games"] >= cfg.min_bucket_samples and row["win_rate"] is not None
    ]
    keep_rows.sort(key=lambda r: (-float(r["win_rate"]), -int(r["games"])))
    if keep_rows:
        best = keep_rows[0]
        if float(best["win_rate"]) >= float(overall["win_rate"]) + 0.03:
            crea_note = (
                "w/ creature"
                if best["has_creature"] is True
                else ("no creature" if best["has_creature"] is False else "any hand")
            )
            bullets.append(
                f"Strongest keep bucket: {best['land_count']} lands ({crea_note}, {best['play_or_draw']}, "
                f"{best['policy']}) -> {100.0 * best['win_rate']:.1f}% WR "
                f"(n={best['games']}, 95% CI [{100.0 * best['wilson_95_low']:.0f}-{100.0 * best['wilson_95_high']:.0f}%])."
            )
    if len(keep_rows) >= 2:
        worst = keep_rows[-1]
        if float(worst["win_rate"]) < float(overall["win_rate"]) - 0.05:
            crea_note = (
                "w/ creature"
                if worst["has_creature"] is True
                else ("no creature" if worst["has_creature"] is False else "any hand")
            )
            bullets.append(
                f"Risky keep bucket: {worst['land_count']} lands ({crea_note}, {worst['play_or_draw']}, "
                f"{worst['policy']}) -> {100.0 * worst['win_rate']:.1f}% WR "
                f"(n={worst['games']}, 95% CI [{100.0 * worst['wilson_95_low']:.0f}-{100.0 * worst['wilson_95_high']:.0f}%]); "
                "consider stricter mulligan bar."
            )

    # Turn-length curve & average turn-to-kill
    ttk = study_entry["turn_length"]
    if ttk.get("avg_turn_to_kill") is not None and ttk.get("win_turns_n", 0) >= cfg.min_bucket_samples:
        bullets.append(
            f"Tempo profile: avg turn-to-kill T{ttk['avg_turn_to_kill']:.1f} "
            f"(median T{ttk['median_turn_to_kill']:.1f}, n={ttk['win_turns_n']} wins)."
        )
    curve_parts = []
    for bucket_name in ("T1-5", "T6-8", "T9-11", "T12+"):
        row = (ttk.get("by_bucket") or {}).get(bucket_name)
        if row and row["games"] >= cfg.min_bucket_samples:
            curve_parts.append(f"{bucket_name}: {100.0 * row['win_rate']:.0f}% (n={row['games']})")
    if curve_parts:
        bullets.append("Turn-length WR curve: " + " | ".join(curve_parts) + ".")

    # Matchups by opponent archetype & colors meeting min_bucket_samples
    for label, section_key in (
        ("Opponent archetype", "by_opponent_archetype"),
        ("Opponent colors", "by_opponent_colors"),
    ):
        rows = [
            (k, v)
            for k, v in (study_entry["matchups"].get(section_key) or {}).items()
            if k != UNKNOWN and v["games"] >= cfg.min_bucket_samples
        ]
        rows.sort(key=lambda kv: (-kv[1]["games"], kv[0]))
        if rows:
            parts = [
                f"{k}: {100.0 * v['win_rate']:.0f}% (n={v['games']}, CI "
                f"[{100.0 * v['wilson_95_low']:.0f}-{100.0 * v['wilson_95_high']:.0f}%])"
                for k, v in rows[:4]
            ]
            bullets.append(f"{label} matchups: " + "; ".join(parts) + ".")

    bullets = bullets[: cfg.max_addendum_lines]
    header = (
        f"EMPIRICAL FLEET ADDENDUM ({study_entry['deck_name']} | {study_entry['format_name']} | "
        f"n={overall['games']} decided):"
    )
    block = "\n".join([header, *(f"- {b}" for b in bullets)])
    return True, block, bullets


def aggregate_empirical_studies(
    bundles: list[tuple[str, dict[str, Any]]],
    *,
    config: EmpiricalConfig | None = None,
) -> dict[str, Any]:
    """Aggregate empirical fleet studies grouped by ``deck_identity``."""
    cfg = config or EmpiricalConfig()

    # Fold match-level outcome per match_id (last bundle wins), while preserving game-level telemetry.
    grouped_decks: dict[str, dict[str, Any]] = {}

    def _deck_acc(deck_id: str, deck_name: str, fmt: str) -> dict[str, Any]:
        acc = grouped_decks.get(deck_id)
        if acc is None:
            acc = {
                "deck_identity": deck_id,
                "deck_name": deck_name,
                "format_name": fmt,
                "matches_seen": {},  # match_id -> result
                "games_decided": 0,
                "games_won": 0,
                "play_draw": collections.defaultdict(lambda: [0, 0]),
                "keeps": collections.defaultdict(lambda: [0, 0]),
                "turn_buckets": collections.defaultdict(lambda: [0, 0]),
                "by_exact_turn": collections.defaultdict(lambda: [0, 0]),
                "win_turns": [],
                "loss_turns": [],
                "opp_colors": collections.defaultdict(lambda: [0, 0]),
                "opp_archetypes": collections.defaultdict(lambda: [0, 0]),
            }
            grouped_decks[deck_id] = acc
        elif acc["deck_name"] == UNKNOWN and deck_name != UNKNOWN:
            acc["deck_name"] = deck_name
        return acc

    total_bundles = 0
    decided_bundles = 0

    for match_id, bundle in bundles:
        total_bundles += 1
        res = bundle_result(bundle)
        if res not in ("win", "loss"):
            continue
        decided_bundles += 1
        is_win = 1 if res == "win" else 0
        deck_id, deck_name = compute_deck_identity(bundle)
        fmt = bundle_format(bundle)
        acc = _deck_acc(deck_id, deck_name, fmt)

        acc["matches_seen"][match_id] = res
        acc["games_decided"] += 1
        acc["games_won"] += is_win

        decisions = (bundle.get("packet") or {}).get("decisions") or []
        play_draw = infer_play_or_draw(decisions)
        acc["play_draw"][play_draw][0] += is_win
        acc["play_draw"][play_draw][1] += 1

        keep = _extract_opening_hand_keep(bundle, play_draw)
        if keep is not None:
            k_key = (keep["land_count"], keep["has_creature"], keep["play_or_draw"], keep["policy"])
            acc["keeps"][k_key][0] += is_win
            acc["keeps"][k_key][1] += 1

        final_state = bundle.get("final_state") or {}
        final_turn = extract_turn_number(final_state) if isinstance(final_state, dict) else 0
        if final_turn <= 0:
            turns = [
                extract_turn_number((d.get("state_snapshot") or {}).get("state") or {})
                for d in decisions
                if isinstance(d, dict) and isinstance((d.get("state_snapshot") or {}).get("state"), dict)
            ]
            final_turn = max(turns) if turns else 0
        if final_turn > 0:
            tb = _turn_bucket(final_turn)
            acc["turn_buckets"][tb][0] += is_win
            acc["turn_buckets"][tb][1] += 1
            acc["by_exact_turn"][final_turn][0] += is_win
            acc["by_exact_turn"][final_turn][1] += 1
            if is_win:
                acc["win_turns"].append(final_turn)
            else:
                acc["loss_turns"].append(final_turn)

        opp_colors, opp_macro = _extract_opponent_profile(bundle)
        acc["opp_colors"][opp_colors][0] += is_win
        acc["opp_colors"][opp_colors][1] += 1
        acc["opp_archetypes"][opp_macro][0] += is_win
        acc["opp_archetypes"][opp_macro][1] += 1

    studies: dict[str, dict[str, Any]] = {}
    emitted_count = 0
    suppressed_count = 0

    for deck_id, acc in sorted(grouped_decks.items(), key=lambda kv: (-len(kv[1]["matches_seen"]), kv[0])):
        match_wins = sum(1 for r in acc["matches_seen"].values() if r == "win")
        match_total = len(acc["matches_seen"])

        keep_rows: list[dict[str, Any]] = []
        for (lands, has_crea, pd_side, policy), (w, n) in sorted(
            acc["keeps"].items(), key=lambda kv: (-kv[1][1], kv[0][0], str(kv[0][2]))
        ):
            row = _wilson_bucket(w, n)
            row.update(
                {
                    "land_count": lands,
                    "has_creature": has_crea,
                    "play_or_draw": pd_side,
                    "policy": policy,
                    "meets_min_samples": n >= cfg.min_bucket_samples,
                }
            )
            keep_rows.append(row)

        play_b = _wilson_bucket(*acc["play_draw"]["play"])
        draw_b = _wilson_bucket(*acc["play_draw"]["draw"])
        play_draw_delta_pp = (
            round(100.0 * (play_b["win_rate"] - draw_b["win_rate"]), 2)
            if play_b["win_rate"] is not None and draw_b["win_rate"] is not None
            else None
        )

        win_turns = acc["win_turns"]
        loss_turns = acc["loss_turns"]
        entry: dict[str, Any] = {
            "deck_identity": deck_id,
            "deck_name": acc["deck_name"],
            "format_name": acc["format_name"],
            "overall": _wilson_bucket(match_wins, match_total),
            "games_overall": _wilson_bucket(acc["games_won"], acc["games_decided"]),
            "play_vs_draw": {
                "play": play_b,
                "draw": draw_b,
                "unknown": _wilson_bucket(*acc["play_draw"][UNKNOWN]),
                "play_minus_draw_pp": play_draw_delta_pp,
            },
            "opening_hand_keeps": keep_rows,
            "turn_length": {
                "avg_turn_to_kill": round(statistics.mean(win_turns), 2) if win_turns else None,
                "median_turn_to_kill": round(float(statistics.median(win_turns)), 2) if win_turns else None,
                "win_turns_n": len(win_turns),
                "avg_loss_turn": round(statistics.mean(loss_turns), 2) if loss_turns else None,
                "loss_turns_n": len(loss_turns),
                "by_bucket": {
                    b: _wilson_bucket(*acc["turn_buckets"][b])
                    for b in ("T1-5", "T6-8", "T9-11", "T12+")
                    if acc["turn_buckets"][b][1] > 0
                },
                "by_turn": {
                    str(t): _wilson_bucket(*acc["by_exact_turn"][t]) for t in sorted(acc["by_exact_turn"])
                },
            },
            "matchups": {
                "by_opponent_colors": {
                    k: _wilson_bucket(*v)
                    for k, v in sorted(acc["opp_colors"].items(), key=lambda kv: (-kv[1][1], kv[0]))
                },
                "by_opponent_archetype": {
                    k: _wilson_bucket(*v)
                    for k, v in sorted(acc["opp_archetypes"].items(), key=lambda kv: (-kv[1][1], kv[0]))
                },
            },
        }
        emitted, block, bullets = _build_addendum_block(entry, cfg)
        entry["addendum_emitted"] = emitted
        entry["addendum_block"] = block
        entry["addendum_bullets"] = bullets
        entry["suppressed_reason"] = (
            None
            if emitted
            else f"insufficient_samples ({match_total} < min_deck_matches={cfg.min_deck_matches})"
        )
        if emitted:
            emitted_count += 1
        else:
            suppressed_count += 1

        assert_no_pii(entry)
        studies[deck_id] = entry

    return {
        "schema_version": 1,
        "generated_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "bundles_total": total_bundles,
        "bundles_decided": decided_bundles,
        "decks_total": len(studies),
        "addenda_emitted": emitted_count,
        "addenda_suppressed": suppressed_count,
        "min_deck_matches": cfg.min_deck_matches,
        "min_bucket_samples": cfg.min_bucket_samples,
        "studies": studies,
    }


def merge_empirical_into_deck_study(
    existing_study: dict[str, Any] | None,
    empirical_entry: dict[str, Any],
    *,
    study_version: int = 1,
    model_id: str = "flywheel-empirical-v1",
) -> dict[str, Any] | None:
    """Merge a guarded empirical addendum into a ``POST /v1/deck-studies`` payload.

    Returns ``None`` if ``empirical_entry['addendum_emitted']`` is False (so
    noisy small-sample studies are never pushed).
    """
    if not empirical_entry.get("addendum_emitted") or not empirical_entry.get("addendum_block"):
        return None
    study_body = copy.deepcopy(existing_study) if isinstance(existing_study, dict) else {}
    inner = study_body.get("study") if isinstance(study_body.get("study"), dict) else study_body
    inner.setdefault("cards", [])
    inner.setdefault("interactions", [])
    chapters = study_body.setdefault("chapters", {})
    if not isinstance(chapters, dict):
        chapters = {}
        study_body["chapters"] = chapters
    chapters["empirical_fleet_addendum"] = {
        "text": empirical_entry["addendum_block"],
        "bullets": list(empirical_entry["addendum_bullets"]),
        "overall": empirical_entry["overall"],
        "play_vs_draw": empirical_entry["play_vs_draw"],
        "turn_length": empirical_entry["turn_length"],
    }
    payload = {
        "deck_hash": empirical_entry["deck_identity"],
        "study_version": int(study_version),
        "model_id": model_id,
        "study": study_body,
    }
    assert_no_pii(payload)
    # Enforce strict finite JSON (matching website/card_facts.py::_check_strict_json)
    json.dumps(payload, allow_nan=False)
    return payload


def upload_deck_study(
    base_url: str,
    license_key: str,
    payload: dict[str, Any],
    *,
    timeout_s: float = 30.0,
) -> dict[str, Any]:
    """POST a merged empirical study payload to ``/v1/deck-studies``."""
    assert_no_pii(payload)
    url = base_url.rstrip("/") + "/v1/deck-studies"
    body = json.dumps(payload, allow_nan=False).encode("utf-8")
    req = urllib.request.Request(url, data=body, method="POST")
    req.add_header("Content-Type", "application/json")
    req.add_header("Authorization", f"Bearer {license_key}")
    req.add_header("User-Agent", "mtgacoach-flywheel/1.0")
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:200]
        raise RuntimeError(f"POST /v1/deck-studies failed ({exc.code}): {detail}") from exc


def build_from_directory(
    bundles_dir: str | Path,
    *,
    output_path: str | Path | None = None,
    config: EmpiricalConfig | None = None,
    max_bundles: int | None = None,
) -> dict[str, Any]:
    """Load bundles from *bundles_dir*, build empirical deck studies, and optionally write JSON."""
    paths = iter_bundle_paths(bundles_dir)
    if max_bundles is not None and max_bundles > 0:
        paths = paths[:max_bundles]
    loaded: list[tuple[str, dict[str, Any]]] = []
    for p in paths:
        b = load_bundle(p, expand_snapshots=True)
        if b is not None:
            loaded.append((bundle_match_id(b, p), b))
    report = aggregate_empirical_studies(loaded, config=config)
    if output_path is not None:
        out = Path(output_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(report, indent=2, sort_keys=True), encoding="utf-8")
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Build 17Lands-style empirical deck studies from fleet bundles."
    )
    parser.add_argument("--bundles", type=Path, default=DEFAULT_BUNDLES_DIR, help="Match bundles directory")
    parser.add_argument("--out", type=Path, required=True, help="Output JSON path")
    parser.add_argument(
        "--min-deck-matches", type=int, default=15, help="Min matches before emitting addendum"
    )
    parser.add_argument("--min-bucket-samples", type=int, default=8, help="Min samples per bucket line")
    parser.add_argument("--max-bundles", type=int, default=None, help="Optional cap on bundles read")
    args = parser.parse_args(argv)

    cfg = EmpiricalConfig(
        min_deck_matches=max(1, args.min_deck_matches),
        min_bucket_samples=max(1, args.min_bucket_samples),
    )
    report = build_from_directory(
        args.bundles,
        output_path=args.out,
        config=cfg,
        max_bundles=args.max_bundles,
    )
    summary = {k: v for k, v in report.items() if k != "studies"}
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
