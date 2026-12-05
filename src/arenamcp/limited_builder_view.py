"""Interactive Limited (Draft/Sealed) deck builder state, mana math, and PySide6 view."""

from __future__ import annotations

import logging
from collections import Counter
from typing import Any

from arenamcp.limited_deck import (
    _produces,
    _required_colors,
    _role_removal,
    _splash_pips,
    candidate_decks,
    fallback_deck,
    normalize_card,
)
from arenamcp.limited_preview import (
    BASICS,
    COLOR_ORDER,
    _card_colors,
    _card_pip_counts,
    _extract_gih_wr,
    _is_basic_card,
    _is_creature,
    deck_preview,
)
from arenamcp.sealed_eval import analyze_sealed_pool

logger = logging.getLogger(__name__)

_DEFAULT_BASIC_GRP_IDS = {
    "W": 91301,
    "U": 91303,
    "B": 91305,
    "R": 91307,
    "G": 91309,
}
_BASIC_COLOR_BY_NAME = {name.lower(): color for color, name in BASICS.items()}
_BASIC_COLOR_BY_NAME.update({"plains": "W", "islands": "U", "swamps": "B", "mountains": "R", "forests": "G"})

try:
    from PySide6.QtCore import Qt, Signal
    from PySide6.QtWidgets import (
        QApplication,
        QFrame,
        QHBoxLayout,
        QLabel,
        QListWidget,
        QListWidgetItem,
        QPushButton,
        QVBoxLayout,
        QWidget,
    )

    _HAS_QT = True
except ImportError:  # pragma: no cover - headless fallback when PySide6 is absent
    _HAS_QT = False
    QWidget = object  # type: ignore[assignment,misc]
    QFrame = object  # type: ignore[assignment,misc]
    Signal = None  # type: ignore[assignment,misc]


def _is_land_card(card: dict[str, Any]) -> bool:
    if card.get("land") is True:
        return True
    return "land" in str(card.get("type_line") or "").lower()


def _card_mv(card: dict[str, Any]) -> float:
    raw_mv = card.get("mv")
    if raw_mv is not None:
        try:
            return float(raw_mv)
        except (TypeError, ValueError):
            pass
    return float(normalize_card(card).cmc)


def compute_pip_counts(main_counts: dict[int, int], pool_by_id: dict[int, dict[str, Any]]) -> dict[str, int]:
    """Count colored mana pips (W/U/B/R/G) across non-land cards in ``main_counts``."""
    counts = {c: 0 for c in COLOR_ORDER}
    for gid, raw_count in main_counts.items():
        count = int(raw_count or 0)
        if count <= 0:
            continue
        card = pool_by_id.get(gid)
        if not card or _is_land_card(card):
            continue
        mana_cost = str(card.get("mana_cost") or card.get("cost") or "")
        card_pips = _card_pip_counts(mana_cost)
        for color, pips in card_pips.items():
            counts[color] += pips * count
    return counts


def _format_basic_split_text(basics: dict[str, int]) -> str:
    sorted_items = sorted(
        ((c, n) for c, n in basics.items() if n > 0),
        key=lambda item: (-item[1], COLOR_ORDER.index(item[0]) if item[0] in COLOR_ORDER else 99),
    )
    if not sorted_items:
        return "0 basic lands"
    return " / ".join(f"{n} {BASICS.get(c, c)}" for c, n in sorted_items)


