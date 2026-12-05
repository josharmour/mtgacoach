"""Grounded Deck Coach review & tuning engine (legality + curve + collection + recent losses).

Produces concrete, verified deck changes (Swap Commander, Cut -> Add, Cut, Add)
that can be staged directly into the active deck in place via DeckEditorDialog.
Always runs deterministic legality and structure checks locally, then invokes
the strategic thinking backend (thinking ON) when available to diagnose recent
losses and propose format-legal, collection-aware improvements.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any

from arenamcp.deck_legality import (
    COMPETITIVE_BRAWL_BANNED_AS_COMMANDER,
    COMPETITIVE_BRAWL_BANNED_CARDS,
    LegalityReport,
    _explicit_color_identity,
    _is_legal_brawl_commander_candidate,
    _is_unlimited_copy_card,
    canonical_format,
    check_deck_legality,
    format_display_name,
    get_active_banlists,
    normalize_card_name,
)

logger = logging.getLogger(__name__)

_JSON_BLOCK_RE = re.compile(r"\{[\s\S]*\}")

DECK_TUNE_SYSTEM_PROMPT = """You are an expert Magic: The Gathering Arena deck doctor and competitive deck tuner.
Your job is to diagnose why the player's deck is losing and propose concrete, format-legal card changes.

Rules:
1. Ground every diagnosis in the supplied decklist, format rules, Verified Legality Status, Commander Color Identity, card mana costs/CI/oracle text, Compiled Deck Strategy (when provided), and recent loss context. Never fabricate match events, card colors, or card text.
2. Trust the deterministic Verified Legality Status and Commander Color Identity lines as ground truth: if Verified Legality Status is LEGAL, do NOT invent legality or color-identity violations.
3. Read the Compiled Deck Strategy and commander/spell oracle text BEFORE judging land counts or spell counts. Respect intentional combo, seek, cascade, or companion deck-building constraints (such as 95+ land seek/Caldera Breaker combos, Tibalt's Trickery, or Treasure Hunt): never call an intentional combo deck "unplayable" for its core gimmick, and never recommend changes that break the combo constraint.
4. Respect the target format strictly (100-card singleton + commander color identity + Competitive Brawl banned-as-commander list for Competitive Brawl; 60-card 4-of for Standard/Historic/Pioneer/Alchemy/Timeless).
5. When "owned_only" is true, prefer cards from the player's owned pool or widely owned staples/basic lands; never suggest cards banned in the target format.
6. Return ONLY a single valid JSON object with this exact schema:
{
  "diagnosis": "2-3 concise sentences explaining the deck's actual game plan compatibility, curve/land quality, or matchup weaknesses.",
  "changes": [
    {
      "kind": "swap" | "cut" | "add" | "swap_commander",
      "pile": "main" | "sideboard" | "command_zone",
      "cut_card": "Exact card name to cut (or empty for add)",
      "add_card": "Exact card name to add (or empty for cut)",
      "count": 1,
      "reason": "One concise sentence explaining why this improves win rate."
    }
  ]
}
Propose 0 to 8 focused, strategy-compatible changes (utility/fixing lands, interaction, or upgrades that preserve the deck's core plan)."""


def _extract_pile(deck: dict[str, Any], key: str) -> list[tuple[int, int]]:
    out: list[tuple[int, int]] = []
    for entry in deck.get(key) or []:
        if isinstance(entry, dict):
            gid = int(entry.get("grp_id") or entry.get("cardId") or 0)
            qty = int(entry.get("count") or entry.get("quantity") or 1)
        elif isinstance(entry, (tuple, list)) and len(entry) >= 2:
            gid, qty = int(entry[0]), int(entry[1])
        else:
            gid, qty = int(entry or 0), 1
        if gid > 0 and qty > 0:
            out.append((gid, qty))
    return out


def _lookup_by_id(card_db: Any, grp_id: int) -> Any:
    if card_db is None:
        return None
    getter = getattr(card_db, "get_card_by_arena_id", None)
    if not callable(getter):
        return None
    try:
        return getter(int(grp_id))
    except Exception:
        return None


def _lookup_by_name(card_db: Any, name: str) -> Any:
    if card_db is None or not str(name or "").strip():
        return None
    getter = getattr(card_db, "get_card_by_name", None)
    if not callable(getter):
        return None
    try:
        return getter(str(name).strip())
    except Exception:
        return None


def _format_card_ci_label(info: Any) -> str:
    ci = _explicit_color_identity(info)
    if ci is None:
        return ""
    if not ci:
        return "C"
    order = {"W": 0, "U": 1, "B": 2, "R": 3, "G": 4}
    return ",".join(sorted(ci, key=lambda c: order.get(c, 9)))


def _format_card_detail_line(qty: int, name: str, info: Any, *, include_oracle: bool) -> str:
    if info is None:
        return f"{qty} {name}"
    type_line = " ".join(str(getattr(info, "type_line", "") or "").split())
    if "basic" in type_line.lower() and "land" in type_line.lower():
        return f"{qty} {name}"
    meta_parts: list[str] = []
    mana_cost = " ".join(str(getattr(info, "mana_cost", "") or "").split())
    if mana_cost:
        meta_parts.append(mana_cost)
    ci_label = _format_card_ci_label(info)
    if ci_label:
        meta_parts.append(f"CI: {ci_label}")
    if type_line:
        meta_parts.append(type_line)
    line = f"{qty} {name}"
    if meta_parts:
        line += f" ({'; '.join(meta_parts)})"
    if include_oracle:
        oracle = " ".join(str(getattr(info, "oracle_text", "") or "").split())
        if oracle:
            line += f" — {oracle[:240]}"
    return line


def summarize_deck_structure(deck: dict[str, Any], card_db: Any = None) -> dict[str, Any]:
    """Compute land count, spell count, curve, commander CI, and grounded card lines."""
    main = _extract_pile(deck, "main")
    sideboard = _extract_pile(deck, "sideboard")
    command_zone = _extract_pile(deck, "command_zone")

    lands = 0
    nonlands = 0
    cmc_sum = 0.0
    curve = {"0-1": 0, "2": 0, "3": 0, "4": 0, "5+": 0}
    main_lines: list[str] = []
    cmd_lines: list[str] = []
    sb_lines: list[str] = []
    cmd_ci: set[str] = set()
    cmd_has_ci = bool(command_zone)

    for gid, qty in command_zone:
        info = _lookup_by_id(card_db, gid)
        name = str(getattr(info, "name", "") or f"#{gid}")
        ci = _explicit_color_identity(info)
        if ci is None:
            cmd_has_ci = False
        else:
            cmd_ci |= ci
        cmd_lines.append(_format_card_detail_line(qty, name, info, include_oracle=True))

    nonbasic_detailed = 0
    for gid, qty in main:
        info = _lookup_by_id(card_db, gid)
        name = str(getattr(info, "name", "") or f"#{gid}")
        type_line = str(getattr(info, "type_line", "") or "")
        cmc = float(getattr(info, "cmc", 0.0) or 0.0)
        is_basic = "basic" in type_line.lower() and "land" in type_line.lower()
        include_oracle = not is_basic and nonbasic_detailed < 60
        if not is_basic:
            nonbasic_detailed += 1
        main_lines.append(_format_card_detail_line(qty, name, info, include_oracle=include_oracle))
        if "land" in type_line.lower():
            lands += qty
        else:
            nonlands += qty
            cmc_sum += cmc * qty
            if cmc <= 1:
                curve["0-1"] += qty
            elif cmc <= 2:
                curve["2"] += qty
            elif cmc <= 3:
                curve["3"] += qty
            elif cmc <= 4:
                curve["4"] += qty
            else:
                curve["5+"] += qty

    for gid, qty in sideboard:
        info = _lookup_by_id(card_db, gid)
        name = str(getattr(info, "name", "") or f"#{gid}")
        sb_lines.append(_format_card_detail_line(qty, name, info, include_oracle=True))

    order = {"W": 0, "U": 1, "B": 2, "R": 3, "G": 4}
    avg_cmc = round(cmc_sum / nonlands, 2) if nonlands > 0 else 0.0
    return {
        "total_cards": lands + nonlands + sum(q for _, q in command_zone),
        "lands": lands,
        "nonlands": nonlands,
        "avg_cmc": avg_cmc,
        "curve": curve,
        "has_commander": bool(command_zone),
        "commander_color_identity": (
            sorted(cmd_ci, key=lambda c: order.get(c, 9)) if (command_zone and cmd_has_ci) else []
        ),
        "commander_has_known_ci": bool(command_zone and cmd_has_ci),
        "commander_lines": cmd_lines,
        "main_lines": main_lines,
        "sideboard_lines": sb_lines,
    }


def _deterministic_legality_changes(report: LegalityReport) -> list[dict[str, Any]]:
    """Convert deterministic legality findings into immediately actionable change rows."""
    changes: list[dict[str, Any]] = []
    for idx, swap in enumerate(report.suggested_commander_swaps[:3]):
        changes.append(
            {
                "kind": "swap_commander",
                "pile": "command_zone",
                "cut_card": swap["replaces_name"],
                "cut_grp_id": int(swap["replaces_grp_id"]),
                "add_card": swap["name"],
                "add_grp_id": int(swap["grp_id"]),
                "count": 1,
                "reason": (
                    f"{swap['replaces_name']} is banned as commander in {report.format_label}; "
                    f"promote {swap['name']} from your 99 and move {swap['replaces_name']} into the main deck."
                ),
                "owned": True,
                "rarity": "",
                "wildcard_cost": 0,
                "source": "legality",
                # Only pre-check the first commander swap so mutually exclusive options don't stack.
                "default_checked": idx == 0,
            }
        )
    for issue in report.issues:
        if issue.code in ("banned", "not_legal", "color_identity") and issue.card_name:
            changes.append(
                {
                    "kind": "cut",
                    "pile": issue.pile or "main",
                    "cut_card": issue.card_name,
                    "cut_grp_id": int(issue.grp_id or 0),
                    "add_card": "",
                    "add_grp_id": 0,
                    "count": max(1, int(getattr(issue, "count", 1) or 1)),
                    "reason": issue.message,
                    "owned": True,
                    "rarity": "",
                    "wildcard_cost": 0,
                    "source": "legality",
                    "default_checked": True,
                }
            )
        elif issue.code == "copy_limit" and issue.card_name:
            is_brawl_fmt = report.format_key in {"competitive_brawl", "brawl", "standardbrawl"}
            is_restricted_msg = "restricted" in str(issue.message or "").lower()
            max_allowed = 1 if (is_brawl_fmt or is_restricted_msg) else 4
            cut_count = max(
                1, int(getattr(issue, "count", max_allowed + 1) or (max_allowed + 1)) - max_allowed
            )
            changes.append(
                {
                    "kind": "cut",
                    "pile": issue.pile or "main",
                    "cut_card": issue.card_name,
                    "cut_grp_id": int(issue.grp_id or 0),
                    "add_card": "",
                    "add_grp_id": 0,
                    "count": cut_count,
                    "reason": issue.message,
                    "owned": True,
                    "rarity": "",
                    "wildcard_cost": 0,
                    "source": "legality",
                    "default_checked": True,
                }
            )
    return changes


def _deck_name_map(deck: dict[str, Any], card_db: Any) -> dict[str, tuple[int, str, str, int]]:
    """Map normalized card name -> (grp_id, display_name, pile, total_qty_in_pile) for cards in deck."""
    found: dict[str, tuple[int, str, str, int]] = {}
    for pile in ("command_zone", "main", "sideboard", "companions"):
        for gid, qty in _extract_pile(deck, pile):
            info = _lookup_by_id(card_db, gid)
            name = str(getattr(info, "name", "") or f"#{gid}")
            norm = normalize_card_name(name)
            if norm in found:
                prev_gid, prev_name, prev_pile, prev_qty = found[norm]
                if prev_pile == pile:
                    found[norm] = (prev_gid, prev_name, prev_pile, prev_qty + qty)
            else:
                found[norm] = (gid, name, pile, qty)
    return found


def _deck_total_copies_by_name(deck: dict[str, Any], card_db: Any) -> dict[str, int]:
    totals: dict[str, int] = {}
    for pile in ("command_zone", "main", "sideboard", "companions"):
        for gid, qty in _extract_pile(deck, pile):
            info = _lookup_by_id(card_db, gid)
            name = str(getattr(info, "name", "") or f"#{gid}")
            norm = normalize_card_name(name)
            totals[norm] = totals.get(norm, 0) + qty
    return totals


def _owned_copies_by_name(
    collection: dict[int, int] | None,
    card_db: Any,
    target_norm: str,
    fallback_gid: int = 0,
) -> tuple[int, int]:
    """Return (owned_copies, preferred_grp_id) across printings matching target_norm."""
    col = collection or {}
    if fallback_gid and int(col.get(fallback_gid, 0)) > 0:
        return (int(col.get(fallback_gid, 0)), int(fallback_gid))
    if not col or card_db is None:
        return (int(col.get(fallback_gid, 0)) if fallback_gid else 0, int(fallback_gid))
    best_gid = int(fallback_gid)
    best_owned = int(col.get(fallback_gid, 0)) if fallback_gid else 0
    for gid, qty in col.items():
        if qty <= 0:
            continue
        info = _lookup_by_id(card_db, gid)
        if info is None:
            continue
        if normalize_card_name(getattr(info, "name", "")) == target_norm:
            if qty > best_owned:
                best_owned = int(qty)
                best_gid = int(gid)
    return (best_owned, best_gid)


def _extract_json_object(text: str) -> dict[str, Any] | None:
    raw = str(text or "").strip()
    if not raw:
        return None
    # Strip markdown fences if present
    if raw.startswith("```"):
        raw = re.sub(r"^```[a-zA-Z]*\s*", "", raw)
        raw = re.sub(r"\s*```$", "", raw).strip()
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass
    match = _JSON_BLOCK_RE.search(raw)
    if match:
        try:
            parsed = json.loads(match.group(0))
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            return None
    return None


def _build_owned_candidate_hint(
    deck: dict[str, Any],
    collection: dict[int, int] | None,
    card_db: Any,
    format_key: str,
    limit: int = 40,
) -> list[str]:
    """Sample a small set of relevant owned cards matching commander color identity."""
    if not collection or card_db is None:
        return []
    in_deck = set(_deck_name_map(deck, card_db))
    cmd_colors: set[str] = set()
    is_brawl = format_key in {"competitive_brawl", "brawl", "standardbrawl"}
    if is_brawl:
        for gid, _qty in _extract_pile(deck, "command_zone"):
            info = _lookup_by_id(card_db, gid)
            ci = getattr(info, "color_identity", None) or getattr(info, "colors", None) or []
            cmd_colors.update(str(c).upper() for c in ci)

    picks: list[str] = []
    seen: set[str] = set()
    for gid, qty in collection.items():
        if qty <= 0:
            continue
        info = _lookup_by_id(card_db, gid)
        if info is None:
            continue
        name = str(getattr(info, "name", "") or "").strip()
        if not name:
            continue
        norm = normalize_card_name(name)
        if norm in in_deck or norm in seen:
            continue
        type_line = str(getattr(info, "type_line", "") or "").lower()
        if "basic" in type_line and "land" in type_line:
            continue
        if is_brawl and cmd_colors:
            ci = {
                str(c).upper()
                for c in (getattr(info, "color_identity", None) or getattr(info, "colors", None) or [])
            }
            if ci and not ci.issubset(cmd_colors):
                continue
        rarity = str(getattr(info, "rarity", "") or "").lower()
        if rarity in ("rare", "mythic", "uncommon"):
            seen.add(norm)
            picks.append(name)
            if len(picks) >= limit:
                break
    return picks


def build_tune_prompt(
    deck: dict[str, Any],
    *,
    legality_report: LegalityReport,
    structure: dict[str, Any],
    recent_losses: list[dict[str, Any]] | None = None,
    wildcards: dict[str, int] | None = None,
    owned_sample: list[str] | None = None,
    goal: str = "",
    owned_only: bool = True,
) -> str:
    """Build a compact, grounded user prompt for strategic deck tuning."""
    lines = [
        f"Deck Name: {deck.get('name') or 'Unnamed Deck'}",
        f"Target Format: {legality_report.format_label}",
        f"Owned-only preference: {'YES (prefer cards owned or 0 wildcards)' if owned_only else 'NO (wildcards allowed)'}",
    ]
    if goal.strip():
        lines.append(f"Player Goal: {goal.strip()}")
    if wildcards:
        wc_str = ", ".join(
            f"{int(wildcards.get(r, 0))} {r}" for r in ("common", "uncommon", "rare", "mythic")
        )
        lines.append(f"Player Wildcards: {wc_str}")

    lines.append(
        f"Structure: {structure['total_cards']} cards "
        f"({structure['lands']} lands, {structure['nonlands']} spells, avg MV {structure['avg_cmc']}), "
        f"curve {structure['curve']}"
    )
    if structure.get("commander_has_known_ci"):
        ci_vals = structure.get("commander_color_identity") or []
        lines.append(f"Commander Color Identity: {', '.join(ci_vals) if ci_vals else 'Colorless (C)'}")
    if legality_report.legal:
        lines.append(
            f"Verified Legality Status: LEGAL in {legality_report.format_label} "
            "(0 legality or color-identity violations — treat as ground truth; DO NOT invent legality or color-identity errors)."
        )
    else:
        lines.append(
            f"Verified Legality Status: ILLEGAL in {legality_report.format_label}. Fix ONLY these verified issues:"
        )
        for issue in legality_report.issues:
            lines.append(f"- {issue.message}")
    if legality_report.suggested_commander_swaps:
        swaps = ", ".join(s["name"] for s in legality_report.suggested_commander_swaps[:5])
        lines.append(f"Legal Commanders already in the 99: {swaps}")

    strategy_raw = deck.get("strategy")
    report = (strategy_raw.get("report") if isinstance(strategy_raw, dict) else None) or deck.get(
        "strategy_report"
    )
    if isinstance(report, dict) and any(
        report.get(k) for k in ("archetype", "summary", "primary_plan", "backup_plan", "mechanisms")
    ):
        lines.append(
            "Compiled Deck Strategy / Game Plan (respect this plan and its deck-building constraints):"
        )
        if report.get("archetype"):
            lines.append(f"- Archetype: {' '.join(str(report['archetype']).split())[:160]}")
        if report.get("summary"):
            lines.append(f"- Summary: {' '.join(str(report['summary']).split())[:360]}")
        if report.get("primary_plan"):
            lines.append(f"- Primary Plan: {' '.join(str(report['primary_plan']).split())[:360]}")
        if report.get("backup_plan"):
            lines.append(f"- Backup Plan: {' '.join(str(report['backup_plan']).split())[:260]}")
        for mech in (report.get("mechanisms") or [])[:4]:
            if not isinstance(mech, dict):
                continue
            cards = ", ".join(str(c) for c in (mech.get("cards") or [])[:5])
            effect = " ".join(str(mech.get("effect") or "").split())[:220]
            if effect or cards:
                desc = f"- Mechanism ({cards}): {effect}" if cards else f"- Mechanism: {effect}"
                if mech.get("requires"):
                    reqs = "; ".join(" ".join(str(r).split()) for r in (mech.get("requires") or [])[:3])
                    desc += f" | Needs: {reqs}"
                if mech.get("avoid"):
                    avoids = "; ".join(" ".join(str(a).split()) for a in (mech.get("avoid") or [])[:3])
                    desc += f" | Avoid: {avoids}"
                lines.append(desc)

    if recent_losses:
        lines.append("Recent Loss Context:")
        for loss in recent_losses[:5]:
            opp = loss.get("opponent_colors") or "unknown colors"
            turns = loss.get("turns") or "?"
            note = str(loss.get("note") or "").strip()
            line = f"- Loss vs {opp} ({turns} turns)"
            if note:
                line += f": {note[:240]}"
            lines.append(line)

    if structure["commander_lines"]:
        lines.append("\nCommander:\n" + "\n".join(structure["commander_lines"]))
    lines.append("\nMain Deck:\n" + "\n".join(structure["main_lines"]))
    if structure["sideboard_lines"]:
        lines.append("\nSideboard:\n" + "\n".join(structure["sideboard_lines"]))
    if owned_sample:
        lines.append("\nSample Owned Cards Matching Color Identity:\n" + ", ".join(owned_sample))
    return "\n".join(lines)


def validate_tune_changes(
    raw_changes: list[dict[str, Any]],
    *,
    deck: dict[str, Any],
    legality_report: LegalityReport,
    card_db: Any = None,
    collection: dict[int, int] | None = None,
    wildcards: dict[str, int] | None = None,
    owned_only: bool = False,
) -> list[dict[str, Any]]:
    """Resolve and verify LLM-proposed changes against card_db, format rules, and collection."""
    in_deck = _deck_name_map(deck, card_db)
    total_copies = _deck_total_copies_by_name(deck, card_db)
    running_copies = dict(total_copies)
    running_pile_avail: dict[str, int] = {norm: qty for norm, (_gid, _disp, _pile, qty) in in_deck.items()}
    remaining_wc: dict[str, int] | None = (
        {str(k).lower(): max(0, int(v or 0)) for k, v in wildcards.items()}
        if isinstance(wildcards, dict)
        else None
    )
    is_brawl = legality_report.format_key in {"competitive_brawl", "brawl", "standardbrawl"}
    is_comp_brawl = legality_report.format_key == "competitive_brawl"
    fmt_rules = (get_active_banlists().get("formats") or {}).get(legality_report.format_key) or {}
    banned_set = {normalize_card_name(x) for x in (fmt_rules.get("banned") or [])}
    banned_as_cmd_set = {normalize_card_name(x) for x in (fmt_rules.get("banned_as_commander") or [])}
    restricted_set = {normalize_card_name(x) for x in (fmt_rules.get("restricted") or [])}
    if is_comp_brawl:
        banned_set |= set(COMPETITIVE_BRAWL_BANNED_CARDS)
        banned_as_cmd_set |= set(COMPETITIVE_BRAWL_BANNED_AS_COMMANDER)
    scryfall_fmt = {
        "standard": "standard",
        "alchemy": "alchemy",
        "historic": "historic",
        "pioneer": "pioneer",
        "timeless": "timeless",
        "brawl": "brawl",
        "standardbrawl": "standardbrawl",
        "competitive_brawl": "",
    }.get(legality_report.format_key, "")

    cmd_colors: set[str] = set()
    cmd_has_ci = bool(_extract_pile(deck, "command_zone"))
    cmd_norms: set[str] = set()
    for gid, _qty in _extract_pile(deck, "command_zone"):
        info = _lookup_by_id(card_db, gid)
        cmd_norms.add(normalize_card_name(str(getattr(info, "name", "") or f"#{gid}")))
        ci = _explicit_color_identity(info)
        if ci is None:
            cmd_has_ci = False
        else:
            cmd_colors |= ci

    deck_colors: set[str] = set(cmd_colors)
    if is_brawl:
        for gid, _qty in _extract_pile(deck, "main"):
            ci = _explicit_color_identity(_lookup_by_id(card_db, gid))
            if ci:
                deck_colors |= ci

    validated: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, str, str]] = set()
    has_swap_commander = False

    for raw in raw_changes:
        if not isinstance(raw, dict):
            continue
        kind = str(raw.get("kind") or "").strip().lower()
        if kind not in {"swap", "cut", "add", "swap_commander"}:
            continue
        pile = (
            str(raw.get("pile") or ("command_zone" if kind == "swap_commander" else "main")).strip().lower()
        )
        if pile not in {"main", "sideboard", "command_zone", "companions"}:
            pile = "main"
        cut_name = str(raw.get("cut_card") or "").strip()
        add_name = str(raw.get("add_card") or "").strip()
        reason = " ".join(str(raw.get("reason") or "").split())[:260]
        try:
            count = max(1, min(4, int(raw.get("count") or 1)))
        except (TypeError, ValueError):
            count = 1
        if is_brawl:
            count = 1

        cut_gid = 0
        norm_cut = ""
        if kind in {"cut", "swap", "swap_commander"}:
            norm_cut = normalize_card_name(cut_name)
            if norm_cut not in in_deck:
                continue
            cut_gid, cut_name, detected_pile, _initial_qty = in_deck[norm_cut]
            available_qty = running_pile_avail.get(norm_cut, 0)
            if kind == "swap_commander":
                if norm_cut not in cmd_norms:
                    continue
                pile = "command_zone"
            else:
                if available_qty <= 0:
                    continue
                pile = detected_pile
                count = min(count, available_qty)

        add_gid = 0
        norm_add = ""
        rarity = ""
        owned = True
        wildcard_cost = 0
        if kind in {"add", "swap", "swap_commander"}:
            norm_add = normalize_card_name(add_name)
            if not norm_add:
                continue
            if norm_add in banned_set:
                continue
            if kind == "swap_commander" and norm_add in banned_as_cmd_set:
                continue

            if kind == "swap_commander" and norm_add in in_deck:
                add_gid, add_name, _p, _q = in_deck[norm_add]
                info = _lookup_by_id(card_db, add_gid)
                owned = True
                wildcard_cost = 0
            else:
                info = _lookup_by_name(card_db, add_name)
                if info is None or not int(getattr(info, "arena_id", 0) or 0):
                    continue
                add_gid = int(getattr(info, "arena_id", 0))
                add_name = str(getattr(info, "name", add_name) or add_name)

            if info is None:
                continue
            rarity = str(getattr(info, "rarity", "") or "").lower()

            # Check Scryfall format legality when populated
            legalities = getattr(info, "legalities", None) or {}
            if scryfall_fmt:
                status = str(legalities.get(scryfall_fmt) or "").lower()
                if status in ("banned", "not_legal"):
                    continue
            elif is_comp_brawl and isinstance(legalities, dict):
                if str(legalities.get("brawl") or "").lower() == "not_legal":
                    continue

            if kind == "swap_commander":
                if not _is_legal_brawl_commander_candidate(info):
                    continue
                add_ci = _explicit_color_identity(info)
                if deck_colors and (add_ci is None or not deck_colors.issubset(add_ci)):
                    continue
            else:
                unlimited = _is_unlimited_copy_card(info, norm_add)
                existing_copies = running_copies.get(norm_add, 0)
                if is_brawl and not unlimited and existing_copies >= 1:
                    continue
                if not is_brawl and not unlimited:
                    is_restricted = norm_add in restricted_set or (
                        bool(scryfall_fmt)
                        and isinstance(legalities, dict)
                        and str(legalities.get(scryfall_fmt) or "").lower() == "restricted"
                    )
                    max_copies = 1 if is_restricted else 4
                    room = max_copies - existing_copies
                    if room <= 0:
                        continue
                    count = min(count, room)
                if is_brawl and cmd_has_ci:
                    add_ci = _explicit_color_identity(info)
                    if add_ci and not add_ci.issubset(cmd_colors):
                        continue

            if collection is not None and not (kind == "swap_commander" and norm_add in in_deck):
                if _is_unlimited_copy_card(info, norm_add):
                    owned = True
                    wildcard_cost = 0
                else:
                    owned_copies, best_gid = _owned_copies_by_name(collection, card_db, norm_add, add_gid)
                    if best_gid:
                        add_gid = best_gid
                    existing_need = running_copies.get(norm_add, 0)
                    shortfall = max(0, existing_need + count - owned_copies)
                    wildcard_cost = min(count, shortfall)
                    owned = wildcard_cost == 0
                if owned_only and wildcard_cost > 0:
                    continue
                if wildcard_cost > 0 and remaining_wc is not None and rarity in remaining_wc:
                    if remaining_wc[rarity] < wildcard_cost:
                        continue

        dedup_key = (kind, normalize_card_name(cut_name), normalize_card_name(add_name))
        if dedup_key in seen_keys:
            continue
        seen_keys.add(dedup_key)

        # Commit running batch state for cumulative validation across subsequent proposals
        if kind in {"cut", "swap"} and norm_cut:
            running_pile_avail[norm_cut] = max(0, running_pile_avail.get(norm_cut, 0) - count)
            running_copies[norm_cut] = max(0, running_copies.get(norm_cut, 0) - count)
        if kind in {"add", "swap"} and norm_add:
            running_copies[norm_add] = running_copies.get(norm_add, 0) + count
        if wildcard_cost > 0 and remaining_wc is not None and rarity in remaining_wc:
            remaining_wc[rarity] = max(0, remaining_wc[rarity] - wildcard_cost)

        default_checked = True
        if kind == "swap_commander":
            default_checked = not has_swap_commander
            has_swap_commander = True
        validated.append(
            {
                "kind": kind,
                "pile": pile,
                "cut_card": cut_name,
                "cut_grp_id": int(cut_gid),
                "add_card": add_name,
                "add_grp_id": int(add_gid),
                "count": count,
                "reason": reason or "Improves deck consistency and matchup coverage.",
                "owned": bool(owned),
                "rarity": rarity,
                "wildcard_cost": int(wildcard_cost),
                "source": "coach",
                "default_checked": default_checked,
            }
        )
    return validated


