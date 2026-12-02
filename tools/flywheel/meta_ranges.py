"""Loop 1: Crowdsourced Bayesian Opponent-Range Builder (``meta_ranges_v1.json``).

Aggregates public opponent cards revealed across fleet ``match_bundles`` by
``(format, opp_colors)`` to produce calibrated Beta-Binomial posterior
estimates for:

- ``P(instant_removal | open_mana, colors)``
- ``P(sweeper | turn, colors)``
- ``P(counterspell | open_mana, colors)``
- ``P(combat_trick | open_mana, colors)``
- Top archetype signatures & card inclusion rates

Exports a compact JSON table (``meta_ranges_v1.json``) with O(1) zero-latency
lookup consumable by ``AdversarialPosture``.
"""

from __future__ import annotations

import argparse
import collections
import json
import time
from pathlib import Path
from typing import Any

from tools.flywheel._common import (
    DEFAULT_BUNDLES_DIR,
    WUBRG_ORDER,
    assert_no_pii,
    bundle_format,
    bundle_match_id,
    canonical_color_pair,
    card_is_combat_trick,
    card_is_counterspell,
    card_is_instant,
    card_is_land,
    card_is_removal,
    card_is_sweeper,
    card_keywords,
    card_mana_value,
    extract_seats,
    infer_deck_colors_from_cards,
    iter_bundle_paths,
    load_bundle,
)

META_RANGES_SCHEMA_VERSION = 1
MANA_BUCKETS = ("1", "2", "3", "4+")
TURN_BUCKETS = ("<=3", "4", "5", "6+")

# Color-pie Beta(alpha, beta) priors with effective prior strength ~6 games so
# sparse cells smoothly regularize to MTG color-pie expectations while dense
# fleet cells converge cleanly to empirical rates.
_PRIOR_STRENGTH = 6.0


def _color_pie_prior_removal(colors: set[str], mana_bucket: str) -> float:
    base = 0.08
    if "B" in colors:
        base = max(base, 0.42 if mana_bucket in ("2", "3", "4+") else 0.22)
    if "R" in colors:
        base = max(base, 0.38 if mana_bucket in ("1", "2", "3", "4+") else 0.25)
    if "W" in colors:
        base = max(base, 0.30 if mana_bucket in ("2", "3", "4+") else 0.16)
    if "U" in colors:
        base = max(base, 0.22 if mana_bucket in ("2", "3", "4+") else 0.12)
    if "G" in colors and len(colors) == 1:
        base = 0.14 if mana_bucket in ("2", "3", "4+") else 0.06
    return base


def _color_pie_prior_sweeper(colors: set[str], turn_bucket: str) -> float:
    if not (colors & {"W", "B", "R"}):
        return 0.04 if turn_bucket in ("5", "6+") else 0.02
    if turn_bucket == "<=3":
        return 0.09 if ("R" in colors or "B" in colors) else 0.05
    if turn_bucket == "4":
        return 0.26 if "W" in colors else 0.18
    if turn_bucket == "5":
        return 0.34 if "W" in colors else 0.24
    return 0.38 if "W" in colors else 0.28


def _color_pie_prior_counterspell(colors: set[str], mana_bucket: str) -> float:
    if "U" not in colors:
        return 0.02
    if mana_bucket == "1":
        return 0.12
    if mana_bucket == "2":
        return 0.34
    if mana_bucket == "3":
        return 0.44
    return 0.48


def _color_pie_prior_trick(colors: set[str], mana_bucket: str) -> float:
    if not (colors & {"G", "W", "R"}):
        return 0.06
    if mana_bucket == "1":
        return 0.18
    if mana_bucket == "2":
        return 0.26
    return 0.28


def _beta_posterior(
    successes: int, trials: int, prior_mean: float, strength: float = _PRIOR_STRENGTH
) -> float:
    alpha = prior_mean * strength
    beta = (1.0 - prior_mean) * strength
    return round((successes + alpha) / (trials + alpha + beta), 4)


def _mana_threshold(bucket: str) -> float:
    if bucket == "1":
        return 1.0
    if bucket == "2":
        return 2.0
    if bucket == "3":
        return 3.0
    return 99.0


def _turn_threshold(bucket: str) -> float:
    if bucket == "<=3":
        return 3.0
    if bucket == "4":
        return 4.0
    if bucket == "5":
        return 5.0
    return 99.0


def _mana_to_bucket(open_mana: int) -> str:
    if open_mana <= 1:
        return "1"
    if open_mana == 2:
        return "2"
    if open_mana == 3:
        return "3"
    return "4+"


def _turn_to_bucket(turn: int) -> str:
    if turn <= 3:
        return "<=3"
    if turn == 4:
        return "4"
    if turn == 5:
        return "5"
    return "6+"