def recommend_basic_split(
    main_counts: dict[int, int],
    pool_by_id: dict[int, dict[str, Any]],
    *,
    target_total: int = 40,
    min_lands: int = 15,
    max_lands: int = 19,
) -> tuple[dict[str, int], str]:
    """Recommend basic lands to hit ``target_total`` cards based on pip counts and fixing."""
    active_counts = {gid: int(cnt) for gid, cnt in main_counts.items() if int(cnt or 0) > 0}
    nonbasic_total = sum(active_counts.values())
    nonbasic_lands = sum(cnt for gid, cnt in active_counts.items() if _is_land_card(pool_by_id.get(gid, {})))
    basics_needed = max(0, target_total - nonbasic_total)
    total_lands = nonbasic_lands + basics_needed

    if basics_needed == 0:
        notes: list[str] = ["0 basic lands"]
        if total_lands < min_lands:
            notes.append(f"Low land count ({total_lands} < {min_lands})")
        elif total_lands > max_lands:
            notes.append(f"High land count ({total_lands} > {max_lands})")
        return {}, "; ".join(notes)

    pips = compute_pip_counts(active_counts, pool_by_id)
    land_sources: Counter[str] = Counter()
    spell_fixers: Counter[str] = Counter()
    req_pips: Counter[str] = Counter()
    nonland_cards: list[tuple[dict[str, Any], int]] = []

    for gid, cnt in active_counts.items():
        card = pool_by_id.get(gid)
        if not card:
            continue
        if _is_land_card(card):
            for color in _produces(card):
                land_sources[color] += cnt
        else:
            nonland_cards.append((card, cnt))
            for color in _produces(card):
                spell_fixers[color] += cnt
            mana_cost = str(card.get("mana_cost") or card.get("cost") or "")
            card_for_req = card if card.get("mana_cost") is not None else {**card, "mana_cost": mana_cost}
            for color in _required_colors(card_for_req):
                req_pips[color] += _card_pip_counts(mana_cost).get(color, 1) * cnt

    # Rank required colors by required pips, falling back to overall pips (e.g. hybrid-only).
    if req_pips:
        ranked_colors = sorted(
            req_pips.keys(),
            key=lambda c: (-req_pips[c], -pips[c], COLOR_ORDER.index(c)),
        )
    else:
        ranked_colors = sorted(
            (c for c, v in pips.items() if v > 0),
            key=lambda c: (-pips[c], COLOR_ORDER.index(c)),
        )

    if not ranked_colors:
        basics = {"W": basics_needed}
        notes = [_format_basic_split_text(basics)]
        if total_lands < min_lands:
            notes.append(f"Low land count ({total_lands} < {min_lands})")
        elif total_lands > max_lands:
            notes.append(f"High land count ({total_lands} > {max_lands})")
        return basics, "; ".join(notes)

    main_colors = ranked_colors[:2]
    splash_colors = [c for c in ranked_colors[2:] if c not in main_colors]

    basics_alloc: Counter[str] = Counter()
    remaining = basics_needed

    # Allocate splash basics first to ensure >= 3 sources when possible.
    for sc in splash_colors:
        if remaining <= 0:
            break
        existing_sources = land_sources[sc] + spell_fixers[sc]
        needed_for_splash = max(0 if existing_sources > 0 else 1, 3 - existing_sources)
        # Preserve at least 1 basic per main color if room permits.
        max_for_splash = max(0, remaining - len(main_colors)) if remaining > len(main_colors) else remaining
        alloc = min(needed_for_splash, max_for_splash)
        if alloc > 0:
            basics_alloc[sc] = alloc
            remaining -= alloc

    # Allocate remaining basics across main colors proportionally by pip_counts,
    # accounting for nonbasic land sources of main colors.
    if remaining > 0:
        if len(main_colors) == 1:
            basics_alloc[main_colors[0]] += remaining
        else:
            main_weights = {c: max(1, pips.get(c, 0)) for c in main_colors}
            total_weight = sum(main_weights.values())
            total_main_sources = remaining + sum(land_sources[c] for c in main_colors)
            c0, c1 = main_colors[0], main_colors[1]
            target_0 = round(total_main_sources * main_weights[c0] / total_weight)
            b0 = max(0, min(remaining, target_0 - land_sources[c0]))
            b1 = remaining - b0
            if b0 == 0 and land_sources[c0] == 0 and remaining >= 2:
                b0 = 1
                b1 = remaining - 1
            elif b1 == 0 and land_sources[c1] == 0 and remaining >= 2:
                b1 = 1
                b0 = remaining - 1
            if b0 > 0:
                basics_alloc[c0] += b0
            if b1 > 0:
                basics_alloc[c1] += b1

    basics = {c: n for c, n in basics_alloc.items() if n > 0}
    notes = [_format_basic_split_text(basics)]

    # Check splash consistency and double-pip splash warnings.
    main_tuple = tuple(main_colors)
    for sc in splash_colors:
        sources = basics.get(sc, 0) + land_sources[sc] + spell_fixers[sc]
        double_cards: list[str] = []
        for card, _cnt in nonland_cards:
            mana_cost = str(card.get("mana_cost") or card.get("cost") or "")
            card_for_splash = card if card.get("mana_cost") is not None else {**card, "mana_cost": mana_cost}
            if _splash_pips(card_for_splash, main_tuple, sc) >= 2:
                double_cards.append(str(card.get("name") or "?"))
        if double_cards:
            notes.append(
                f"Warning: {', '.join(dict.fromkeys(double_cards[:2]))} has double-{sc} pip cost on splash"
            )
        elif sources < 3:
            notes.append(f"Warning: only {sources} {sc} source(s) for splash (recommend >=3)")
        else:
            notes.append(f"{sources} {sc} sources for splash")

    if total_lands < min_lands:
        notes.append(f"Low land count ({total_lands} < {min_lands})")
    elif total_lands > max_lands:
        notes.append(f"High land count ({total_lands} > {max_lands})")

    return basics, "; ".join(notes)


