"""Current-payment facts, burst-rock hold discipline, and cantrip sequencing."""

from __future__ import annotations

import re
from typing import Any

from arenamcp.mana import get_local_seat_id, has_autotap_solution, mana_cost_to_cmc
from arenamcp.play_safety import exact_mana_total
from arenamcp.rules_engine import RulesEngine, _normalize_mana_symbols

_HOLD = re.compile(r"\b(?:hold|holding|keep|keeping|reserve|reserving|leave|leaving)\b", re.I)
_MANA = re.compile(r"\{(?:\d+|[WUBRGC])\}|\b(?:mana|[WUBRGC]|white|blue|black|red|green|colorless)\b", re.I)
_CONDITIONAL = re.compile(
    r"\b(?:if|unless|after|next turn|later|untap|drawn|draw into|not|don't|cannot|can't)\b", re.I
)
_ALTERNATIVE = re.compile(
    r"without paying|rather than pay|additional cost|costs? [^.]*less|\b(?:convoke|delve|improvise|affinity)\b",
    re.I,
)
_BURST_ROCK_RE = re.compile(
    r"(?:^|\n)\s*(?:"
    r"(?:\{o?t\}\s*,\s*|discard your hand\s*,\s*)sacrifice (?!this token\b)[^:\n]+"
    r"|sacrifice (?!this token\b)[^:,\n]+\s*,\s*discard your hand"
    r"):\s*add (?:one|two|three) mana of any(?: one)? colou?r\b",
    re.I,
)
_EXTRA_LAND_DROP_RE = re.compile(
    r"\b(?P<who>you|each player) may play (?:"
    r"(?P<any>any number of lands)"
    r"|(?P<count>an|one|two|three|four|\d+) additional lands?"
    r") on each of (?:your|their) turns\b",
    re.I,
)
_EXTRA_LAND_COUNTS: dict[str, int] = {"an": 1, "one": 1, "two": 2, "three": 3, "four": 4}
_EMPTY_HAND_PAYOFF_RE = re.compile(
    r"\bhellbent\b"
    r"|\b(?:as long as|if) you have no cards in hand\b"
    r"|\bgreater than the number of cards in your hand\b"
    r"|\bchooses a number of (?:lands|cards)[^.\n]*equal to the number[^.\n]*(?:fewest|least)\b"
    r"|players discard cards and sacrifice creatures the same way",
    re.I,
)
_ARTIFACT_COUNT_PAYOFF_RE = re.compile(
    r"\b(?:storm|metalcraft|affinity for artifacts)\b"
    r"|whenever you cast an (?:artifact|historic|noncreature) spell"
    r"|whenever an artifact (?:you control )?enters",
    re.I,
)
_BRAINSTORM_RE = re.compile(
    r"\bdraw three cards,\s*then put two cards from your hand on top of your library\b",
    re.I,
)
_SCRY_CANTRIP_LOOK_RE = re.compile(
    r"\b(?:scry \d+|surveil \d+|look at the top (?:card|two|three|four) cards? of your library)\b",
    re.I,
)
_SCRY_CANTRIP_DRAW_RE = re.compile(
    r"\b(?:draw a card|put (?:one|a card) of (?:them|those) into your hand)\b",
    re.I,
)
_SHUFFLE_SOURCE_RE = re.compile(r"\bsearch your library\b[^.\n]*\bshuffle\b", re.I)
_OPP_DISCARD_STACK_RE = re.compile(
    r"\b(?:target (?:player|opponent) reveals their hand|target (?:player|opponent) discards)\b",
    re.I,
)
_MANA_SINK_COST_RE = re.compile(r"\{(?:\d+|[WUBRGCX]|(?:[WUBRG]/[WUBRG2P]))\}", re.I)


