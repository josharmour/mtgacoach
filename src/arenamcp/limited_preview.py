"""Small, read-only desktop projection of the actual limited build candidates."""

from __future__ import annotations

import re
from collections import Counter
from itertools import combinations
from typing import Any

from arenamcp.limited_deck import _color_roles, _produces, _role_removal, _splash_pips, normalize_card
from arenamcp.limited_rules import MECHANIC_LABELS, rules_profile, synergy_evidence

BASICS = {"W": "Plains", "U": "Island", "B": "Swamp", "R": "Mountain", "G": "Forest"}
COLOR_ORDER = ("W", "U", "B", "R", "G")
_PIP_RE = re.compile(r"\{([^}]+)\}")


def _is_basic_card(card: dict[str, Any]) -> bool:
    if card.get("is_basic") is True:
        return True
    type_line = str(card.get("type_line") or "").lower()
    return "basic land" in type_line


def _card_colors(card: dict[str, Any]) -> list[str]:
    raw = card.get("colors")
    found: list[str] = []
    if isinstance(raw, str):
        items = list(raw.upper())
    elif raw:
        items = [str(item).upper() for item in raw]
    else:
        items = []
    for item in items:
        if item in COLOR_ORDER and item not in found:
            found.append(item)
    if found:
        return [c for c in COLOR_ORDER if c in found]
    return list(normalize_card(card).colors)


def _extract_gih_wr(card: dict[str, Any]) -> float | None:
    for key in ("gih_wr", "ever_drawn_win_rate", "gih_wr_pct"):
        raw = card.get(key)
        if raw is None:
            continue
        try:
            val = float(raw)
        except (TypeError, ValueError):
            continue
        if val <= 0:
            continue
        if val > 1.5:
            val /= 100.0
        return round(val, 4)
    return None


def _card_pip_counts(mana_cost: str) -> dict[str, int]:
    counts = {c: 0 for c in COLOR_ORDER}
    front = str(mana_cost or "").split(" // ", 1)[0]
    for symbol in _PIP_RE.findall(front):
        for part in symbol.split("/"):
            token = part.strip().upper()
            if token.startswith("O") and len(token) == 2:
                token = token[1:]
            if token in counts:
                counts[token] += 1
    return counts


def _is_creature(card: dict[str, Any]) -> bool:
    if "creature" in str(card.get("type_line") or "").lower():
        return True
    return bool(rules_profile(card).get("unconditional_body"))


def _synergy_pairs(kept_cards: list[dict[str, Any]]) -> list[str]:
    unique = list({card["grp_id"]: card for card in kept_cards if card.get("grp_id") is not None}.values())
    pairs: list[str] = []
    for first, second in combinations(unique, 2):
        edges = synergy_evidence(first, second)
        if not edges:
            continue
        src = first if edges[0]["source_id"] == first["grp_id"] else second
        pay = second if src is first else first
        notes: list[str] = []
        for edge in edges:
            mech = edge["mechanic"]
            label = MECHANIC_LABELS.get(mech, mech.replace("_", " "))
            if label not in notes:
                notes.append(label)
        pairs.append(f"{src.get('name', '?')} + {pay.get('name', '?')} ({', '.join(notes)})")
    return pairs


def _infer_label(
    main_colors: list[str],
    splash_colors: list[str],
    quality: dict[str, Any],
    spells: list[dict[str, Any]],
    creature_count: int,
    removal_count: int,
) -> str:
    main_code = "".join(main_colors) or "Colorless"
    if splash_colors:
        splash_tag = "".join(c.lower() for c in splash_colors)
        return f"{main_code} + {splash_tag} Splash"
    archetype = str(quality.get("archetype") or "").strip()
    if not archetype:
        mvs = [normalize_card(c).cmc for c in spells]
        avg_mv = sum(mvs) / len(mvs) if mvs else 0.0
        if avg_mv <= 2.6 and creature_count >= 12:
            archetype = "Aggro"
        elif removal_count >= 5 and avg_mv >= 3.2:
            archetype = "Control"
        else:
            archetype = "Midrange"
    return f"{main_code} {archetype}" if main_colors else archetype