def _extract_opponent_revealed_cards(bundle: dict[str, Any]) -> tuple[set[str], list[dict[str, Any]]]:
    """Extract unique public opponent cards and their true deck colors from all decision snapshots."""
    decisions = (bundle.get("packet") or {}).get("decisions") or []
    by_instance: dict[int, dict[str, Any]] = {}
    by_name_fallback: dict[str, dict[str, Any]] = {}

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
                if isinstance(iid, int):
                    if iid not in by_instance:
                        by_instance[iid] = card
                elif card.get("name"):
                    by_name_fallback.setdefault(str(card["name"]), card)

    cards = list(by_instance.values()) if by_instance else list(by_name_fallback.values())
    colors = infer_deck_colors_from_cards(cards)
    return colors, cards


def build_meta_ranges(
    bundles: list[tuple[str, dict[str, Any]]],
    *,
    top_k_signatures: int = 8,
    prior_strength: float = _PRIOR_STRENGTH,
) -> dict[str, Any]:
    """Build Bayesian opponent-range lookup table across ``(format, opp_colors)``."""
    # Group accumulator: (format_name, opp_colors_str) -> counters
    cells: dict[tuple[str, str], dict[str, Any]] = {}

    def _cell(fmt: str, color_str: str) -> dict[str, Any]:
        key = (fmt, color_str)
        if key not in cells:
            cells[key] = {
                "games": 0,
                "instant_removal": collections.Counter(),
                "sweeper": collections.Counter(),
                "counterspell": collections.Counter(),
                "combat_trick": collections.Counter(),
                "card_games": collections.Counter(),
                "archetype_votes": collections.Counter(),
            }
        return cells[key]

    seen_games = 0
    for _, bundle in bundles:
        fmt = bundle_format(bundle)
        opp_colors_set, cards = _extract_opponent_revealed_cards(bundle)
        if not cards:
            continue
        seen_games += 1
        color_str = canonical_color_pair(opp_colors_set)
        cell = _cell(fmt, color_str)
        cell["games"] += 1

        # Deduplicate card names per game so inclusion rate is P(card seen in game).
        nonland_names: set[str] = set()
        inst_rem_cmcs: list[float] = []
        sweeper_cmcs: list[float] = []
        counter_cmcs: list[float] = []
        trick_cmcs: list[float] = []
        creature_count = 0
        nonland_cmcs: list[float] = []

        for card in cards:
            if card_is_land(card):
                continue
            name = str(card.get("name") or "").strip()
            if name:
                nonland_names.add(name)
            cmc = card_mana_value(card)
            nonland_cmcs.append(cmc)
            is_inst = card_is_instant(card) or "flash" in card_keywords(card)
            if is_inst and card_is_removal(card):
                inst_rem_cmcs.append(cmc)
            if card_is_sweeper(card):
                sweeper_cmcs.append(cmc)
            if card_is_counterspell(card):
                counter_cmcs.append(cmc)
            if card_is_combat_trick(card):
                trick_cmcs.append(cmc)
            if "creature" in str(card.get("type_line") or "").lower() or any(
                "creature" in str(t).lower() for t in (card.get("card_types") or ())
            ):
                creature_count += 1

        for name in nonland_names:
            cell["card_games"][name] += 1

        for mb in MANA_BUCKETS:
            thr = _mana_threshold(mb)
            if any(c <= thr for c in inst_rem_cmcs):
                cell["instant_removal"][mb] += 1
            if any(c <= thr for c in counter_cmcs):
                cell["counterspell"][mb] += 1
            if any(c <= thr for c in trick_cmcs):
                cell["combat_trick"][mb] += 1

        for tb in TURN_BUCKETS:
            thr = _turn_threshold(tb)
            if any(c <= thr for c in sweeper_cmcs):
                cell["sweeper"][tb] += 1

        if nonland_cmcs:
            avg_cmc = sum(nonland_cmcs) / len(nonland_cmcs)
            crea_share = creature_count / len(nonland_cmcs)
            if sweeper_cmcs or len(counter_cmcs) >= 2 or crea_share < 0.25:
                cell["archetype_votes"]["control"] += 1
            elif avg_cmc <= 2.45 and crea_share >= 0.45:
                cell["archetype_votes"]["aggro"] += 1
            else:
                cell["archetype_votes"]["midrange"] += 1

    formats_out: dict[str, dict[str, Any]] = {}
    for (fmt, color_str), cell in sorted(cells.items()):
        n = int(cell["games"])
        cset = {c for c in color_str if c in WUBRG_ORDER}
        p_inst = {
            mb: _beta_posterior(
                int(cell["instant_removal"][mb]),
                n,
                _color_pie_prior_removal(cset, mb),
                strength=prior_strength,
            )
            for mb in MANA_BUCKETS
        }
        p_sweep = {
            tb: _beta_posterior(
                int(cell["sweeper"][tb]),
                n,
                _color_pie_prior_sweeper(cset, tb),
                strength=prior_strength,
            )
            for tb in TURN_BUCKETS
        }
        p_counter = {
            mb: _beta_posterior(
                int(cell["counterspell"][mb]),
                n,
                _color_pie_prior_counterspell(cset, mb),
                strength=prior_strength,
            )
            for mb in MANA_BUCKETS
        }
        p_trick = {
            mb: _beta_posterior(
                int(cell["combat_trick"][mb]),
                n,
                _color_pie_prior_trick(cset, mb),
                strength=prior_strength,
            )
            for mb in MANA_BUCKETS
        }
        top_sigs = [
            {
                "card_name": name,
                "games_seen": int(cnt),
                "inclusion_rate": round(cnt / n, 4),
            }
            for name, cnt in cell["card_games"].most_common(top_k_signatures)
        ]
        top_arch = cell["archetype_votes"].most_common(1)[0][0] if cell["archetype_votes"] else "midrange"

        formats_out.setdefault(fmt, {})[color_str] = {
            "games": n,
            "dominant_archetype": top_arch,
            "archetype_mix": {
                k: round(v / sum(cell["archetype_votes"].values()), 4)
                for k, v in cell["archetype_votes"].items()
            }
            if cell["archetype_votes"]
            else {},
            "p_instant_removal_by_open_mana": p_inst,
            "p_sweeper_by_turn": p_sweep,
            "p_counterspell_by_open_mana": p_counter,
            "p_combat_trick_by_open_mana": p_trick,
            "top_signatures": top_sigs,
        }

    table = {
        "schema_version": META_RANGES_SCHEMA_VERSION,
        "generated_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "prior_strength": prior_strength,
        "total_games_analyzed": seen_games,
        "formats": formats_out,
    }
    assert_no_pii(table)
    return table