def current_mana_hold(hold: str, state: dict) -> str:
    """Replace only a provably impossible assertion of currently held spell mana.

    Call after the step's land/casts are complete. The saved plan remains intact:
    a later untap can make its original reservation valid again. No attempt is
    made to infer a successful optional payment merely from submission.
    """
    if not hold or state.get("stack"):
        return hold
    local = get_local_seat_id(state)
    if local is None:
        return hold
    controlled = [
        c
        for c in state.get("battlefield") or []
        if (c.get("controller_seat_id") or c.get("owner_seat_id")) == local
    ]
    for card in controlled:
        if (
            not re.search(
                r"\b(?:creature|land|artifact|enchantment|planeswalker|battle)\b",
                _card_type_text(card),
                re.I,
            )
            or card.get("oracle_text") is None
        ):
            return hold
        text = _normalize_mana_symbols(str(card.get("oracle_text") or ""))
        # Sacrifice-only mana, filters, conditional production, and alternative
        # cast permissions are not fully described by the simple current total.
        if re.search(r"\badd\b", text, re.I) and (
            "{T}" not in text
            or re.search(r"activate only|spend this mana|\{[1-9]\d*\}[^:]*\{T\}", text, re.I)
        ):
            return hold
        if _ALTERNATIVE.search(text):
            return hold
    if any(_ALTERNATIVE.search(str(c.get("oracle_text") or "")) for c in state.get("battlefield") or []):
        return hold  # global cost changes can come from either controller
    # Some snapshots supply a player pool before the normalized floating pool.
    # Do not turn that incomplete representation into a zero-mana assertion.
    if not state.get("floating_mana") and any(
        p.get("mana_pool") for p in state.get("players") or [] if p.get("seat_id") == local
    ):
        return hold
    if any(
        re.search(r"\badd\b", str(c.get("oracle_text") or ""), re.I)
        and re.search(r"from your hand|exile[^:]*:", str(c.get("oracle_text") or ""), re.I)
        for c in state.get("hand") or []
    ):
        return hold
    total = exact_mana_total(state)
    if total is None or total != RulesEngine._get_mana_pool(state, local).get("total"):
        return hold  # richer multi-mana/filter payment enumeration remains advisory
    clauses = []
    for clause in hold.split(";"):
        if not _HOLD.search(clause) or not _MANA.search(clause) or _CONDITIONAL.search(clause):
            clauses.append(clause.strip())
            continue
        unavailable = []
        for card in state.get("hand") or []:
            name = str(card.get("name") or "")
            cost = _normalize_mana_symbols(str(card.get("mana_cost") or "")).upper()
            if not name or not re.search(r"\bfor\s+" + re.escape(name) + r"(?=$|[\s.,:])", clause, re.I):
                continue
            if not re.fullmatch(r"(?:\{(?:\d+|[WUBRGC])\})+", cost) or _ALTERNATIVE.search(
                str(card.get("oracle_text") or "")
            ):
                continue
            from arenamcp.coaching_hooks import live_actions_or_none

            offers = [
                a
                for a in live_actions_or_none(state) or []
                if a.get("instanceId") == card.get("instance_id")
                and str(a.get("actionType") or "").removeprefix("ActionType_").lower() == "cast"
            ]
            if any(
                has_autotap_solution(a) or a.get("alternativeCostText") or a.get("alternativeGrpId")
                for a in offers
            ):
                continue
            # A numeric shortfall is sufficient evidence. Do not infer a
            # colored shortfall from approximate or restricted source colors.
            if mana_cost_to_cmc(cost) > total:
                unavailable.append(f"{name} is not currently payable ({cost}; {total} mana available)")
        clauses.append("; ".join(unavailable) if unavailable else clause.strip())
    return "; ".join(c for c in clauses if c)


def _card_type_text(card: dict[str, Any]) -> str:
    tl = str(card.get("type_line") or "")
    ct = " ".join(str(t).removeprefix("CardType_") for t in (card.get("card_types") or ()))
    sub = " ".join(str(s).removeprefix("SubType_") for s in (card.get("subtypes") or ()))
    return f"{tl} {ct} {sub}".lower()


def _clean_text(card: dict[str, Any]) -> str:
    return _normalize_mana_symbols(re.sub(r"<[^>]*>", "", str(card.get("oracle_text") or "")))


def is_consumable_burst_rock(card: dict[str, Any]) -> bool:
    """True for 0-mana one-shot sacrifice mana artifacts (e.g. Black Lotus, Lotus Petal, LED)."""
    if not isinstance(card, dict) or card.get("is_token"):
        return False
    type_line = _card_type_text(card)
    if "artifact" not in type_line or any(t in type_line for t in ("token", "creature", "land")):
        return False
    cost = _normalize_mana_symbols(str(card.get("mana_cost") or "")).strip().upper()
    if cost and cost != "{0}":
        return False
    cmc = card.get("cmc")
    if isinstance(cmc, (int, float)) and cmc != 0:
        return False
    oracle = re.sub(r"\([^)]*\)", "", _clean_text(card))
    return bool(_BURST_ROCK_RE.search(oracle))


def _has_battlefield_mana_sink(controlled: list[dict[str, Any]]) -> bool:
    for card in controlled:
        if card.get("is_phased_out") or card.get("removed_abilities"):
            continue
        text = re.sub(r"\([^)]*\)", "", _clean_text(card))
        for line in text.splitlines():
            if ":" not in line:
                continue
            cost_part, effect_part = line.split(":", 1)
            if not _MANA_SINK_COST_RE.search(cost_part):
                continue
            # Ignore pure "{T}: Add ..." mana production lines (no mana in cost anyway)
            # and skip simple mana-filter lands when no non-mana sink exists.
            if re.match(r"^\s*add\b", effect_part.strip(), re.I):
                continue
            return True
    return False