class LimitedBuildState:
    """Mutable interactive state for a 40-card Limited build option."""

    def __init__(self, preview_data: dict[str, Any]) -> None:
        self.preview_data = preview_data
        self.event_name = str(preview_data.get("event") or "").strip() or "Limited Deck"
        self.source = str(preview_data.get("source") or "").strip()
        self.options: list[dict[str, Any]] = list(preview_data.get("options") or [])
        self.basic_grp_ids: dict[str, int] = dict(_DEFAULT_BASIC_GRP_IDS)
        if isinstance(preview_data.get("basic_grp_ids"), dict):
            for color, gid in preview_data["basic_grp_ids"].items():
                if str(color).upper() in BASICS and isinstance(gid, int):
                    self.basic_grp_ids[str(color).upper()] = gid

        self.pool_by_id: dict[int, dict[str, Any]] = {}
        self.pool_counts: Counter[int] = Counter()
        self._synthetic_ids: dict[str, int] = {}
        self._next_synthetic_id = -1

        self._ingest_pool(preview_data)

        self.selected_idx = 0
        self.main_counts: Counter[int] = Counter()
        self.basic_lands: dict[str, int] = {}
        self.cut_reasons: dict[int, str] = {}
        self.basics_pinned = False
        self._initial_main_counts: Counter[int] = Counter()
        self._land_split_note = ""

        if self.options:
            self.select_option(0)

    def _resolve_nonbasic_gid(self, row: dict[str, Any]) -> int:
        gid = row.get("grp_id")
        if isinstance(gid, int):
            return gid
        name = str(row.get("name") or "Unknown")
        if name not in self._synthetic_ids:
            self._synthetic_ids[name] = self._next_synthetic_id
            self._next_synthetic_id -= 1
        return self._synthetic_ids[name]

    def _register_card(self, row: dict[str, Any], gid: int) -> None:
        existing = self.pool_by_id.get(gid)
        merged = dict(existing) if existing else {}
        for key, value in row.items():
            if value is not None and (key not in merged or merged[key] in (None, "", [])):
                merged[key] = value
        merged["grp_id"] = gid
        if "mana_cost" not in merged and "cost" in merged:
            merged["mana_cost"] = merged["cost"]
        if "cost" not in merged and "mana_cost" in merged:
            merged["cost"] = merged["mana_cost"]
        self.pool_by_id[gid] = merged

    def _ingest_pool(self, preview_data: dict[str, Any]) -> None:
        pool_list = preview_data.get("pool")
        if isinstance(pool_list, list) and pool_list:
            for entry in pool_list:
                if _is_basic_card(entry):
                    continue
                gid = self._resolve_nonbasic_gid(entry)
                self._register_card(entry, gid)
                self.pool_counts[gid] += int(entry.get("count") or 1)

        # Ensure all option cards/cuts have metadata registered, and reconstruct
        # pool_counts from option 0 if top-level `pool` was omitted (simple test dicts).
        has_explicit_pool = bool(self.pool_counts)
        for opt_idx, opt in enumerate(self.options):
            opt_counts: Counter[int] = Counter()
            for row in opt.get("cards") or []:
                name = str(row.get("name") or "")
                is_basic = row.get("is_basic") is True or (
                    _is_land_card(row) and name.lower() in _BASIC_COLOR_BY_NAME and row.get("grp_id") is None
                )
                if is_basic:
                    if isinstance(row.get("grp_id"), int):
                        color = _BASIC_COLOR_BY_NAME.get(name.lower())
                        if color:
                            self.basic_grp_ids[color] = row["grp_id"]
                    continue
                gid = self._resolve_nonbasic_gid(row)
                self._register_card(row, gid)
                opt_counts[gid] += int(row.get("count") or 1)
            for cut in opt.get("cuts") or []:
                if _is_basic_card(cut):
                    continue
                gid = self._resolve_nonbasic_gid(cut)
                self._register_card(cut, gid)
                opt_counts[gid] += int(cut.get("count") or 1)
            if not has_explicit_pool and opt_idx == 0:
                self.pool_counts = opt_counts

    def select_option(self, idx: int) -> None:
        if not self.options:
            return
        if idx < 0 or idx >= len(self.options):
            raise IndexError(f"Option index {idx} out of range (0..{len(self.options) - 1})")
        self.selected_idx = idx
        opt = self.options[idx]
        self.basics_pinned = False
        self.main_counts = Counter()
        extracted_basics: Counter[str] = Counter()

        for row in opt.get("cards") or []:
            name = str(row.get("name") or "")
            count = int(row.get("count") or 1)
            if count <= 0:
                continue
            basic_color = _BASIC_COLOR_BY_NAME.get(name.lower())
            is_basic = row.get("is_basic") is True or (
                _is_land_card(row) and basic_color is not None and row.get("grp_id") is None
            )
            if is_basic:
                color = basic_color or next(iter(row.get("colors") or ()), "")
                if color in BASICS:
                    extracted_basics[color] += count
                continue
            gid = self._resolve_nonbasic_gid(row)
            self._register_card(row, gid)
            self.main_counts[gid] += count
            if self.pool_counts[gid] < self.main_counts[gid]:
                self.pool_counts[gid] = self.main_counts[gid]

        raw_basics = opt.get("basic_lands")
        if isinstance(raw_basics, dict) and any(int(v or 0) > 0 for v in raw_basics.values()):
            self.basic_lands = {
                str(c).upper(): int(v)
                for c, v in raw_basics.items()
                if str(c).upper() in BASICS and int(v or 0) > 0
            }
        else:
            self.basic_lands = {c: n for c, n in extracted_basics.items() if n > 0}

        self.cut_reasons = {}
        for cut in opt.get("cuts") or []:
            gid = self._resolve_nonbasic_gid(cut)
            reason = str(cut.get("reason") or "").strip()
            if reason:
                self.cut_reasons[gid] = reason

        self._initial_main_counts = Counter(self.main_counts)
        self._land_split_note = str(opt.get("land_split_note") or "") or _format_basic_split_text(
            self.basic_lands
        )

    def _recompute_basics(self) -> None:
        basics, note = recommend_basic_split(dict(self.main_counts), self.pool_by_id, target_total=40)
        self.basic_lands = basics
        self._land_split_note = note

    def toggle_card(self, grp_id: int, *, to_main: bool | None = None) -> bool:
        """Move 1 copy of ``grp_id`` between main deck and sideboard/pool."""
        in_main = self.main_counts.get(grp_id, 0)
        available = self.pool_counts.get(grp_id, 0)
        if to_main is None:
            to_main = in_main == 0

        if to_main:
            if in_main >= available:
                return False
            self.main_counts[grp_id] = in_main + 1
        else:
            if in_main <= 0:
                return False
            if in_main == 1:
                del self.main_counts[grp_id]
            else:
                self.main_counts[grp_id] = in_main - 1

        if not self.basics_pinned:
            self._recompute_basics()
        else:
            self._land_split_note = _format_basic_split_text(self.basic_lands)
        return True

    def adjust_basic(self, color: str, delta: int) -> None:
        code = str(color).upper()
        if code not in BASICS:
            raise ValueError(f"Unknown basic land color: {color!r}")
        updated = max(0, self.basic_lands.get(code, 0) + int(delta))
        if updated == 0:
            self.basic_lands.pop(code, None)
        else:
            self.basic_lands[code] = updated
        self._land_split_note = _format_basic_split_text(self.basic_lands)

    def main_rows(self) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for gid, count in self.main_counts.items():
            if count <= 0:
                continue
            card = self.pool_by_id.get(gid, {"grp_id": gid, "name": f"Card {gid}"})
            is_land = _is_land_card(card)
            mv = _card_mv(card)
            rows.append(
                {
                    "grp_id": gid,
                    "name": card.get("name", f"Card {gid}"),
                    "count": count,
                    "cost": card.get("mana_cost", card.get("cost", "")),
                    "mv": mv,
                    "land": is_land,
                    "colors": _card_colors(card),
                    "type_line": card.get("type_line", ""),
                    "gih_wr": _extract_gih_wr(card),
                    "is_basic": False,
                }
            )
        rows.sort(key=lambda r: (r["land"], r["mv"], r["name"]))
        for color in COLOR_ORDER:
            count = self.basic_lands.get(color, 0)
            if count > 0:
                rows.append(
                    {
                        "grp_id": self.basic_grp_ids.get(color),
                        "color": color,
                        "name": BASICS[color],
                        "count": count,
                        "cost": "",
                        "mv": 0.0,
                        "land": True,
                        "colors": [color],
                        "type_line": f"Basic Land — {BASICS[color]}",
                        "gih_wr": None,
                        "is_basic": True,
                    }
                )
        return rows

    def sideboard_rows(self) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for gid, pool_cnt in self.pool_counts.items():
            rem = pool_cnt - self.main_counts.get(gid, 0)
            if rem <= 0:
                continue
            card = self.pool_by_id.get(gid, {"grp_id": gid, "name": f"Card {gid}"})
            is_land = _is_land_card(card)
            mv = _card_mv(card)
            rows.append(
                {
                    "grp_id": gid,
                    "name": card.get("name", f"Card {gid}"),
                    "count": rem,
                    "cost": card.get("mana_cost", card.get("cost", "")),
                    "mv": mv,
                    "land": is_land,
                    "colors": _card_colors(card),
                    "type_line": card.get("type_line", ""),
                    "gih_wr": _extract_gih_wr(card),
                    "reason": self.cut_reasons.get(gid, ""),
                    "is_basic": False,
                }
            )
        rows.sort(key=lambda r: (r["land"], r["mv"], r["name"]))
        return rows

    def metrics(self) -> dict[str, Any]:
        nonbasic_lands = 0
        spells = 0
        mv_sum = 0.0
        curve: Counter[str] = Counter()
        gih_values: list[float] = []
        creature_count = 0
        removal_count = 0

        for gid, count in self.main_counts.items():
            if count <= 0:
                continue
            card = self.pool_by_id.get(gid, {})
            gih = _extract_gih_wr(card)
            if gih is not None:
                gih_values.extend([gih] * count)
            if _is_land_card(card):
                nonbasic_lands += count
            else:
                spells += count
                mv = _card_mv(card)
                mv_sum += mv * count
                curve[str(min(7, int(mv)))] += count
                if _is_creature(card):
                    creature_count += count
                if _role_removal(card):
                    removal_count += count

        basics_total = sum(self.basic_lands.values())
        lands = nonbasic_lands + basics_total
        total = spells + lands
        avg_mv = round(mv_sum / spells, 2) if spells > 0 else 0.0
        pip_counts = compute_pip_counts(dict(self.main_counts), self.pool_by_id)
        avg_gih_wr = round(sum(gih_values) / len(gih_values), 4) if gih_values else None
        note = self._land_split_note or _format_basic_split_text(self.basic_lands)

        return {
            "total": total,
            "spells": spells,
            "lands": lands,
            "nonbasic_lands": nonbasic_lands,
            "basics_total": basics_total,
            "avg_mv": avg_mv,
            "curve": dict(curve),
            "pip_counts": pip_counts,
            "land_split_note": note,
            "avg_gih_wr": avg_gih_wr,
            "creature_count": creature_count,
            "removal_count": removal_count,
        }

    def to_bridge_entries(self) -> list[dict[str, int]]:
        entries: list[dict[str, int]] = []
        for gid, count in sorted(self.main_counts.items()):
            if count > 0:
                entries.append({"grp_id": int(gid), "count": int(count)})
        for color in COLOR_ORDER:
            count = self.basic_lands.get(color, 0)
            if count > 0:
                entries.append({"grp_id": int(self.basic_grp_ids[color]), "count": int(count)})
        return entries

    def cut_add_checklist(self) -> str:
        m = self.metrics()
        opt_label = (
            self.options[self.selected_idx].get("label", f"Option {self.selected_idx + 1}")
            if self.options
            else "Custom Build"
        )
        lines = [
            f"{self.event_name} — {opt_label} ({m['total']}/40 cards: {m['spells']} spells, {m['lands']} lands)",
            f"Mana split: {m['land_split_note']}",
            "",
            "ADD / KEEP (Main Deck):",
        ]
        for row in self.main_rows():
            lines.append(f"  + {row['count']}x {row['name']}")

        added_vs_rec = self.main_counts - self._initial_main_counts
        cut_vs_rec = self._initial_main_counts - self.main_counts
        if added_vs_rec or cut_vs_rec:
            lines.append("")
            lines.append("MANUAL ADJUSTMENTS FROM OPTION:")
            for gid, cnt in added_vs_rec.items():
                name = self.pool_by_id.get(gid, {}).get("name", f"Card {gid}")
                lines.append(f"  + Add {cnt}x {name}")
            for gid, cnt in cut_vs_rec.items():
                name = self.pool_by_id.get(gid, {}).get("name", f"Card {gid}")
                lines.append(f"  - Cut {cnt}x {name}")

        sb = self.sideboard_rows()
        if sb:
            lines.append("")
            lines.append("CUT (Sideboard / Pool):")
            for row in sb:
                reason = f" — {row['reason']}" if row.get("reason") else ""
                lines.append(f"  - {row['count']}x {row['name']}{reason}")
        return "\n".join(lines)

    def arena_export_text(self) -> str:
        lines = [
            "About",
            f"Name {self.event_name}",
            "",
            "Deck",
        ]
        for row in self.main_rows():
            lines.append(f"{row['count']} {row['name']}")
        sb = self.sideboard_rows()
        if sb:
            lines.append("")
            lines.append("Sideboard")
            for row in sb:
                lines.append(f"{row['count']} {row['name']}")
        return "\n".join(lines)