def _build_land_split_note(
    basics: dict[str, int],
    main_colors: list[str],
    splash_colors: list[str],
    kept_cards: list[dict[str, Any]],
    cut_cards: list[dict[str, Any]],
    total_lands: int,
) -> str:
    sorted_basics = sorted(
        ((c, n) for c, n in basics.items() if n > 0),
        key=lambda item: (-item[1], COLOR_ORDER.index(item[0]) if item[0] in COLOR_ORDER else 99),
    )
    parts: list[str] = []
    if sorted_basics:
        parts.append(" / ".join(f"{n} {BASICS.get(c, c)}" for c, n in sorted_basics))
    elif total_lands > 0:
        parts.append(f"{total_lands} nonbasic land(s)")

    nonbasic_sources: Counter[str] = Counter()
    for card in kept_cards:
        if "land" in str(card.get("type_line") or "").lower():
            for color in _produces(card):
                nonbasic_sources[color] += 1

    spell_fixers: Counter[str] = Counter()
    for card in kept_cards:
        if "land" not in str(card.get("type_line") or "").lower():
            for color in _produces(card):
                spell_fixers[color] += 1

    main_tuple = tuple(main_colors)
    for sc in splash_colors:
        sources = basics.get(sc, 0) + nonbasic_sources[sc] + spell_fixers[sc]
        double_kept = [
            card.get("name", "?")
            for card in kept_cards
            if "land" not in str(card.get("type_line") or "").lower()
            and _splash_pips(card, main_tuple, sc) >= 2
        ]
        if double_kept:
            parts.append(f"warning: {', '.join(double_kept[:2])} has double-{sc} pip cost on splash")
        elif sources < 3:
            parts.append(f"warning: only {sources} {sc} source(s) for splash")
        else:
            parts.append(f"{sources} {sc} sources for splash")

    if main_tuple:
        double_cuts = [
            card
            for card in cut_cards
            if "land" not in str(card.get("type_line") or "").lower()
            and any(
                _splash_pips(card, main_tuple, sc) >= 2
                for sc in (splash_colors or [c for c in COLOR_ORDER if c not in main_colors])
                if not splash_colors or sc in splash_colors
            )
        ]
        if splash_colors and double_cuts:
            names = ", ".join(dict.fromkeys(c.get("name", "?") for c in double_cuts[:2]))
            parts.append(f"cut double-pip splash {names}")

    return "; ".join(parts)


def _enrich_pool_entry(card: dict[str, Any], count: int) -> dict[str, Any]:
    gid = card.get("grp_id")
    is_land = "land" in str(card.get("type_line") or "").lower()
    mv = normalize_card(card).cmc if card else None
    entry = dict(card)
    entry.update(
        {
            "grp_id": gid,
            "name": card.get("name", f"Card {gid}"),
            "count": count,
            "cost": card.get("mana_cost", card.get("cost", "")),
            "mv": mv,
            "land": is_land,
            "colors": _card_colors(card),
            "type_line": card.get("type_line", ""),
            "oracle_text": card.get("oracle_text", ""),
            "is_basic": False,
        }
    )
    if entry.get("gih_wr") is None:
        gih = _extract_gih_wr(card)
        if gih is not None:
            entry["gih_wr"] = gih
    return entry