def _has_gy_or_exile_cast_payoff(state: dict[str, Any], local: int | None) -> bool:
    for card in state.get("graveyard") or []:
        if not isinstance(card, dict):
            continue
        if local is not None and card.get("owner_seat_id", local) != local:
            continue
        text = _clean_text(card).lower()
        if re.search(r"\b(?:flashback|escape|unearth|disturb|jump-start|retrace)\b", text):
            return True
    for card in state.get("exile") or []:
        if not isinstance(card, dict):
            continue
        if local is not None and card.get("owner_seat_id", local) != local:
            continue
        if card.get("playable") or card.get("castable") or card.get("impulse_exile"):
            return True
    return False


def should_hold_burst_rock(card: dict[str, Any], state: dict[str, Any]) -> str:
    """Return a hold reason when deploying a 0-mana burst rock has no current payoff.

    Returns ``""`` if ``card`` is not a consumable 0-mana burst rock, if hand/board has
    a spell or mana sink that can use the burst mana, or if emptying hand / increasing
    artifact/spell count serves an active payoff (``Balance``, ``Hellbent``,
    ``Ensnaring Bridge``, ``Storm``, artifact triggers).
    """
    if not is_consumable_burst_rock(card):
        return ""
    if state.get("hand_complete") is False:
        return ""
    local = get_local_seat_id(state)
    hand = [c for c in state.get("hand") or [] if isinstance(c, dict)]
    hand_count = state.get("hand_count")
    if isinstance(hand_count, int) and not isinstance(hand_count, bool) and hand_count > len(hand):
        return ""
    controlled = [
        c
        for c in state.get("battlefield") or []
        if isinstance(c, dict)
        and not c.get("is_phased_out")
        and (local is None or (c.get("controller_seat_id") or c.get("owner_seat_id")) == local)
    ]
    # Exception 1: emptying hand (Balance / Hellbent / Ensnaring Bridge) or artifact/cast triggers.
    for obj in (*hand, *controlled):
        text = _clean_text(obj)
        if _EMPTY_HAND_PAYOFF_RE.search(text) or _ARTIFACT_COUNT_PAYOFF_RE.search(text):
            return ""
    # Exception 2: another spell in hand with mana cost > 0 (or X), commander, mana sink, or GY/exile cast.
    card_iid = card.get("instance_id")
    for other in hand:
        if (card_iid is not None and other.get("instance_id") == card_iid) or other is card:
            continue
        if "land" in _card_type_text(other):
            continue
        if is_consumable_burst_rock(other):
            continue
        other_cost = _normalize_mana_symbols(str(other.get("mana_cost") or "")).upper()
        other_cmc = other.get("cmc")
        if (
            "X" in other_cost
            or (other_cost and mana_cost_to_cmc(other_cost) > 0)
            or (isinstance(other_cmc, (int, float)) and other_cmc > 0)
        ):
            return ""
    for cmd in state.get("command") or []:
        if isinstance(cmd, dict) and (local is None or cmd.get("owner_seat_id", local) == local):
            return ""
    if _has_battlefield_mana_sink(controlled) or _has_gy_or_exile_cast_payoff(state, local):
        return ""
    name = card.get("name") or "0-mana burst artifact"
    return (
        f"Hold {name} in hand: no spell or mana sink needs its one-shot mana right now; "
        "deploying it exposes it to bounce, theft, or artifact removal and reveals information."
    )


def is_brainstorm_cantrip(card: dict[str, Any]) -> bool:
    """True for Brainstorm-class draw-3, put-2-on-top cantrips."""
    if not isinstance(card, dict):
        return False
    return bool(_BRAINSTORM_RE.search(_clean_text(card)))


def is_scry_cantrip(card: dict[str, Any]) -> bool:
    """True for low-MV Ponder/Preordain/Opt/Consider-style selection cantrips."""
    if not isinstance(card, dict) or is_brainstorm_cantrip(card):
        return False
    type_line = _card_type_text(card)
    if "instant" not in type_line and "sorcery" not in type_line:
        return False
    cost = _normalize_mana_symbols(str(card.get("mana_cost") or "")).upper()
    cmc = card.get("cmc")
    if isinstance(cmc, (int, float)):
        if cmc > 2:
            return False
    elif cost and mana_cost_to_cmc(cost) > 2:
        return False
    text = _clean_text(card)
    return bool(_SCRY_CANTRIP_LOOK_RE.search(text) and _SCRY_CANTRIP_DRAW_RE.search(text))


def _opponent_discard_on_stack(state: dict[str, Any], local: int | None) -> bool:
    for item in state.get("stack") or []:
        if not isinstance(item, dict):
            continue
        side = item.get("controller_seat_id")
        if side is None:
            side = item.get("owner_seat_id")
        if local is not None and side == local:
            continue
        if _OPP_DISCARD_STACK_RE.search(_clean_text(item)):
            return True
    return False