def _expand_pool_cards(pool_cards: list[dict[str, Any]]) -> list[dict[str, Any]]:
    expanded: list[dict[str, Any]] = []
    for idx, card in enumerate(pool_cards, 1):
        copy = dict(card)
        if copy.get("grp_id") is None:
            copy["grp_id"] = 900000 + idx
        count = int(copy.pop("count", 1) or 1)
        for _ in range(max(1, count)):
            expanded.append(dict(copy))
    return expanded


def _fallback_small_pool_preview(
    expanded_pool: list[dict[str, Any]],
    *,
    event_name: str,
    set_code: str,
) -> dict[str, Any]:
    nonbasics = [c for c in expanded_pool if not _is_basic_card(c)]
    pool_by_id = {c["grp_id"]: c for c in nonbasics}
    pool_counts = Counter(c["grp_id"] for c in nonbasics)
    analysis = analyze_sealed_pool(nonbasics, set_code)

    options_payloads: list[dict[str, Any]] = []
    color_groups = list(analysis.color_analyses[:3])
    if not color_groups:
        # Build a single option from whatever cards exist in the pool.
        color_groups = []

    def _build_option_for_colors(target_colors: tuple[str, ...], arch_note: str) -> dict[str, Any]:
        spells: list[dict[str, Any]] = []
        nonbasic_lands: list[dict[str, Any]] = []
        color_set = set(target_colors)
        for card in nonbasics:
            if _is_land_card(card):
                if _produces(card) & color_set:
                    nonbasic_lands.append(card)
            else:
                card_colors = set(_card_colors(card))
                if not color_set or not card_colors or card_colors.issubset(color_set):
                    spells.append(card)
        spells.sort(key=lambda c: _extract_gih_wr(c) or 0.0, reverse=True)
        chosen_spells = spells[:23]
        chosen_lands = nonbasic_lands[: min(4, max(0, 25 - len(chosen_spells)))]
        kept: Counter[int] = Counter(c["grp_id"] for c in chosen_spells + chosen_lands)
        basics, _note = recommend_basic_split(dict(kept), pool_by_id, target_total=40)
        cuts = [
            {"grp_id": gid, "reason": "outside chosen colors or cut for curve"}
            for gid, cnt in pool_counts.items()
            if cnt - kept[gid] > 0
        ]
        return {
            "main_deck": [{"grp_id": gid, "count": cnt} for gid, cnt in kept.items()],
            "basic_lands": basics,
            "cuts": cuts,
            "plan": arch_note,
            "quality": {
                "colors": "".join(target_colors),
                "splash": "",
            },
        }

    for ca in color_groups:
        options_payloads.append(
            _build_option_for_colors(
                ca.colors,
                f"{'/'.join(ca.colors)} build from {len(nonbasics)}-card pool ({ca.playable_count} playables).",
            )
        )
    if not options_payloads:
        options_payloads.append(_build_option_for_colors((), f"Pool build from {len(nonbasics)} cards."))

    plan = {
        "build": options_payloads[0],
        "options": options_payloads,
        "cards": expanded_pool,
        "source": "sealed_eval",
    }
    return deck_preview(plan, event_name or set_code or "Limited")