def deck_preview(plan: dict, event: str) -> dict:
    raw_cards = list(plan.get("cards") or [])
    all_pool = {c["grp_id"]: c for c in raw_cards if c.get("grp_id") is not None}
    nonbasic_cards = [c for c in raw_cards if not _is_basic_card(c)]
    nonbasic_pool = {c["grp_id"]: c for c in nonbasic_cards if c.get("grp_id") is not None}
    nonbasic_counts = Counter(c["grp_id"] for c in nonbasic_cards if c.get("grp_id") is not None)
    pool_entries = [_enrich_pool_entry(card, nonbasic_counts[gid]) for gid, card in nonbasic_pool.items()]
    pool_size = sum(nonbasic_counts.values())

    options = []
    seen = set()
    for build in [plan["build"], *plan.get("options", [])]:
        kept: Counter = Counter()
        for entry in build.get("main_deck", []):
            kept[entry["grp_id"]] += entry["count"]
        basics = {k: v for k, v in (build.get("basic_lands") or {}).items() if v}
        identity = (tuple(sorted(kept.items())), tuple(sorted(basics.items())))
        if identity in seen:
            continue
        seen.add(identity)

        rows, cuts, curve = [], [], Counter()
        lands = sum(basics.values())
        pip_counts = {c: 0 for c in COLOR_ORDER}
        kept_expanded: list[dict[str, Any]] = []
        kept_spells: list[dict[str, Any]] = []
        gih_values: list[float] = []
        creature_count = 0
        removal_count = 0

        for gid, count in kept.items():
            card = all_pool.get(gid, {})
            is_land = "land" in str(card.get("type_line") or "").lower()
            is_basic = _is_basic_card(card)
            mv = normalize_card(card).cmc if card else None
            gih_wr = _extract_gih_wr(card) if card else None
            colors = _card_colors(card) if card else []
            rows.append(
                {
                    "grp_id": gid,
                    "name": card.get("name", f"Card {gid}"),
                    "count": count,
                    "cost": card.get("mana_cost", ""),
                    "mv": mv,
                    "land": is_land,
                    "colors": colors,
                    "type_line": card.get("type_line", ""),
                    "gih_wr": gih_wr,
                    "oracle_text": card.get("oracle_text", ""),
                    "is_basic": is_basic,
                }
            )
            if card:
                for _ in range(count):
                    kept_expanded.append(card)
                    if gih_wr is not None:
                        gih_values.append(gih_wr)
                if not is_land:
                    for _ in range(count):
                        kept_spells.append(card)
                    card_pips = _card_pip_counts(card.get("mana_cost", ""))
                    for color, pips in card_pips.items():
                        pip_counts[color] += pips * count
                    if _is_creature(card):
                        creature_count += count
                    if _role_removal(card):
                        removal_count += count
            if is_land:
                lands += count
            elif mv is not None:
                curve[str(min(7, int(mv)))] += count

        rows.sort(key=lambda r: (r["land"], r["mv"] or 0, r["name"]))
        rows.extend(
            {
                "grp_id": None,
                "name": BASICS.get(c, c),
                "count": n,
                "cost": "",
                "mv": 0.0,
                "land": True,
                "colors": [c],
                "type_line": f"Basic Land — {BASICS.get(c, c)}",
                "gih_wr": None,
                "oracle_text": f"{{T}}: Add {{{c}}}.",
                "is_basic": True,
            }
            for c, n in basics.items()
        )

        reasons = {c.get("grp_id"): c.get("reason", "") for c in (build.get("cuts") or [])}
        cut_cards: list[dict[str, Any]] = []
        for gid, card in nonbasic_pool.items():
            count = nonbasic_counts[gid] - kept[gid]
            if count > 0:
                cut_cards.append(card)
                cuts.append(
                    {
                        "grp_id": gid,
                        "name": card.get("name", f"Card {gid}"),
                        "count": count,
                        "reason": reasons.get(gid, ""),
                        "colors": _card_colors(card),
                        "type_line": card.get("type_line", ""),
                        "gih_wr": _extract_gih_wr(card),
                        "oracle_text": card.get("oracle_text", ""),
                        "is_basic": False,
                    }
                )

        quality = build.get("quality") or {}
        if quality.get("colors"):
            main_set = [c for c in COLOR_ORDER if c in str(quality["colors"]).upper()]
            splash_colors = [
                c for c in COLOR_ORDER if c in str(quality.get("splash") or "").upper() and c not in main_set
            ]
            main_colors = sorted(main_set, key=lambda c: (-pip_counts[c], COLOR_ORDER.index(c)))
        else:
            inferred_main, inferred_splash = _color_roles(kept_spells)
            main_colors = sorted(inferred_main, key=lambda c: (-pip_counts[c], COLOR_ORDER.index(c)))
            splash_colors = [c for c in inferred_splash if c not in main_colors]
            if not main_colors and basics:
                main_colors = sorted(
                    (c for c in basics if c in COLOR_ORDER),
                    key=lambda c: (-basics[c], COLOR_ORDER.index(c)),
                )[:2]

        avg_gih_wr = round(sum(gih_values) / len(gih_values), 4) if gih_values else None
        synergy_pairs = _synergy_pairs(kept_expanded)
        label = _infer_label(
            main_colors,
            splash_colors,
            quality,
            kept_spells,
            creature_count,
            removal_count,
        )
        land_split_note = _build_land_split_note(
            basics, main_colors, splash_colors, kept_expanded, cut_cards, lands
        )

        options.append(
            {
                "recommended": not options,
                "label": label,
                "colors": main_colors,
                "splash_colors": splash_colors,
                "basic_lands": dict(basics),
                "avg_gih_wr": avg_gih_wr,
                "creature_count": creature_count,
                "removal_count": removal_count,
                "synergy_pairs": synergy_pairs,
                "pip_counts": pip_counts,
                "land_split_note": land_split_note,
                "cards": rows,
                "cuts": cuts,
                "total": sum(kept.values()) + sum(basics.values()),
                "lands": lands,
                "curve": dict(curve),
                "plan": build.get("plan", ""),
            }
        )
        if len(options) == 3:
            break
    return {
        "event": event,
        "source": plan.get("source", ""),
        "pool": pool_entries,
        "pool_size": pool_size,
        "options": options,
    }
