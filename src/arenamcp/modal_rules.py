"""Pure MTG rules helpers for modal spell costs, discard-value evaluation, and X-cost bounds."""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any

_HTML_TAG_RE = re.compile(r"<[^>]+>")
_MODE_PREFIX_RE = re.compile(r"^\s*mode\s+\d+\s*:\s*", re.IGNORECASE)
_TIERED_COST_PREFIX_RE = re.compile(r"^[^—–\n]{1,40}?\s*[—–]\s*((?:\{[^}]+\})+)\s*[—–]\s*")
_SPREE_COST_PREFIX_RE = re.compile(r"^\+\s*((?:\{[^}]+\})+)\s*[—–-]\s*")

_LASTING_DISCARD_VALUE_RE = re.compile(
    r"\byou gain \d+ life\b"
    r"|\bgains? \d+ life\b"
    r"|\bdraws? (?:a|an|\d+|two|three|x) cards?\b"
    r"|\b(?:scry|surveil) \d+\b"
    r"|\bdeals? \d+ damage\b"
    r"|\bcreates? (?:a|an|\d+|two|three) [^.]*\btokens?\b"
    r"|\bcreates? a (?:treasure|food|clue|map)\b"
    r"|\bputs? (?:a|an|\d+|\w+) \+1/\+1 counters?\b"
    r"|\b(?:destroy|exile) target\b"
    r"|\breturn target [^.]* to [^.]*\bhand\b"
    r"|\bcounter target\b"
    r"|\bsearch your library\b"
    r"|\badd \{"
    r"|\b(?:connive|explore|investigate)\b",
    re.IGNORECASE,
)
_TEMPORARY_PROTECTION_RE = re.compile(
    r"\b(?:hexproof|shroud|indestructible|protection from|phases? out)\b",
    re.IGNORECASE,
)
_ARENA_MANA = re.compile(r"\{(o[^{}]*)\}")
_DASHES = str.maketrans({"\u2212": "-", "\u2013": "-"})
_LOYALTY_COST_RE = re.compile(r"(?<![\w/])([+-](?:\d+|x)|0(?=\s*:))(?![\w/])")


def _arena_symbols(group: str) -> str:
    """Arena's '{o1o(U/R)o(U/R)}' -> '{1}{U/R}{U/R}'."""
    symbols = re.findall(r"o(\([^)]*\)|\d+|[A-Za-z])", group)
    return "".join("{" + s.strip("()") + "}" for s in symbols) if symbols else "{" + group + "}"


def clean_rules_text(text: str, name: str = "") -> str:
    """Arena localization text as players read it: no markup, {2} not {o2}."""
    text = re.sub(r"<[^>]*>", "", text or "")
    text = _ARENA_MANA.sub(lambda m: _arena_symbols(m.group(1)), text)
    text = text.replace("CARDNAME", name or "this card")
    return " ".join(text.split())


def _normalize_loyalty_cost(cost: Any) -> str:
    text = str(cost or "").strip().lower().translate(_DASHES)
    return text if _LOYALTY_COST_RE.fullmatch(text) or text == "0" else ""


def _clean_ability_text(text: str) -> str:
    text = re.sub(r"<[^>]*>", "", text or "").replace("CARDNAME", "this")
    return " ".join(text.split())


def describe_ability(ability_grp_id: int) -> tuple[str, str]:
    """Loyalty cost and rules text of an ability from the local MTGA database."""
    from arenamcp.coaching_hooks import get_ability_describer

    provider = get_ability_describer()
    if provider is not None:
        return provider(ability_grp_id)
    if not ability_grp_id:
        return "", ""
    cost = text = ""
    try:
        from arenamcp.card_db import get_card_database

        db = get_card_database()
        text = db.get_ability_text(int(ability_grp_id)) or ""
        raw = db.get_raw_mtgadb()
        conn, lock = getattr(raw, "_conn", None), getattr(raw, "_conn_lock", None)
        if conn is not None and lock is not None:
            with lock:
                row = conn.execute(
                    "SELECT LoyaltyCost FROM Abilities WHERE Id = ?", (int(ability_grp_id),)
                ).fetchone()
            cost = str(row[0] or "") if row else ""
    except Exception:
        pass
    return _normalize_loyalty_cost(cost), _clean_ability_text(text)