def apply_tune_changes(
    piles: dict[str, dict[int, int]],
    changes: list[dict[str, Any]],
) -> dict[str, dict[int, int]]:
    """Apply accepted tune changes in place onto editable pile count maps.

    Returns a new ``{pile: {grp_id: count}}`` dict without mutating the input.
    """
    updated: dict[str, dict[int, int]] = {
        pile: dict(piles.get(pile) or {}) for pile in ("command_zone", "main", "sideboard", "companions")
    }
    for change in changes:
        kind = str(change.get("kind") or "").lower()
        pile = str(change.get("pile") or "main").lower()
        if pile not in updated:
            pile = "main"
        count = max(1, int(change.get("count") or 1))
        cut_gid = int(change.get("cut_grp_id") or 0)
        add_gid = int(change.get("add_grp_id") or 0)

        if kind == "swap_commander":
            if not add_gid:
                continue
            # Never drop any card currently in command_zone: return displaced commander(s) to main.
            for existing_cmd in list(updated["command_zone"]):
                if existing_cmd != add_gid:
                    del updated["command_zone"][existing_cmd]
                    updated["main"][existing_cmd] = updated["main"].get(existing_cmd, 0) + 1
            # If promoted from main, pull 1 copy out of main so total stays constant.
            if updated["main"].get(add_gid, 0) > 0:
                updated["main"][add_gid] -= 1
                if updated["main"][add_gid] <= 0:
                    del updated["main"][add_gid]
            updated["command_zone"] = {add_gid: 1}
            continue

        if kind in {"cut", "swap"} and cut_gid:
            cur = updated[pile].get(cut_gid, 0)
            if cur > 0:
                actual_cut = min(cur, count)
                nxt = cur - actual_cut
                if nxt <= 0:
                    del updated[pile][cut_gid]
                else:
                    updated[pile][cut_gid] = nxt
                if kind == "swap":
                    count = actual_cut
            elif kind == "swap":
                # Nothing left to cut (e.g. already cut): don't bloat deck by adding anyway.
                continue

        if kind in {"add", "swap"} and add_gid:
            updated[pile][add_gid] = updated[pile].get(add_gid, 0) + count

    return updated


