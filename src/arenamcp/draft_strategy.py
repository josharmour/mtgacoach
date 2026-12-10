"""Expert set and cube draft strategies grounded in format performance data.

Pure-Python, zero-network strategy loader and prompt formatter. Strategies are
stored as structured JSON files (bundled under ``resources/draft_strategies/``
with optional per-user overrides in ``~/.arenamcp/cache/draft_strategies/``)
and formatted into compact, budget-bounded context blocks for ``draft.pick``
and ``draft.build`` calls.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

USER_STRATEGIES_DIR = Path.home() / ".arenamcp" / "cache" / "draft_strategies"
BUNDLED_STRATEGIES_DIR = Path(__file__).resolve().parent / "resources" / "draft_strategies"
SCHEMA_VERSION = 1

__all__ = [
    "USER_STRATEGIES_DIR",
    "BUNDLED_STRATEGIES_DIR",
    "SCHEMA_VERSION",
    "DraftStrategy",
    "strategy_keys_for_event",
    "load_draft_strategy",
]

_WUBRG = ("W", "U", "B", "R", "G")
_WUBRG_SET = frozenset(_WUBRG)
_KEY_SANITIZE_RE = re.compile(r"[^A-Za-z0-9_-]+")
_ALCHEMY_SET_RE = re.compile(r"^Y\d{2}([A-Z][A-Z0-9]{2,3})$")
_EVENT_SET_TOKEN_RE = re.compile(r"^(?:Y\d{2})?[A-Z][A-Z0-9]{2}$")
_NON_SET_TOKENS = frozenset(
    {
        "BO1",
        "BO3",
        "NEW",
        "PRO",
        "MTG",
        "DEV",
        "EXP",
        "BOT",
        "TOP",
        "ALL",
        "STD",
        "HIS",
        "TIM",
        "PIO",
        "MOD",
        "ALC",
        "MIX",
    }
)
_COLOR_WORD_MAP = {
    "white": "W",
    "blue": "U",
    "black": "B",
    "red": "R",
    "green": "G",
    "azorius": "WU",
    "orzhov": "WB",
    "boros": "WR",
    "selesnya": "WG",
    "dimir": "UB",
    "izzet": "UR",
    "simic": "UG",
    "rakdos": "BR",
    "golgari": "BG",
    "gruul": "RG",
    "esper": "WUB",
    "jeskai": "WUR",
    "bant": "WUG",
    "mardu": "WBR",
    "abzan": "WBG",
    "naya": "WRG",
    "grixis": "UBR",
    "sultai": "UBG",
    "temur": "URG",
    "jund": "BRG",
}


def _sanitize_key(raw: str) -> str:
    """Return a safe filename stem containing only ``[A-Za-z0-9_-]``."""
    cleaned = _KEY_SANITIZE_RE.sub("_", str(raw or "").strip())
    return cleaned.strip("_-")


def _norm_card_name(name: object) -> str:
    """Normalize a card name for case- and punctuation-tolerant matching."""
    text = str(name or "").strip().replace("\u2019", "'").replace("\u2018", "'")
    text = re.sub(r"\s+", " ", text)
    return text.casefold()


def _card_match_keys(name: object) -> set[str]:
    """Return normalized match keys (full name plus front face for DFC/split cards)."""
    full = _norm_card_name(name)
    if not full:
        return set()
    keys = {full}
    if " // " in full:
        front = full.split(" // ", 1)[0].strip()
        if front:
            keys.add(front)
    return keys


def _index_card_names(names: Iterable[str]) -> dict[str, str]:
    """Map normalized card match keys to their first display name."""
    index: dict[str, str] = {}
    for raw in names:
        display = str(raw or "").strip()
        if not display:
            continue
        for k in _card_match_keys(display):
            index.setdefault(k, display)
    return index


def _matches_index(card_name: object, index: Mapping[str, str]) -> str | None:
    """Return matched display name if ``card_name`` is present in ``index``."""
    for k in _card_match_keys(card_name):
        if k in index:
            return index[k]
    return None


def _normalize_colors(colors: str) -> str:
    """Normalize a color or guild string to canonical WUBRG order (e.g. ``'RB'`` -> ``'BR'``)."""
    raw = str(colors or "").strip()
    if not raw:
        return ""
    lower = raw.lower()
    if lower in _COLOR_WORD_MAP:
        return _COLOR_WORD_MAP[lower]
    stripped = re.sub(r"[\s/+,&-]+", "", raw).upper()
    if stripped and all(ch in _WUBRG_SET for ch in stripped):
        present = set(stripped)
        return "".join(c for c in _WUBRG if c in present)
    return ""


def _pairs_within(colors: str) -> list[str]:
    """Return canonical two-color pairs contained in a normalized color string."""
    chars = [c for c in _WUBRG if c in colors]
    pairs: list[str] = []
    for i, c1 in enumerate(chars):
        for c2 in chars[i + 1 :]:
            pairs.append(f"{c1}{c2}")
    return pairs


def _pack_phase(pack_number: int, pick_number: int) -> tuple[str, str]:
    """Map ``(pack_number, pick_number)`` to ``(navigation_key, human_label)``."""
    if pack_number <= 1:
        if pick_number <= 4:
            return "p1_early", "P1P1-4"
        if pick_number <= 8:
            return "p1_mid", "P1P5-8"
        return "p1_late", "P1P9+"
    if pack_number == 2:
        return "pack_2", "Pack 2"
    return "pack_3", "Pack 3"


def _fmt_metric(entry: Mapping[str, Any]) -> str:
    """Format win rate / ALSA metadata cleanly without inventing missing stats."""
    parts: list[str] = []
    gih = entry.get("gih_wr_pct")
    gwr = entry.get("game_wr_pct")
    alsa = entry.get("alsa")
    if isinstance(gih, (int, float)) and not isinstance(gih, bool):
        parts.append(f"{gih:.1f}% GIH")
    elif isinstance(gwr, (int, float)) and not isinstance(gwr, bool):
        parts.append(f"{gwr:.1f}% GWR")
    if isinstance(alsa, (int, float)) and not isinstance(alsa, bool):
        parts.append(f"ALSA {alsa:.1f}")
    return ", ".join(parts)


def _assemble_within_budget(
    sections: list[tuple[str | None, list[tuple[int, str]]]],
    max_chars: int,
) -> str:
    """Assemble prioritized sections into a single string strictly ``<= max_chars``.

    Each section is ``(heading, items)`` where ``items`` are ``(priority, line)``
    pairs (lower priority number = kept first). Sections retain their natural
    display order, a ``heading`` is only emitted when at least one item in its
    section fits, and indented detail lines (starting with ``"  "``) are only
    emitted when a non-indented parent item in the same section was admitted.
    """
    if max_chars <= 0:
        return ""

    # Track (disp_idx, sec_idx, priority, is_heading, is_detail, text)
    entries: list[tuple[int, int, int, bool, bool, str]] = []
    heading_by_sec: dict[int, tuple[int, str]] = {}
    for sec_idx, (heading, items) in enumerate(sections):
        clean_items = [(prio, str(line).rstrip()) for prio, line in items if str(line).rstrip()]
        if not clean_items:
            continue
        if heading:
            h_text = str(heading).rstrip()
            if h_text:
                h_idx = len(entries)
                entries.append((h_idx, sec_idx, -1, True, False, h_text))
                heading_by_sec[sec_idx] = (h_idx, h_text)
        for prio, text in clean_items:
            entries.append((len(entries), sec_idx, prio, False, text.startswith("  "), text))

    if not entries:
        return ""

    full = "\n".join(e[5] for e in entries)
    if len(full) <= max_chars:
        return full

    chosen: dict[int, str] = {}
    sec_has_parent: set[int] = set()
    used = 0

    for disp_idx, sec_idx, _prio, is_heading, is_detail, text in sorted(entries, key=lambda x: (x[2], x[0])):
        if is_heading:
            continue
        if is_detail and sec_idx not in sec_has_parent:
            continue

        pending: list[tuple[int, str]] = []
        if sec_idx in heading_by_sec and heading_by_sec[sec_idx][0] not in chosen:
            pending.append(heading_by_sec[sec_idx])
        pending.append((disp_idx, text))

        added_chars = sum(len(item[1]) for item in pending)
        added_seps = len(pending) - (0 if chosen else 1)
        if used + added_chars + added_seps <= max_chars:
            for idx, line_text in pending:
                chosen[idx] = line_text
            used += added_chars + added_seps
            if not is_detail:
                sec_has_parent.add(sec_idx)

    if not chosen:
        non_headings = [e for e in entries if not e[3]]
        first_line = min(non_headings or entries, key=lambda x: (x[2], x[0]))[5]
        if max_chars <= 3:
            return first_line[:max_chars]
        return first_line[: max_chars - 3].rstrip() + "..."

    result = "\n".join(chosen[idx] for idx in sorted(chosen))
    if len(result) > max_chars:
        if max_chars <= 3:
            return result[:max_chars]
        return result[: max_chars - 3].rstrip() + "..."
    return result


def strategy_keys_for_event(event_name: str = "", set_code: str = "") -> list[str]:
    """Return prioritized strategy lookup keys for an Arena draft event and/or set code.

    Examples:
        - ``("PremierDraft_TRK", "TRK")`` -> ``["PremierDraft_TRK", "TRK"]``
        - ``("PremierDraft_Y26TRK", "Y26TRK")`` -> ``["PremierDraft_Y26TRK", "Y26TRK", "TRK"]``
        - ``("CubeDraft_Powered_20261215", "")`` -> ``["CubeDraft_Powered_20261215", "CUBE_POWERED", "CUBE_ARENA"]``
    """
    keys: list[str] = []

    def _add(key: str) -> None:
        if key and key not in keys:
            keys.append(key)

    ev_raw = str(event_name or "").strip()
    sc_raw = str(set_code or "").strip()

    ev_key = _sanitize_key(ev_raw)
    if ev_key:
        _add(ev_key)

    ev_lower = ev_raw.lower()
    sc_lower = sc_raw.lower()
    is_cube = "cube" in ev_lower or "cube" in sc_lower
    if is_cube:
        combined = f"{ev_lower} {sc_lower}"
        if "powered" in combined or "vintage" in combined:
            _add("CUBE_POWERED")
        elif "chromatic" in combined:
            _add("CUBE_CHROMATIC")
        elif "tinkerer" in combined:
            _add("CUBE_TINKERER")
        _add("CUBE_ARENA")

    def _add_set_code(raw_code: str) -> None:
        code = _sanitize_key(raw_code).upper()
        if not code:
            return
        _add(code)
        m = _ALCHEMY_SET_RE.match(code)
        if m:
            _add(m.group(1))

    if sc_raw and "cube" not in sc_lower:
        _add_set_code(sc_raw)

    # Also infer set code token from event_name (e.g. PremierDraft_TRK_20261208 or PremierDraft_Y26TRK).
    if ev_raw and not is_cube:
        for token in re.split(r"[^A-Za-z0-9]+", ev_raw):
            upper = token.upper()
            if not upper or upper in _NON_SET_TOKENS:
                continue
            if _EVENT_SET_TOKEN_RE.match(upper):
                _add_set_code(upper)

    return keys


@dataclass(frozen=True)
class DraftStrategy:
    """Loaded expert draft strategy for a Magic set or Cube."""

    key: str
    name: str
    kind: str
    author_model: str
    schema_version: int
    data: dict[str, Any]
    source: str

    def summary_line(self) -> str:
        """Return a concise single-line log/UI summary."""
        return f"Loaded expert draft strategy: {self.name} [{self.source}]"

    def _archetype_map(self) -> dict[str, dict[str, Any]]:
        raw = self.data.get("archetypes")
        if not isinstance(raw, Mapping):
            return {}
        out: dict[str, dict[str, Any]] = {}
        for k, v in raw.items():
            if isinstance(v, Mapping):
                norm = _normalize_colors(str(k)) or str(k).upper()
                out[norm] = dict(v)
        return out

    def _color_ranking_map(self) -> dict[str, dict[str, Any]]:
        raw = self.data.get("color_rankings")
        if not isinstance(raw, list):
            return {}
        out: dict[str, dict[str, Any]] = {}
        for item in raw:
            if isinstance(item, Mapping):
                col = _normalize_colors(str(item.get("color") or ""))
                if col:
                    out[col] = dict(item)
        return out

    def _format_color_tier_summary(self) -> str:
        raw = self.data.get("color_rankings")
        if not isinstance(raw, list) or not raw:
            return ""
        by_tier: dict[int, list[str]] = {}
        for item in raw:
            if not isinstance(item, Mapping):
                continue
            col = str(item.get("color") or "").strip().upper()
            tier = item.get("tier")
            if col and isinstance(tier, int) and not isinstance(tier, bool):
                by_tier.setdefault(tier, []).append(col)
        if not by_tier:
            return ""
        parts = [f"T{t}: {'/'.join(cols)}" for t, cols in sorted(by_tier.items())]
        return f"Color tiers: {' | '.join(parts)}"

    def _format_archetype_lines(self, pair: str, arch: Mapping[str, Any], *, detailed: bool) -> list[str]:
        name = str(arch.get("name") or pair).strip()
        tier = arch.get("tier")
        wr = arch.get("win_rate_pct")
        meta_parts: list[str] = []
        if isinstance(tier, int) and not isinstance(tier, bool):
            meta_parts.append(f"T{tier}")
        if isinstance(wr, (int, float)) and not isinstance(wr, bool):
            meta_parts.append(f"{wr:.1f}% WR")
        meta = f" ({', '.join(meta_parts)})" if meta_parts else ""
        plan = str(arch.get("plan") or "").strip()
        lines = [f"- {pair} {name}{meta}: {plan}" if plan else f"- {pair} {name}{meta}"]
        if not detailed:
            commons = [str(c).strip() for c in (arch.get("key_commons") or ()) if str(c).strip()]
            if commons:
                lines.append(f"  Key commons: {', '.join(commons[:4])}")
            return lines

        curve = str(arch.get("curve_notes") or "").strip()
        if curve:
            lines.append(f"  Curve: {curve}")
        for label, field, limit in (
            ("Payoffs", "key_payoffs", 5),
            ("Enablers", "key_enablers", 5),
            ("Key commons", "key_commons", 5),
            ("Avoid", "avoid", 4),
        ):
            items = [str(c).strip() for c in (arch.get(field) or ()) if str(c).strip()]
            if items:
                lines.append(f"  {label}: {', '.join(items[:limit])}")
        return lines

    def _lane_lines(self, lane_colors: str, *, for_deck_build: bool = False) -> list[str]:
        norm = _normalize_colors(lane_colors)
        archetypes = self._archetype_map()
        color_ranks = self._color_ranking_map()
        lines: list[str] = []

        if len(norm) == 2 and norm in archetypes:
            lines.append(f"ACTIVE LANE ({norm}):")
            lines.extend(self._format_archetype_lines(norm, archetypes[norm], detailed=True))
            return lines

        if len(norm) == 1:
            if norm in color_ranks:
                cr = color_ranks[norm]
                tier = cr.get("tier")
                summary = str(cr.get("summary") or "").strip()
                t_str = f" (T{tier})" if isinstance(tier, int) else ""
                lines.append(f"LEANING {norm}{t_str}: {summary}")
                top_c = [str(c).strip() for c in (cr.get("top_commons") or ()) if str(c).strip()]
                top_u = [str(c).strip() for c in (cr.get("top_uncommons") or ()) if str(c).strip()]
                if top_c:
                    lines.append(f"  Top {norm} commons: {', '.join(top_c[:5])}")
                if top_u and not for_deck_build:
                    lines.append(f"  Top {norm} uncommons: {', '.join(top_u[:4])}")
            matching_pairs = [
                (pair, arch) for pair, arch in archetypes.items() if len(pair) == 2 and norm in pair
            ]
            matching_pairs.sort(
                key=lambda item: (
                    item[1].get("tier") if isinstance(item[1].get("tier"), int) else 9,
                    -(
                        float(item[1]["win_rate_pct"])
                        if isinstance(item[1].get("win_rate_pct"), (int, float))
                        else 0.0
                    ),
                )
            )
            for pair, arch in matching_pairs[:3]:
                lines.extend(self._format_archetype_lines(pair, arch, detailed=False))
            return lines

        if len(norm) >= 3:
            sub_pairs = [p for p in _pairs_within(norm) if p in archetypes]
            sub_pairs.sort(
                key=lambda p: (
                    archetypes[p].get("tier") if isinstance(archetypes[p].get("tier"), int) else 9,
                    -(
                        float(archetypes[p]["win_rate_pct"])
                        if isinstance(archetypes[p].get("win_rate_pct"), (int, float))
                        else 0.0
                    ),
                )
            )
            if sub_pairs:
                lines.append(f"MULTICOLOR LANE ({norm}):")
                for pair in sub_pairs[:2]:
                    lines.extend(self._format_archetype_lines(pair, archetypes[pair], detailed=True))
                return lines

        # Open / unspecified lane: show top Tier-1 archetypes and explicit avoid tier.
        ranked = sorted(
            archetypes.items(),
            key=lambda item: (
                item[1].get("tier") if isinstance(item[1].get("tier"), int) else 9,
                -(
                    float(item[1]["win_rate_pct"])
                    if isinstance(item[1].get("win_rate_pct"), (int, float))
                    else 0.0
                ),
            ),
        )
        tier_1 = [(p, a) for p, a in ranked if a.get("tier") == 1] or ranked[:3]
        if tier_1:
            lines.append("TOP LANES:")
            for pair, arch in tier_1[:4]:
                lines.extend(self._format_archetype_lines(pair, arch, detailed=False))
        worst = [
            (p, a)
            for p, a in ranked
            if (isinstance(a.get("tier"), int) and a["tier"] >= 4)
            or (isinstance(a.get("win_rate_pct"), (int, float)) and float(a["win_rate_pct"]) < 51.5)
        ]
        if worst:
            avoid_desc = []
            for p, a in worst[:2]:
                wr = a.get("win_rate_pct")
                wr_s = f" ({wr:.1f}%)" if isinstance(wr, (int, float)) else ""
                avoid_desc.append(f"{p} {a.get('name', p)}{wr_s}")
            lines.append(f"Weak/avoid lanes unless bomb-driven: {', '.join(avoid_desc)}")
        return lines

    def _pick_card_callouts(
        self,
        pack_names: Iterable[str],
        pool_names: Iterable[str],
        lane_colors: str,
    ) -> tuple[list[str], list[str]]:
        """Build ``(urgent_callouts, secondary_callouts)`` strictly for cards in pack or pool."""
        pack_idx = _index_card_names(pack_names)
        pool_idx = _index_card_names(pool_names)
        if not pack_idx and not pool_idx:
            return [], []

        urgent: list[str] = []
        secondary: list[str] = []
        flagged_pack_cards: set[str] = set()

        # 1. Bombs & pivots in pack (urgent) and pool (secondary anchor).
        for entry in self.data.get("bombs_and_pivots") or ():
            if not isinstance(entry, Mapping):
                continue
            card = str(entry.get("card") or "").strip()
            if not card:
                continue
            metric = _fmt_metric(entry)
            m_tag = f" ({metric})" if metric else ""
            note = str(entry.get("note") or "").strip()
            if _matches_index(card, pack_idx):
                flagged_pack_cards.add(_norm_card_name(card))
                urgent.append(f"- [BOMB IN PACK] {card}{m_tag}: {note}")
            elif _matches_index(card, pool_idx):
                secondary.append(f"- [POOL BOMB] {card}{m_tag}: build around this anchor.")

        # 2. Traps in pack (urgent overdraft warning).
        for entry in self.data.get("traps") or ():
            if not isinstance(entry, Mapping):
                continue
            card = str(entry.get("card") or "").strip()
            if not card:
                continue
            if _matches_index(card, pack_idx):
                flagged_pack_cards.add(_norm_card_name(card))
                metric = _fmt_metric(entry)
                m_tag = f" ({metric})" if metric else ""
                why = str(entry.get("why") or "").strip()
                urgent.append(f"- [TRAP IN PACK] {card}{m_tag}: {why}")

        # 3. Synergy packages — require at least one payoff present (no enabler-only noise).
        for pkg in self.data.get("synergy_packages") or ():
            if not isinstance(pkg, Mapping):
                continue
            pkg_name = str(pkg.get("name") or "Synergy").strip()
            payoffs = [str(c).strip() for c in (pkg.get("payoffs") or ()) if str(c).strip()]
            enablers = [str(c).strip() for c in (pkg.get("enablers") or ()) if str(c).strip()]
            min_enablers = pkg.get("min_enablers")
            rule = str(pkg.get("rule") or "").strip()

            pack_payoffs = [c for c in payoffs if _matches_index(c, pack_idx)]
            pack_enablers = [c for c in enablers if _matches_index(c, pack_idx)]
            pool_payoffs = [c for c in payoffs if _matches_index(c, pool_idx)]
            pool_enablers = [c for c in enablers if _matches_index(c, pool_idx)]

            if not pack_payoffs and not pool_payoffs:
                continue

            req_s = f" (target >={min_enablers} enablers)" if isinstance(min_enablers, int) else ""

            if (pack_payoffs and pool_enablers) or (pack_enablers and pool_payoffs):
                pack_hits = list(dict.fromkeys(pack_payoffs + pack_enablers))
                pool_hits = list(dict.fromkeys(pool_payoffs + pool_enablers))
                urgent.append(
                    f"- [SYNERGY PAIR-UP: {pkg_name}] Pack {', '.join(pack_hits)} completes "
                    f"pool {', '.join(pool_hits)}{req_s}: {rule}"
                )
            elif pack_payoffs and pool_payoffs:
                secondary.append(
                    f"- [SYNERGY STACK: {pkg_name}] Pack {', '.join(pack_payoffs)} joins "
                    f"pool {', '.join(pool_payoffs)}{req_s}: {rule}"
                )
            elif pack_payoffs:
                sample_enablers = ", ".join(enablers[:3])
                en_note = f" (needs e.g. {sample_enablers})" if sample_enablers else ""
                secondary.append(
                    f"- [SYNERGY PAYOFF: {pkg_name}] Pack {', '.join(pack_payoffs)}{req_s}{en_note}: {rule}"
                )
            elif pool_payoffs and pool_enablers:
                secondary.append(
                    f"- [POOL ENGINE: {pkg_name}] Pool pairs {', '.join(pool_payoffs[:2])} "
                    f"with {', '.join(pool_enablers[:3])}{req_s}."
                )

        # 4. Underdrafted gems in pack.
        for entry in self.data.get("underdrafted_gems") or ():
            if not isinstance(entry, Mapping):
                continue
            card = str(entry.get("card") or "").strip()
            if not card:
                continue
            if _matches_index(card, pack_idx):
                flagged_pack_cards.add(_norm_card_name(card))
                metric = _fmt_metric(entry)
                m_tag = f" ({metric})" if metric else ""
                why = str(entry.get("why") or "").strip()
                secondary.append(f"- [UNDERDRAFTED GEM] {card}{m_tag}: {why}")

        # 5. Open-lane signal cards in pack (exclude Tier 4+ avoid lanes) & lane avoid warnings.
        archetypes = self._archetype_map()
        signal_map: dict[str, list[str]] = {}
        for pair, arch in archetypes.items():
            tier = arch.get("tier")
            if isinstance(tier, int) and tier >= 4:
                continue
            t_tag = f"T{tier}" if isinstance(tier, int) else ""
            for sig in arch.get("signal_cards") or ():
                sig_name = str(sig).strip()
                if sig_name and _matches_index(sig_name, pack_idx):
                    label = f"{pair} {t_tag}".strip()
                    signal_map.setdefault(sig_name, []).append(label)
        for sig_name, lanes in signal_map.items():
            secondary.append(f"- [LANE SIGNAL] {sig_name} signals open {', '.join(lanes)}")

        norm_lane = _normalize_colors(lane_colors)
        if len(norm_lane) == 2 and norm_lane in archetypes:
            for avoid_card in archetypes[norm_lane].get("avoid") or ():
                av = str(avoid_card).strip()
                if av and _matches_index(av, pack_idx) and _norm_card_name(av) not in flagged_pack_cards:
                    urgent.append(f"- [AVOID IN {norm_lane}] {av}: underperforms in this lane.")

        return urgent, secondary

    def _lane_section(
        self,
        lane_colors: str,
        *,
        for_deck_build: bool = False,
        primary_prio: int = 2,
        detail_prio: int = 4,
    ) -> tuple[str | None, list[tuple[int, str]]]:
        """Build ``(heading, [(prio, line), ...])`` for the active or top lanes."""
        raw = self._lane_lines(lane_colors, for_deck_build=for_deck_build)
        if not raw:
            return None, []
        heading: str | None = None
        body = raw
        if len(raw) >= 2 and raw[0].endswith(":"):
            heading = raw[0]
            body = raw[1:]
        items: list[tuple[int, str]] = []
        for idx, line in enumerate(body):
            is_detail = line.startswith("  ")
            prio = detail_prio if is_detail else (primary_prio if idx == 0 else primary_prio + 1)
            items.append((prio, line))
        return heading, items

    def format_pick_context(
        self,
        *,
        pack_number: int = 1,
        pick_number: int = 1,
        lane_colors: str = "",
        pack_names: Iterable[str] = (),
        pool_names: Iterable[str] = (),
        max_chars: int = 2600,
    ) -> str:
        """Render a compact, budget-bounded strategy section for ``draft.pick``."""
        thesis = self.data.get("format_thesis") if isinstance(self.data.get("format_thesis"), Mapping) else {}
        nav = (
            self.data.get("pack_navigation") if isinstance(self.data.get("pack_navigation"), Mapping) else {}
        )

        speed = str(thesis.get("speed") or "").strip()
        overview = str(thesis.get("overview") or "").strip()
        header_items: list[tuple[int, str]] = []
        if overview:
            speed_prefix = f"[{speed}] " if speed else ""
            header_items.append((0, f"Thesis: {speed_prefix}{overview}"))
        else:
            header_items.append((0, f"Strategy key: {self.key}"))

        phase_key, phase_label = _pack_phase(pack_number, pick_number)
        phase_text = str(nav.get(phase_key) or "").strip()
        phase_items = [(2, f"Phase ({phase_label}): {phase_text}")] if phase_text else []

        urgent_callouts, secondary_callouts = self._pick_card_callouts(pack_names, pool_names, lane_colors)
        callout_items = [(1, c) for c in urgent_callouts] + [(3, c) for c in secondary_callouts]

        tier_summary = self._format_color_tier_summary()
        tier_items = [(2, tier_summary)] if tier_summary else []
        lane_heading, lane_items = self._lane_section(
            lane_colors, for_deck_build=False, primary_prio=2, detail_prio=4
        )

        principle_items: list[tuple[int, str]] = []
        raw_principles = thesis.get("core_principles")
        if isinstance(raw_principles, list):
            for rule in raw_principles[:4]:
                text = str(rule).strip()
                if text:
                    principle_items.append((4, f"- Rule: {text}"))

        mana_items: list[tuple[int, str]] = []
        mana_text = str(thesis.get("mana_and_splashing") or "").strip()
        if mana_text:
            mana_items.append((5, f"Mana/splashing: {mana_text}"))
        curve_text = str(thesis.get("curve_and_mulligans") or "").strip()
        if curve_text:
            mana_items.append((5, f"Curve: {curve_text}"))

        sections: list[tuple[str | None, list[tuple[int, str]]]] = [
            (f"EXPERT DRAFT STRATEGY ({self.name}):", header_items),
            (None, phase_items),
            ("PACK & POOL CALLOUTS:", callout_items),
            (None, tier_items),
            (lane_heading, lane_items),
            (None, principle_items),
            (None, mana_items),
        ]
        return _assemble_within_budget(sections, max_chars)

    def format_deck_build_context(
        self,
        *,
        pool_names: Iterable[str] = (),
        colors: str = "",
        max_chars: int = 2200,
    ) -> str:
        """Render compact 40-card deck-building guidance for ``draft.build``."""
        thesis = self.data.get("format_thesis") if isinstance(self.data.get("format_thesis"), Mapping) else {}
        db = self.data.get("deck_building") if isinstance(self.data.get("deck_building"), Mapping) else {}
        notes = self.data.get("in_game_notes") if isinstance(self.data.get("in_game_notes"), Mapping) else {}

        land_items: list[tuple[int, str]] = []
        default_lands = db.get("default_lands")
        min_creatures = db.get("min_creatures")
        min_two_drops = db.get("min_two_drops")
        target_parts: list[str] = []
        if isinstance(default_lands, int):
            target_parts.append(f"Default {default_lands} lands")
        if isinstance(min_creatures, int):
            target_parts.append(f">={min_creatures} creatures")
        if isinstance(min_two_drops, int):
            target_parts.append(f">={min_two_drops} two-drops")
        if target_parts:
            land_items.append((0, f"Targets: {', '.join(target_parts)}."))
        else:
            land_items.append((0, f"Strategy key: {self.key}"))
        for label, field in (("16 lands when", "lands_16_when"), ("18 lands when", "lands_18_when")):
            text = str(db.get(field) or "").strip()
            if text:
                land_items.append((3, f"- {label}: {text}"))
        mana_text = str(thesis.get("mana_and_splashing") or "").strip()
        if mana_text:
            land_items.append((3, f"- Splashing: {mana_text}"))

        pool_idx = _index_card_names(pool_names)
        pool_items: list[tuple[int, str]] = []
        if pool_idx:
            # Build-around bombs in pool
            pool_bombs: list[str] = []
            for entry in self.data.get("bombs_and_pivots") or ():
                if not isinstance(entry, Mapping):
                    continue
                card = str(entry.get("card") or "").strip()
                if card and _matches_index(card, pool_idx):
                    metric = _fmt_metric(entry)
                    pool_bombs.append(f"{card} ({metric})" if metric else card)
            if pool_bombs:
                pool_items.append((1, f"Pool bombs (build around): {', '.join(pool_bombs[:5])}"))

            # Synergy packages present in pool
            for pkg in self.data.get("synergy_packages") or ():
                if not isinstance(pkg, Mapping):
                    continue
                pkg_name = str(pkg.get("name") or "Synergy").strip()
                payoffs = [str(c).strip() for c in (pkg.get("payoffs") or ()) if str(c).strip()]
                enablers = [str(c).strip() for c in (pkg.get("enablers") or ()) if str(c).strip()]
                owned_payoffs = [c for c in payoffs if _matches_index(c, pool_idx)]
                owned_enablers = [c for c in enablers if _matches_index(c, pool_idx)]
                if not owned_payoffs:
                    continue
                min_en = pkg.get("min_enablers")
                status = ""
                if isinstance(min_en, int):
                    state = "SUPPORTED" if len(owned_enablers) >= min_en else "SHORT ENABLERS"
                    status = f" [{state}: {len(owned_enablers)}/{min_en} unique enablers]"
                rule = str(pkg.get("rule") or "").strip()
                parts = [f"payoffs={', '.join(owned_payoffs)}"]
                if owned_enablers:
                    parts.append(f"enablers={', '.join(owned_enablers)}")
                pool_items.append((1, f"- [SYNERGY: {pkg_name}]{status} {'; '.join(parts)}. {rule}"))

            # Trap / cut candidates in pool
            cut_flagged: set[str] = set()
            for entry in self.data.get("traps") or ():
                if not isinstance(entry, Mapping):
                    continue
                card = str(entry.get("card") or "").strip()
                if card and _matches_index(card, pool_idx):
                    cut_flagged.add(_norm_card_name(card))
                    metric = _fmt_metric(entry)
                    m_tag = f" ({metric})" if metric else ""
                    why = str(entry.get("why") or "").strip()
                    pool_items.append((1, f"- [CUT/TRAP] {card}{m_tag}: {why}"))

            norm_colors = _normalize_colors(colors)
            archetypes = self._archetype_map()
            if len(norm_colors) == 2 and norm_colors in archetypes:
                for avoid_card in archetypes[norm_colors].get("avoid") or ():
                    av = str(avoid_card).strip()
                    if av and _matches_index(av, pool_idx) and _norm_card_name(av) not in cut_flagged:
                        cut_flagged.add(_norm_card_name(av))
                        pool_items.append((2, f"- [CUT CANDIDATE] {av}: avoid in {norm_colors}."))

            color_ranks = self._color_ranking_map()
            for c in norm_colors:
                cr = color_ranks.get(c)
                if not cr:
                    continue
                for avoid_card in cr.get("avoid_commons") or ():
                    av = str(avoid_card).strip()
                    if av and _matches_index(av, pool_idx) and _norm_card_name(av) not in cut_flagged:
                        cut_flagged.add(_norm_card_name(av))
                        pool_items.append((2, f"- [WEAK COMMON] {av}: cut if playables allow."))

        lane_heading, lane_items = self._lane_section(
            colors, for_deck_build=True, primary_prio=2, detail_prio=4
        )

        rule_items: list[tuple[int, str]] = []
        raw_rules = db.get("rules")
        if isinstance(raw_rules, list):
            for r in raw_rules[:5]:
                text = str(r).strip()
                if text:
                    rule_items.append((4, f"- Build rule: {text}"))

        mechanics_items: list[tuple[int, str]] = []
        raw_mech = notes.get("key_rules_and_mechanics")
        if isinstance(raw_mech, list):
            for m in raw_mech[:2]:
                text = str(m).strip()
                if text:
                    mechanics_items.append((5, f"- Mechanic: {text}"))

        sections: list[tuple[str | None, list[tuple[int, str]]]] = [
            (f"EXPERT 40-CARD DECK-BUILDING STRATEGY ({self.name}):", land_items),
            (None, pool_items),
            (lane_heading, lane_items),
            (None, rule_items),
            (None, mechanics_items),
        ]
        return _assemble_within_budget(sections, max_chars)

    def format_in_game_context(
        self,
        *,
        pool_names: Iterable[str] = (),
        max_chars: int = 1200,
    ) -> str:
        """Render concise in-match Limited rules, tricks, and matched pool notes.

        Returns ``""`` when neither ``in_game_notes`` nor matched pool notes exist,
        or when ``max_chars <= 0``.
        """
        if max_chars <= 0:
            return ""

        pool_idx = _index_card_names(pool_names)

        # Build per-card regex groups so in-game notes mentioning cards in this
        # deck (including legend short names like "Emrakul" or "Nadu") sort first.
        card_patterns: list[list[re.Pattern[str]]] = []
        seen_card_norms: set[str] = set()
        for raw in pool_names:
            full = _norm_card_name(raw)
            if not full or full in seen_card_norms:
                continue
            seen_card_norms.add(full)
            phrases: list[str] = []
            for key in _card_match_keys(raw):
                if len(key) >= 3 and key not in phrases:
                    phrases.append(key)
                if "," in key:
                    prefix = key.split(",", 1)[0].strip()
                    if len(prefix) >= 4 and prefix not in phrases:
                        phrases.append(prefix)
            if phrases:
                card_patterns.append([re.compile(rf"\b{re.escape(p)}\b") for p in phrases])

        def _note_match_count(note_text: str) -> int:
            if not card_patterns:
                return 0
            norm = _norm_card_name(note_text)
            if not norm:
                return 0
            return sum(1 for group in card_patterns if any(pat.search(norm) for pat in group))

        deck_items: list[tuple[int, str]] = []
        if pool_idx:
            paired_synergy_count = 0
            for pkg in self.data.get("synergy_packages") or ():
                if not isinstance(pkg, Mapping):
                    continue
                pkg_name = str(pkg.get("name") or "Synergy").strip()
                payoffs = [str(c).strip() for c in (pkg.get("payoffs") or ()) if str(c).strip()]
                enablers = [str(c).strip() for c in (pkg.get("enablers") or ()) if str(c).strip()]
                owned_payoffs = [c for c in payoffs if _matches_index(c, pool_idx)]
                if not owned_payoffs:
                    continue
                owned_enablers = [c for c in enablers if _matches_index(c, pool_idx)]
                rule = str(pkg.get("rule") or "").strip()
                if owned_enablers:
                    cards_desc = f"{', '.join(owned_payoffs[:3])} + {', '.join(owned_enablers[:3])}"
                    prio = 0 if paired_synergy_count < 2 else 3
                    paired_synergy_count += 1
                else:
                    cards_desc = ", ".join(owned_payoffs[:3])
                    prio = 3
                line = (
                    f"- [SYNERGY: {pkg_name}] {cards_desc}: {rule}"
                    if rule
                    else f"- [SYNERGY: {pkg_name}] {cards_desc}"
                )
                deck_items.append((prio, line))

            matched_bombs = 0
            for entry in self.data.get("bombs_and_pivots") or ():
                if not isinstance(entry, Mapping):
                    continue
                card = str(entry.get("card") or "").strip()
                if not card or not _matches_index(card, pool_idx):
                    continue
                metric = _fmt_metric(entry)
                m_tag = f" ({metric})" if metric else ""
                note = str(entry.get("note") or "").strip()
                line = f"- [KEY CARD] {card}{m_tag}: {note}" if note else f"- [KEY CARD] {card}{m_tag}"
                prio = 2 if matched_bombs < 2 else 4
                deck_items.append((prio, line))
                matched_bombs += 1
                if matched_bombs >= 4:
                    break

        notes = self.data.get("in_game_notes") if isinstance(self.data.get("in_game_notes"), Mapping) else {}

        def _prioritized_notes(field: str) -> list[tuple[int, str]]:
            raw_list = notes.get(field)
            if not isinstance(raw_list, list):
                return []
            matched: list[tuple[int, int, str]] = []
            unmatched: list[tuple[int, str]] = []
            for idx, item in enumerate(raw_list):
                text = str(item).strip()
                if not text:
                    continue
                hits = _note_match_count(text)
                if hits > 0:
                    matched.append((hits, idx, text))
                else:
                    unmatched.append((idx, text))
            matched.sort(key=lambda row: (-row[0], row[1]))
            out: list[tuple[int, str]] = []
            for rank, (_hits, _idx, text) in enumerate(matched):
                out.append((1 if rank < 2 else 3, f"- {text}"))
            for rank, (_idx, text) in enumerate(unmatched):
                out.append((2 + rank, f"- {text}"))
            return out

        mech_items = _prioritized_notes("key_rules_and_mechanics")
        trick_items = _prioritized_notes("combat_tricks_and_interaction")

        if not deck_items and not mech_items and not trick_items:
            return ""

        sections: list[tuple[str | None, list[tuple[int, str]]]] = [
            ("DECK SYNERGIES & KEY CARDS:", deck_items),
            ("KEY RULES & MECHANICS:", mech_items),
            ("COMBAT TRICKS & INTERACTION:", trick_items),
        ]
        header = f"LIMITED FORMAT IN-GAME NOTES ({self.name}):"
        body_budget = max_chars - len(header) - 1
        if body_budget >= 40:
            body = _assemble_within_budget(sections, body_budget)
            return f"{header}\n{body}" if body else ""
        return _assemble_within_budget(sections, max_chars)


def _load_strategy_file(path: Path, source: str) -> DraftStrategy | None:
    """Parse and lightly validate a strategy JSON file, returning ``None`` on error."""
    if not path.is_file():
        return None
    try:
        raw_text = path.read_text(encoding="utf-8")
        data = json.loads(raw_text)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        logger.warning("Ignoring corrupt or unreadable draft strategy %s: %s", path, exc)
        return None

    if not isinstance(data, dict):
        logger.warning("Ignoring draft strategy %s: top-level JSON must be an object", path)
        return None

    name = str(data.get("name") or "").strip()
    if not name:
        logger.warning("Ignoring draft strategy %s: missing non-empty 'name'", path)
        return None

    if not isinstance(data.get("format_thesis"), Mapping) and not isinstance(data.get("archetypes"), Mapping):
        logger.warning(
            "Ignoring draft strategy %s: missing 'format_thesis' and 'archetypes' objects",
            path,
        )
        return None

    key = _sanitize_key(str(data.get("key") or path.stem)) or path.stem
    kind = str(data.get("kind") or "set").strip().lower()
    if kind not in ("set", "cube"):
        kind = "set"
    author_model = str(data.get("author_model") or "unknown").strip()

    raw_ver = data.get("schema_version", SCHEMA_VERSION)
    if isinstance(raw_ver, int) and not isinstance(raw_ver, bool):
        schema_version = raw_ver
    else:
        logger.warning("Ignoring draft strategy %s: invalid schema_version=%r", path, raw_ver)
        return None

    return DraftStrategy(
        key=key,
        name=name,
        kind=kind,
        author_model=author_model,
        schema_version=schema_version,
        data=data,
        source=source,
    )


def load_draft_strategy(
    event_name: str = "",
    set_code: str = "",
    *,
    user_dir: Path | None = None,
    bundled_dir: Path | None = None,
) -> DraftStrategy | None:
    """Load the highest-priority expert draft strategy for an event or set.

    Searches ``user_dir`` (default :data:`USER_STRATEGIES_DIR`) across all
    prioritized keys first, then ``bundled_dir`` (default
    :data:`BUNDLED_STRATEGIES_DIR`). Corrupt or invalid files log a warning and
    fall through cleanly without raising.
    """
    keys = strategy_keys_for_event(event_name=event_name, set_code=set_code)
    if not keys:
        return None

    u_dir = USER_STRATEGIES_DIR if user_dir is None else Path(user_dir)
    b_dir = BUNDLED_STRATEGIES_DIR if bundled_dir is None else Path(bundled_dir)

    for directory, source in ((u_dir, "user_cache"), (b_dir, "bundled")):
        try:
            if not directory.is_dir():
                continue
        except OSError as exc:
            logger.warning("Cannot access draft strategy dir %s: %s", directory, exc)
            continue

        for key in keys:
            safe_key = _sanitize_key(key)
            if not safe_key:
                continue
            candidate = directory / f"{safe_key}.json"
            strategy = _load_strategy_file(candidate, source=source)
            if strategy is not None:
                return strategy

    return None