def _int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _strip_mode_markup(label: str) -> str:
    text = _HTML_TAG_RE.sub("", str(label or ""))
    text = _MODE_PREFIX_RE.sub("", text).lstrip()
    return text.lstrip("•").strip()


def modal_option_additional_cost(label: str) -> str:
    """Normalized additional mana cost for a Tiered or Spree modal option, or ''."""
    from arenamcp.rules_engine import _normalize_mana_symbols

    cleaned = _strip_mode_markup(label)
    match = _TIERED_COST_PREFIX_RE.match(cleaned) or _SPREE_COST_PREFIX_RE.match(cleaned)
    if not match:
        return ""
    return _normalize_mana_symbols(match.group(1))


def modal_option_effect_text(label: str) -> str:
    """The effect clause of a modal option after stripping Mode/bullet/Tiered/Spree headers."""
    cleaned = _strip_mode_markup(label)
    for pattern in (_TIERED_COST_PREFIX_RE, _SPREE_COST_PREFIX_RE):
        cleaned = pattern.sub("", cleaned, count=1)
    return cleaned.strip()


def has_lasting_discard_value_text(text: str) -> bool:
    """Whether an instant effect provides proactive value worth casting into discard."""
    return bool(_LASTING_DISCARD_VALUE_RE.search(str(text or "")))


def is_pure_temporary_protection_text(text: str) -> bool:
    """Whether ``text`` only grants temporary protection (hexproof/indestructible/etc.) this turn."""
    raw = str(text or "")
    if not _TEMPORARY_PROTECTION_RE.search(raw):
        return False
    lower = raw.lower()
    if "until end of turn" not in lower and "phases out" not in lower and "phase out" not in lower:
        return False
    return not has_lasting_discard_value_text(raw)


def _snap_legal_x(
    target: int,
    *,
    min_value: int,
    upper_bound: int,
    step: int,
    disallowed: set[int],
    disallow_even: bool,
    disallow_odd: bool,
    direction: int = 1,
) -> int | None:
    """Find ``target`` or the nearest legal value in ``direction`` (+1 up, -1 down)."""
    v = target
    while min_value <= v <= upper_bound:
        if (
            (v - min_value) % step == 0
            and v not in disallowed
            and not (disallow_even and v % 2 == 0)
            and not (disallow_odd and v % 2 == 1)
        ):
            return v
        v += direction
    return None


def resolve_casting_source_card(
    game_state: dict[str, Any] | None,
    *,
    source_id: int = 0,
    grp_id: int = 0,
) -> dict[str, Any] | None:
    """Find the card being cast across public/hand zones by ``source_id`` or ``grp_id``."""
    if not game_state or (not source_id and not grp_id):
        return None
    fallback: dict[str, Any] | None = None
    for zone in ("stack", "hand", "command", "battlefield"):
        for card in game_state.get(zone) or []:
            if not isinstance(card, dict):
                continue
            if source_id and card.get("instance_id") == source_id:
                return card
            if fallback is None and grp_id and card.get("grp_id") == grp_id:
                fallback = card
    return fallback