def build_limited_preview_from_pool(
    pool_cards: list[dict[str, Any]],
    *,
    event_name: str = "",
    set_code: str = "",
) -> dict[str, Any]:
    """Build an enriched Limited deck preview (up to 3 options) from a card pool."""
    expanded = _expand_pool_cards(pool_cards)
    fmt = "sealed" if ("sealed" in event_name.lower() or len(expanded) >= 60) else "draft"
    candidates = candidate_decks(expanded, top=3, fmt=fmt)
    if candidates:
        built = fallback_deck(expanded, fmt=fmt)
        if built.get("main_deck"):
            options = built.get("deck_options") or [built]
            plan = {
                "build": built,
                "options": options,
                "cards": expanded,
                "source": "counted build",
            }
            return deck_preview(plan, event_name or set_code or "Limited")
    return _fallback_small_pool_preview(expanded, event_name=event_name, set_code=set_code)


def _format_wr(wr: float | None) -> str:
    if wr is None:
        return "N/A"
    pct = wr * 100.0 if wr <= 1.5 else wr
    return f"{pct:.1f}%"


if _HAS_QT:

    class _OptionCard(QFrame):
        """Clickable comparison card for one Limited build option."""

        clicked = Signal()

        def __init__(self, idx: int, parent: QWidget | None = None) -> None:
            super().__init__(parent)
            self.idx = idx
            self.setFrameShape(QFrame.Shape.StyledPanel)
            self.setCursor(Qt.CursorShape.PointingHandCursor)
            layout = QVBoxLayout(self)
            self.rank_label = QLabel("")
            self.title_label = QLabel("")
            self.title_label.setWordWrap(True)
            self.stats_label = QLabel("")
            self.stats_label.setWordWrap(True)
            self.synergy_label = QLabel("")
            self.synergy_label.setWordWrap(True)
            self.mana_label = QLabel("")
            self.mana_label.setWordWrap(True)
            for lbl in (
                self.rank_label,
                self.title_label,
                self.stats_label,
                self.synergy_label,
                self.mana_label,
            ):
                layout.addWidget(lbl)
            self.select_btn = QPushButton("Use This Build")
            self.select_btn.clicked.connect(self.clicked.emit)
            layout.addWidget(self.select_btn)

        def set_option(self, opt: dict[str, Any], rank_name: str, selected: bool) -> None:
            prefix = "★ " if selected else ""
            self.rank_label.setText(f"{prefix}{rank_name}")
            self.title_label.setText(str(opt.get("label") or f"Option {self.idx + 1}"))
            wr_text = _format_wr(opt.get("avg_gih_wr"))
            creatures = opt.get("creature_count", 0)
            removal = opt.get("removal_count", 0)
            self.stats_label.setText(f"GIH WR: {wr_text} · {creatures} creatures · {removal} removal")
            pairs = opt.get("synergy_pairs") or []
            synergy_text = ", ".join(pairs[:2]) if pairs else "No direct rule synergies"
            self.synergy_label.setText(f"Synergies: {synergy_text}")
            self.mana_label.setText(f"Mana: {opt.get('land_split_note') or ''}")
            self.select_btn.setText("Active Build" if selected else "Use This Build")
            self.select_btn.setEnabled(not selected)
            self.setProperty("selected", selected)
            self.setFrameShadow(QFrame.Shadow.Sunken if selected else QFrame.Shadow.Raised)

        def click(self) -> None:
            self.clicked.emit()

        def mousePressEvent(self, event) -> None:  # noqa: N802 - Qt override
            if event.button() == Qt.MouseButton.LeftButton:
                self.clicked.emit()
            super().mousePressEvent(event)