class MetaRangeTable:
    """Zero-latency (<0.05ms) O(1) lookup adapter for ``AdversarialPosture``."""

    def __init__(self, payload: dict[str, Any]):
        self.payload = payload
        self.formats: dict[str, dict[str, dict[str, Any]]] = dict(payload.get("formats") or {})

    @classmethod
    def load(cls, path: str | Path) -> MetaRangeTable:
        return cls(json.loads(Path(path).read_text(encoding="utf-8")))

    def lookup(
        self,
        format_name: str,
        open_colors: set[str] | tuple[str, ...] | list[str] | str,
        *,
        open_mana: int,
        turn: int,
    ) -> dict[str, Any]:
        """Return Bayesian threat probabilities & ``AdversarialPosture`` risk hints in O(1)."""
        if isinstance(open_colors, str):
            cset = {c for c in open_colors.upper() if c in WUBRG_ORDER}
        else:
            cset = {str(c).upper()[:1] for c in open_colors if str(c).upper()[:1] in WUBRG_ORDER}
        color_key = canonical_color_pair(cset)
        mb = _mana_to_bucket(max(0, int(open_mana)))
        tb = _turn_to_bucket(max(1, int(turn)))

        fmt_map = self.formats.get(format_name)
        if not fmt_map:
            # Case-insensitive format match
            low_fmt = str(format_name or "").lower()
            for k, v in self.formats.items():
                if k.lower() == low_fmt:
                    fmt_map = v
                    break

        entry = fmt_map.get(color_key) if fmt_map else None
        source = "exact"

        if entry is None and fmt_map and cset:
            # Superset / overlap weighted pool within same format.
            matching = [
                cell
                for ck, cell in fmt_map.items()
                if cset.issubset(set(ck)) and int(cell.get("games", 0)) > 0
            ]
            if matching:
                total_w = sum(int(c["games"]) for c in matching)
                p_inst = (
                    sum(int(c["games"]) * float(c["p_instant_removal_by_open_mana"][mb]) for c in matching)
                    / total_w
                )
                p_sweep = sum(int(c["games"]) * float(c["p_sweeper_by_turn"][tb]) for c in matching) / total_w
                p_cnt = (
                    sum(int(c["games"]) * float(c["p_counterspell_by_open_mana"][mb]) for c in matching)
                    / total_w
                )
                p_tr = (
                    sum(int(c["games"]) * float(c["p_combat_trick_by_open_mana"][mb]) for c in matching)
                    / total_w
                )
                return self._format_result(
                    p_inst=p_inst,
                    p_sweep=p_sweep,
                    p_counter=p_cnt,
                    p_trick=p_tr,
                    games=total_w,
                    source="format_superset_pool",
                    color_key=color_key,
                    top_signatures=matching[0].get("top_signatures") or [],
                    open_mana=open_mana,
                )

        if entry is None:
            # Pure color-pie Bayesian prior fallback when unseen in corpus.
            return self._format_result(
                p_inst=_color_pie_prior_removal(cset, mb),
                p_sweep=_color_pie_prior_sweeper(cset, tb),
                p_counter=_color_pie_prior_counterspell(cset, mb),
                p_trick=_color_pie_prior_trick(cset, mb),
                games=0,
                source="color_pie_prior",
                color_key=color_key,
                top_signatures=[],
                open_mana=open_mana,
            )

        return self._format_result(
            p_inst=float(entry["p_instant_removal_by_open_mana"][mb]),
            p_sweep=float(entry["p_sweeper_by_turn"][tb]),
            p_counter=float(entry["p_counterspell_by_open_mana"][mb]),
            p_trick=float(entry["p_combat_trick_by_open_mana"][mb]),
            games=int(entry["games"]),
            source=source,
            color_key=color_key,
            top_signatures=list(entry.get("top_signatures") or [])[:5],
            open_mana=open_mana,
        )

    @staticmethod
    def _format_result(
        *,
        p_inst: float,
        p_sweep: float,
        p_counter: float,
        p_trick: float,
        games: int,
        source: str,
        color_key: str,
        top_signatures: list[dict[str, Any]],
        open_mana: int,
    ) -> dict[str, Any]:
        if open_mana <= 0:
            p_inst = 0.0
            p_counter = 0.0
            p_trick = 0.0
        max_interaction = max(p_inst, p_counter, p_trick)
        sweeper_hint = "high" if p_sweep >= 0.30 else ("moderate" if p_sweep >= 0.16 else "none")
        interaction_hint = (
            "high"
            if max_interaction >= 0.35
            else ("moderate" if max_interaction >= 0.18 else ("low" if max_interaction >= 0.08 else "none"))
        )
        return {
            "colors": color_key,
            "sample_games": games,
            "source": source,
            "p_instant_removal": round(p_inst, 4),
            "p_sweeper": round(p_sweep, 4),
            "p_counterspell": round(p_counter, 4),
            "p_combat_trick": round(p_trick, 4),
            "sweeper_risk_hint": sweeper_hint,
            "interaction_risk_hint": interaction_hint,
            "top_signatures": top_signatures,
        }