def _land_drop_limit(state: dict[str, Any], local: int | None) -> int | None:
    """Return total land drops allowed this turn, or ``None`` for unlimited (e.g. Fastbond)."""
    limit = 1
    for card in state.get("battlefield") or []:
        if not isinstance(card, dict) or card.get("is_phased_out"):
            continue
        if card.get("lost_all_abilities") or card.get("abilities_removed"):
            continue
        removed = {str(r).strip().lower() for r in (card.get("removed_abilities") or ())}
        if removed & {"all", "all abilities", "*"}:
            continue
        side = card.get("controller_seat_id")
        if side is None:
            side = card.get("owner_seat_id")
        text = re.sub(r"\([^)]*\)", "", _clean_text(card))
        for match in _EXTRA_LAND_DROP_RE.finditer(text):
            if match.group("who").lower() == "you" and local is not None and side != local:
                continue
            if match.group("any"):
                return None
            raw_count = (match.group("count") or "").strip().lower()
            extra = int(raw_count) if raw_count.isdigit() else _EXTRA_LAND_COUNTS.get(raw_count, 1)
            limit += extra
    return limit


def _has_shuffle_source(state: dict[str, Any], local: int | None, exclude_iid: Any = None) -> bool:
    for card in state.get("battlefield") or []:
        if not isinstance(card, dict) or card.get("is_phased_out") or card.get("is_tapped"):
            continue
        side = card.get("controller_seat_id")
        if side is None:
            side = card.get("owner_seat_id")
        if local is not None and side != local:
            continue
        if _SHUFFLE_SOURCE_RE.search(_clean_text(card)):
            return True
    player = next(
        (p for p in state.get("players") or [] if isinstance(p, dict) and p.get("seat_id") == local),
        {},
    )
    lands_played = player.get("lands_played") or 0
    land_limit = _land_drop_limit(state, local)
    can_play_land = land_limit is None or lands_played < land_limit
    for card in state.get("hand") or []:
        if not isinstance(card, dict):
            continue
        if exclude_iid is not None and card.get("instance_id") == exclude_iid:
            continue
        is_land = "land" in _card_type_text(card)
        if is_land and not can_play_land:
            continue
        if _SHUFFLE_SOURCE_RE.search(_clean_text(card)):
            return True
    return False


def cantrip_sequence_note(state: dict[str, Any], candidate: dict[str, Any] | None = None) -> str:
    """Advise Ponder/Preordain before Brainstorm and holding naked Brainstorm without a shuffle."""
    local = get_local_seat_id(state)
    if _opponent_discard_on_stack(state, local):
        return ""
    hand = [c for c in state.get("hand") or [] if isinstance(c, dict)]
    if candidate is not None:
        if not is_brainstorm_cantrip(candidate):
            return ""
        brainstorms = [candidate]
    else:
        brainstorms = [c for c in hand if is_brainstorm_cantrip(c)]
    if not brainstorms:
        return ""
    bs = brainstorms[0]
    bs_name = bs.get("name") or "Brainstorm"
    bs_iid = bs.get("instance_id")
    preferred = [
        c
        for c in hand
        if is_scry_cantrip(c) and (bs_iid is None or c.get("instance_id") != bs_iid) and c is not bs
    ]
    if preferred:
        names = "/".join(dict.fromkeys(str(c.get("name") or "cantrip") for c in preferred))
        return (
            f"Cast {names} before {bs_name}: resolve scry/look selection first and hold {bs_name} "
            "to pair with a fetchland shuffle or hide key cards from discard."
        )
    if _has_shuffle_source(state, local, exclude_iid=bs_iid):
        return ""
    turn_num = int((state.get("turn") or {}).get("turn_number") or 0)
    own_lands = [
        c
        for c in state.get("battlefield") or []
        if isinstance(c, dict)
        and "land" in _card_type_text(c)
        and (local is None or (c.get("controller_seat_id") or c.get("owner_seat_id")) == local)
    ]
    has_land_in_hand = any("land" in _card_type_text(c) for c in hand)
    if turn_num <= 2 or has_land_in_hand or len(own_lands) >= 2:
        return (
            f"Hold {bs_name}: avoid casting a naked {bs_name} without a fetchland or library shuffle "
            "to clear the two cards put back on top."
        )
    return ""


def resource_hold_notes(state: dict[str, Any]) -> list[str]:
    """Return all active burst-rock hold and cantrip sequencing notes for the current hand."""
    notes: list[str] = []
    seen: set[str] = set()
    for card in state.get("hand") or []:
        if not isinstance(card, dict):
            continue
        note = should_hold_burst_rock(card, state)
        if note and note not in seen:
            seen.add(note)
            notes.append(note)
    cantrip_note = cantrip_sequence_note(state)
    if cantrip_note and cantrip_note not in seen:
        notes.append(cantrip_note)
    return notes