else:  # pragma: no cover

    class _OptionCard:  # type: ignore[no-redef]
        pass


class LimitedBuilderWidget(QWidget):
    """Interactive PySide6 Limited deck builder with comparison cards and live card swapping."""

    if _HAS_QT:
        applyRequested = Signal(list)
        optionSelected = Signal(int)

    def __init__(
        self,
        preview_data: dict[str, Any] | None = None,
        *,
        session: Any = None,
        parent: QWidget | None = None,
    ) -> None:
        if not _HAS_QT:  # pragma: no cover
            raise RuntimeError("PySide6 is required for LimitedBuilderWidget")
        super().__init__(parent)
        self.setWindowTitle("Limited Deck Builder")
        self.resize(1120, 760)
        self._session = session
        self._state: LimitedBuildState | None = None
        self.option_cards: list[_OptionCard] = []
        self.basic_controls: dict[str, dict[str, Any]] = {}

        root = QVBoxLayout(self)

        self.header_label = QLabel("No Limited pool loaded.")
        self.header_label.setWordWrap(True)
        root.addWidget(self.header_label)

        # Up to 3 comparison cards side-by-side
        self.cards_row = QHBoxLayout()
        root.addLayout(self.cards_row)

        # Live metrics strip
        self.metrics_label = QLabel("0/40 cards")
        self.metrics_label.setWordWrap(True)
        root.addWidget(self.metrics_label)

        self.curve_label = QLabel("Curve: -")
        self.curve_label.setWordWrap(True)
        root.addWidget(self.curve_label)

        self.pips_label = QLabel("Pips: -")
        self.pips_label.setWordWrap(True)
        root.addWidget(self.pips_label)

        # Basic land +/- adjusters
        basics_row = QHBoxLayout()
        basics_row.addWidget(QLabel("Basics:"))
        for color in COLOR_ORDER:
            minus_btn = QPushButton("-")
            minus_btn.setFixedWidth(28)
            minus_btn.setAccessibleName(f"Remove {BASICS[color]}")
            minus_btn.clicked.connect(lambda _checked=False, c=color: self.adjust_basic(c, -1))
            count_lbl = QLabel(f"{BASICS[color]}: 0")
            plus_btn = QPushButton("+")
            plus_btn.setFixedWidth(28)
            plus_btn.setAccessibleName(f"Add {BASICS[color]}")
            plus_btn.clicked.connect(lambda _checked=False, c=color: self.adjust_basic(c, +1))
            basics_row.addWidget(minus_btn)
            basics_row.addWidget(count_lbl)
            basics_row.addWidget(plus_btn)
            self.basic_controls[color] = {
                "minus": minus_btn,
                "label": count_lbl,
                "plus": plus_btn,
            }
        basics_row.addStretch(1)
        root.addLayout(basics_row)

        # Interactive Main Deck & Sideboard / Pool lists
        lists_row = QHBoxLayout()
        main_col = QVBoxLayout()
        self.main_heading = QLabel("Main Deck (click card to cut)")
        main_col.addWidget(self.main_heading)
        self.main_list = QListWidget()
        self.main_list.setAccessibleName("Main Deck")
        self.main_list.itemClicked.connect(self._on_main_item_clicked)
        main_col.addWidget(self.main_list, 1)
        lists_row.addLayout(main_col, 1)

        sb_col = QVBoxLayout()
        self.sideboard_heading = QLabel("Sideboard / Pool (click card to add)")
        sb_col.addWidget(self.sideboard_heading)
        self.sideboard_list = QListWidget()
        self.sideboard_list.setAccessibleName("Sideboard / Pool")
        self.sideboard_list.itemClicked.connect(self._on_sideboard_item_clicked)
        sb_col.addWidget(self.sideboard_list, 1)
        lists_row.addLayout(sb_col, 1)
        root.addLayout(lists_row, 1)

        # Footer action buttons
        footer = QHBoxLayout()
        self.apply_btn = QPushButton("Apply 40-Card Build in Arena")
        self.apply_btn.clicked.connect(self._on_apply_clicked)
        self.checklist_btn = QPushButton("Copy Cut / Add Checklist")
        self.checklist_btn.clicked.connect(self._on_copy_checklist)
        self.export_btn = QPushButton("Copy Named Arena Export")
        self.export_btn.clicked.connect(self._on_copy_export)
        footer.addWidget(self.apply_btn)
        footer.addWidget(self.checklist_btn)
        footer.addWidget(self.export_btn)
        footer.addStretch(1)
        root.addLayout(footer)

        self.status_label = QLabel("")
        self.status_label.setWordWrap(True)
        root.addWidget(self.status_label)

        if preview_data is not None:
            self.set_preview(preview_data)

    @property
    def state(self) -> LimitedBuildState | None:
        return self._state

    def set_preview(self, preview_data: dict[str, Any]) -> None:
        self._state = LimitedBuildState(preview_data)
        self._rebuild_option_cards()
        self._refresh()

    def select_option(self, idx: int) -> None:
        if self._state is None:
            return
        self._state.select_option(idx)
        self._refresh()
        self.optionSelected.emit(idx)

    def adjust_basic(self, color: str, delta: int) -> None:
        if self._state is None:
            return
        self._state.adjust_basic(color, delta)
        self._refresh()

    def _option_rank_name(self, idx: int, opt: dict[str, Any]) -> str:
        if idx == 0:
            return "Recommended"
        if opt.get("splash_colors"):
            return "Splash"
        if idx == 1:
            return "Runner-Up"
        return f"Option {idx + 1}"

    def _rebuild_option_cards(self) -> None:
        while self.cards_row.count():
            item = self.cards_row.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()
        self.option_cards.clear()
        if self._state is None:
            return
        for idx, opt in enumerate(self._state.options[:3]):
            card = _OptionCard(idx, self)
            card.clicked.connect(lambda i=idx: self.select_option(i))
            self.cards_row.addWidget(card, 1)
            self.option_cards.append(card)

    def _refresh(self) -> None:
        if self._state is None:
            return
        state = self._state
        m = state.metrics()
        src = f" ({state.source})" if state.source else ""
        self.header_label.setText(f"{state.event_name}{src} — Interactive 40-Card Builder")

        for idx, card in enumerate(self.option_cards):
            opt = state.options[idx]
            card.set_option(opt, self._option_rank_name(idx, opt), idx == state.selected_idx)

        self.metrics_label.setText(
            f"{m['total']}/40 cards · {m['spells']} Spells / {m['lands']} Lands "
            f"({m['nonbasic_lands']} nonbasic, {m['basics_total']} basics) · "
            f"Avg MV {m['avg_mv']:.2f} · {m['creature_count']} creatures · {m['removal_count']} removal"
        )
        curve_parts = [f"{n if n < 7 else '7+'}:{m['curve'].get(str(n), 0)}" for n in range(1, 8)]
        self.curve_label.setText("Curve: " + "  ".join(curve_parts))
        pip_parts = [f"{c}:{m['pip_counts'].get(c, 0)}" for c in COLOR_ORDER]
        self.pips_label.setText(f"Pips: {'  '.join(pip_parts)} · Split: {m['land_split_note']}")

        for color in COLOR_ORDER:
            cnt = state.basic_lands.get(color, 0)
            self.basic_controls[color]["label"].setText(f"{BASICS[color]}: {cnt}")
            self.basic_controls[color]["minus"].setEnabled(cnt > 0)

        self.main_list.clear()
        for row in state.main_rows():
            cost_str = f" {row['cost']}" if row.get("cost") else ""
            wr_str = f" · {_format_wr(row['gih_wr'])}" if row.get("gih_wr") is not None else ""
            mv_str = "" if row.get("is_basic") else f" · MV {int(row['mv'])}"
            text = f"{row['count']}x {row['name']}{cost_str}{mv_str}{wr_str}"
            item = QListWidgetItem(text)
            item.setData(
                Qt.ItemDataRole.UserRole,
                {
                    "grp_id": row.get("grp_id"),
                    "is_basic": bool(row.get("is_basic")),
                    "color": row.get("color"),
                },
            )
            self.main_list.addItem(item)

        self.sideboard_list.clear()
        for row in state.sideboard_rows():
            cost_str = f" {row['cost']}" if row.get("cost") else ""
            wr_str = f" · {_format_wr(row['gih_wr'])}" if row.get("gih_wr") is not None else ""
            reason_str = f" — {row['reason']}" if row.get("reason") else ""
            text = f"{row['count']}x {row['name']}{cost_str}{wr_str}{reason_str}"
            item = QListWidgetItem(text)
            item.setData(
                Qt.ItemDataRole.UserRole,
                {"grp_id": row.get("grp_id"), "is_basic": False},
            )
            self.sideboard_list.addItem(item)

        self.main_heading.setText(f"Main Deck ({m['total']} cards — click nonbasic to cut)")
        sb_total = sum(r["count"] for r in state.sideboard_rows())
        self.sideboard_heading.setText(f"Sideboard / Pool ({sb_total} cards — click to add)")

    def _on_main_item_clicked(self, item: QListWidgetItem) -> None:
        if self._state is None:
            return
        data = item.data(Qt.ItemDataRole.UserRole) or {}
        if data.get("is_basic") or data.get("grp_id") is None:
            return
        if self._state.toggle_card(int(data["grp_id"]), to_main=False):
            self._refresh()

    def _on_sideboard_item_clicked(self, item: QListWidgetItem) -> None:
        if self._state is None:
            return
        data = item.data(Qt.ItemDataRole.UserRole) or {}
        if data.get("grp_id") is None:
            return
        if self._state.toggle_card(int(data["grp_id"]), to_main=True):
            self._refresh()

    def _session_connected(self) -> bool:
        if self._session is None:
            return False
        if hasattr(self._session, "is_running"):
            return bool(self._session.is_running)
        if hasattr(self._session, "connected"):
            return bool(self._session.connected)
        return True

    @staticmethod
    def _copy_to_clipboard(text: str) -> None:
        app = QApplication.instance()
        if app is not None:
            clipboard = app.clipboard()
            if clipboard is not None:
                clipboard.setText(text)

    def _on_apply_clicked(self) -> None:
        if self._state is None:
            return
        entries = self._state.to_bridge_entries()
        if self._session_connected() and hasattr(self._session, "request_apply_limited_deck"):
            self._session.request_apply_limited_deck(entries)
            self.status_label.setText(f"Applied {sum(e['count'] for e in entries)}-card build to Arena.")
        else:
            self._copy_to_clipboard(self._state.cut_add_checklist())
            self.status_label.setText(
                "Arena session not connected — copied Cut / Add checklist to clipboard."
            )
        self.applyRequested.emit(entries)

    def _on_copy_checklist(self) -> None:
        if self._state is None:
            return
        self._copy_to_clipboard(self._state.cut_add_checklist())
        self.status_label.setText("Cut / Add checklist copied to clipboard.")

    def _on_copy_export(self) -> None:
        if self._state is None:
            return
        self._copy_to_clipboard(self._state.arena_export_text())
        self.status_label.setText("Named Arena deck export copied to clipboard.")