def build_from_directory(
    bundles_dir: str | Path,
    *,
    output_path: str | Path | None = None,
    top_k_signatures: int = 8,
    prior_strength: float = _PRIOR_STRENGTH,
    max_bundles: int | None = None,
) -> dict[str, Any]:
    """Load bundles from *bundles_dir*, build ``meta_ranges_v1.json``, and optionally write JSON."""
    paths = iter_bundle_paths(bundles_dir)
    if max_bundles is not None and max_bundles > 0:
        paths = paths[:max_bundles]
    loaded: list[tuple[str, dict[str, Any]]] = []
    for p in paths:
        b = load_bundle(p, expand_snapshots=True)
        if b is not None:
            loaded.append((bundle_match_id(b, p), b))
    table = build_meta_ranges(
        loaded,
        top_k_signatures=top_k_signatures,
        prior_strength=prior_strength,
    )
    if output_path is not None:
        out = Path(output_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(table, indent=2, sort_keys=True), encoding="utf-8")
    return table


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build crowdsourced Bayesian opponent-range lookup table.")
    parser.add_argument("--bundles", type=Path, default=DEFAULT_BUNDLES_DIR, help="Match bundles directory")
    parser.add_argument("--out", type=Path, required=True, help="Output JSON path (e.g. meta_ranges_v1.json)")
    parser.add_argument("--top-k", type=int, default=8, help="Top signature cards per (format, colors)")
    parser.add_argument(
        "--prior-strength", type=float, default=_PRIOR_STRENGTH, help="Beta prior pseudo-count"
    )
    parser.add_argument("--max-bundles", type=int, default=None, help="Optional cap on bundles read")
    args = parser.parse_args(argv)

    table = build_from_directory(
        args.bundles,
        output_path=args.out,
        top_k_signatures=args.top_k,
        prior_strength=args.prior_strength,
        max_bundles=args.max_bundles,
    )
    summary = {
        "schema_version": table["schema_version"],
        "total_games_analyzed": table["total_games_analyzed"],
        "formats": {fmt: len(colors) for fmt, colors in table["formats"].items()},
        "output_path": str(args.out),
    }
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