def tune_deck(
    deck: dict[str, Any],
    *,
    format_name: str = "",
    goal: str = "",
    owned_only: bool = True,
    card_db: Any = None,
    collection: dict[int, int] | None = None,
    wildcards: dict[str, int] | None = None,
    recent_losses: list[dict[str, Any]] | None = None,
    llm_backend: Any = None,
) -> dict[str, Any]:
    """Run deterministic legality/structure checks plus optional strategic Coach tuning."""
    fmt_input = format_name or str(deck.get("format") or "")
    legality = check_deck_legality(deck, format_name=fmt_input, card_db=card_db)
    structure = summarize_deck_structure(deck, card_db=card_db)
    det_changes = _deterministic_legality_changes(legality)

    diagnosis_parts: list[str] = []
    if not legality.legal:
        diagnosis_parts.append(
            f"Found {len(legality.issues)} legality issue(s) for {legality.format_label}: "
            + "; ".join(legality.summary_lines()[:3])
        )

    llm_changes: list[dict[str, Any]] = []
    llm_error = ""
    if llm_backend is not None:
        owned_sample = _build_owned_candidate_hint(deck, collection, card_db, legality.format_key)
        user_prompt = build_tune_prompt(
            deck,
            legality_report=legality,
            structure=structure,
            recent_losses=recent_losses,
            wildcards=wildcards,
            owned_sample=owned_sample,
            goal=goal,
            owned_only=owned_only,
        )
        try:
            from arenamcp.backend_health import is_backend_error_text

            # Strategic call: keep thinking ON on current-strategic per AGENTS.md,
            # while marking interactive=True so user-clicked tuning is never skipped on brief degraded health.
            options: dict[str, Any] = {
                "temperature": 0.2,
                "max_tokens": 3500,
                "enable_thinking": True,
                "reasoning_effort": "medium",
                "background": False,
                "interactive": True,
                "thinking_token_budget": 1536,
                "call_class": "background.deck_study",
            }
            try:
                raw = llm_backend.complete(DECK_TUNE_SYSTEM_PROMPT, user_prompt, **options)
            except TypeError:
                raw = llm_backend.complete(DECK_TUNE_SYSTEM_PROMPT, user_prompt)
            if is_backend_error_text(raw):
                llm_error = f"Coach review unavailable ({str(raw)[:140]}); showing local legality and structure checks."
            else:
                parsed = _extract_json_object(raw)
                if parsed is not None:
                    diag = str(parsed.get("diagnosis") or "").strip()
                    if diag:
                        diagnosis_parts.append(diag)
                    raw_changes = parsed.get("changes")
                    if isinstance(raw_changes, list):
                        llm_changes = validate_tune_changes(
                            raw_changes,
                            deck=deck,
                            legality_report=legality,
                            card_db=card_db,
                            collection=collection,
                            wildcards=wildcards,
                            owned_only=owned_only,
                        )
                else:
                    llm_error = (
                        "Coach returned an unreadable tuning response; showing deterministic checks only."
                    )
        except Exception as exc:
            logger.warning("Deck tune LLM review failed: %s", exc)
            llm_error = f"Coach review unavailable ({exc}); showing local legality and structure checks."

    # Merge deterministic legality fixes first, then verified LLM proposals without duplicates.
    merged: list[dict[str, Any]] = list(det_changes)
    has_default_cmd_swap = any(
        c["kind"] == "swap_commander" and c.get("default_checked", True) for c in merged
    )
    seen = {
        (c["kind"], normalize_card_name(c["cut_card"]), normalize_card_name(c["add_card"])) for c in merged
    }
    for c in llm_changes:
        key = (c["kind"], normalize_card_name(c["cut_card"]), normalize_card_name(c["add_card"]))
        if key not in seen:
            seen.add(key)
            if c["kind"] == "swap_commander" and has_default_cmd_swap:
                c = {**c, "default_checked": False}
            elif c["kind"] == "swap_commander":
                has_default_cmd_swap = True
            merged.append(c)

    if not diagnosis_parts:
        diagnosis_parts.append(
            f"{deck.get('name') or 'This deck'} has {structure['total_cards']} cards "
            f"({structure['lands']} lands, {structure['nonlands']} spells, avg MV {structure['avg_cmc']})."
        )

    return {
        "ok": True,
        "deck_id": str(deck.get("deck_id") or ""),
        "deck_name": str(deck.get("name") or ""),
        "format_key": legality.format_key or canonical_format(fmt_input),
        "format_label": legality.format_label or format_display_name(canonical_format(fmt_input)),
        "legal": legality.legal,
        "legality_issues": legality.summary_lines(),
        "structure": {
            "total_cards": structure["total_cards"],
            "lands": structure["lands"],
            "nonlands": structure["nonlands"],
            "avg_cmc": structure["avg_cmc"],
            "curve": structure["curve"],
        },
        "diagnosis": " ".join(diagnosis_parts),
        "changes": merged,
        "warning": llm_error,
    }


__all__ = [
    "DECK_TUNE_SYSTEM_PROMPT",
    "apply_tune_changes",
    "build_tune_prompt",
    "summarize_deck_structure",
    "tune_deck",
    "validate_tune_changes",
]