def extra_choose_x_values(
    game_state: dict[str, Any] | None,
    *,
    existing_values: Iterable[int],
    min_value: int,
    max_value: int,
    step: int = 1,
    disallowed: Iterable[int] = (),
    disallow_even: bool = False,
    disallow_odd: bool = False,
    card: dict[str, Any] | None = None,
) -> list[int]:
    """Synthesize high-X candidate values above a 20-entry numeric enumeration cap.

    Useful when a deck produces large amounts of mana (e.g., Caldera Breaker +
    Volcanic Geyser against 20+ opponent life) and standard numeric option
    listing caps at X = 0..19.
    """
    existing = [int(v) for v in existing_values if v is not None]
    if not game_state or not existing:
        return []
    upper_existing = max(existing)
    if max_value <= upper_existing:
        return []

    from arenamcp.play_safety import affordable_x, find_source, pending_x_source
    from arenamcp.rules_engine import RulesEngine

    players = game_state.get("players") or []
    local_seat = next((p.get("seat_id") for p in players if isinstance(p, dict) and p.get("is_local")), None)
    if local_seat is None:
        local_seat = game_state.get("local_seat_id")

    resolved_card = card if isinstance(card, dict) and card else None
    if resolved_card is None:
        resolved_card = pending_x_source(game_state) or None
    if resolved_card is None:
        resolved_card = next(
            (
                c
                for c in game_state.get("stack") or []
                if isinstance(c, dict)
                and "{X}" in str(c.get("mana_cost") or "").upper()
                and (
                    local_seat is None
                    or (c.get("controller_seat_id") or c.get("owner_seat_id")) == local_seat
                )
            ),
            None,
        )
    if resolved_card is None:
        ctx = game_state.get("decision_context") or {}
        source_id = ctx.get("source_id") or ctx.get("sourceId")
        if source_id:
            resolved_card = find_source(game_state, {"instanceId": source_id}) or None

    max_affordable: int | None = affordable_x(game_state, resolved_card) if resolved_card else None
    if max_affordable is None:
        try:
            pool_total = int(RulesEngine._get_mana_pool(game_state, local_seat).get("total") or 0)
        except Exception:
            pool_total = 0
        if pool_total > 0:
            mana_cost = str((resolved_card or {}).get("mana_cost") or "")
            x_count = max(1, mana_cost.upper().count("{X}"))
            max_affordable = max(0, (pool_total - RulesEngine._parse_cmc(mana_cost)) // x_count)

    if max_affordable is not None:
        upper_bound = min(int(max_value), int(max_affordable))
    elif int(max_value) <= 200:
        upper_bound = int(max_value)
    else:
        return []

    if upper_bound <= upper_existing:
        return []

    step_n = max(1, int(step or 1))
    min_val = int(min_value)
    disallowed_set = {int(v) for v in disallowed}
    even_banned = bool(disallow_even)
    odd_banned = bool(disallow_odd)

    def _snap(target: int, direction: int) -> int | None:
        return _snap_legal_x(
            target,
            min_value=min_val,
            upper_bound=upper_bound,
            step=step_n,
            disallowed=disallowed_set,
            disallow_even=even_banned,
            disallow_odd=odd_banned,
            direction=direction,
        )

    candidates: set[int] = set()
    for v in range(upper_existing + 1, min(upper_bound, 25) + 1):
        candidates.add(v)

    for player in players:
        if not isinstance(player, dict):
            continue
        is_opp = (
            (not player.get("is_local"))
            if "is_local" in player
            else (local_seat is not None and player.get("seat_id") != local_seat)
        )
        if not is_opp:
            continue
        opp_life = _int(player.get("life_total"))
        if opp_life > 0:
            snapped = _snap(opp_life, 1)
            if snapped is not None:
                candidates.add(snapped)

    for perm in game_state.get("battlefield") or []:
        if not isinstance(perm, dict):
            continue
        ctrl = perm.get("controller_seat_id")
        if ctrl is None:
            ctrl = perm.get("owner_seat_id")
        if local_seat is not None and ctrl == local_seat:
            continue
        tough = perm.get("toughness")
        if tough is not None:
            t_val = _int(tough)
            if upper_existing < t_val <= upper_bound:
                snapped = _snap(t_val, 1)
                if snapped is not None:
                    candidates.add(snapped)
        loyal = perm.get("loyalty")
        if loyal is None and isinstance(perm.get("counters"), dict):
            loyal = perm["counters"].get("Loyalty")
        if loyal is not None:
            l_val = _int(loyal)
            if upper_existing < l_val <= upper_bound:
                snapped = _snap(l_val, 1)
                if snapped is not None:
                    candidates.add(snapped)

    max_legal = _snap(upper_bound, -1)
    if max_legal is not None:
        candidates.add(max_legal)

    return sorted(
        v
        for v in candidates
        if upper_existing < v <= upper_bound
        and min_val <= v
        and (v - min_val) % step_n == 0
        and v not in disallowed_set
        and not (even_banned and v % 2 == 0)
        and not (odd_banned and v % 2 == 1)
    )
