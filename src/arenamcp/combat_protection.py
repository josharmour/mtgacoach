"""Known color protection in current combat; no inference from grant spells."""

import re
from functools import lru_cache

from arenamcp.player_protection import (
    _local_seat,
    _opponent_seat,
    player_has_protection_from_everything,
    player_protection_sources,
    protected_from_player_source,
)

COLORS = {"white": "W", "blue": "U", "black": "B", "red": "R", "green": "G"}
# Verified in Arena's Abilities/Localizations_enUS, 2026-11-01.
COLOR_PROTECTION_ABILITIES = {185: "W", 186: "U", 187: "B", 188: "R", 189: "G"}


def _raw(card):
    return card.get("_card") or card


def source_colors(card):
    """Current source colors, or None when unknown. Explicit [] is colorless."""
    raw = _raw(card)
    values = None
    for field in ("_source_colors", "modified_colors", "colors"):
        for obj in (card, raw):
            if obj.get(field) is not None:
                values = obj[field]
                break
        if values is not None:
            break
    if values is None:
        return None
    found = set()
    for value in values:
        value = str(value).lower().removeprefix("color_").removeprefix("colortype_")
        if value in COLORS:
            found.add(COLORS[value])
        elif value.upper() in COLORS.values():
            found.add(value.upper())
        elif value not in ("c", "colorless"):
            return None  # unknown enum must not be mistaken for colorless
    return frozenset(found)


@lru_cache(maxsize=2048)
def _printed(oracle):
    text = re.sub(r"<[^>]*>", "", oracle).lower()
    while re.search(r"\([^()]*\)", text):
        text = re.sub(r"\([^()]*\)", "", text)
    found = set()
    for phrase in re.split(r"[\n,.;]", text):
        match = re.fullmatch(r"\s*protection from ([a-z ]+)\s*", phrase)
        if not match:
            continue
        words = match[1].replace(" and from ", " and ").split(" and ")
        if all(w in COLORS or w in ("everything", "colorless", "monocolored", "multicolored") for w in words):
            found.update(COLORS.get(w, w) for w in words)
    return frozenset(found)


def protection_qualities(card):
    raw = _raw(card)
    printed = _printed(str(raw.get("oracle_text") or ""))
    # Allocate a mutable union only when a grant contributes a quality. The
    # common empty/printed-only result is already an immutable cached set.
    found = None
    if not card.get("_protection_future"):
        for obj in (raw,) if raw is card else (raw, card):
            for ability in obj.get("ability_grp_ids") or ():
                if ability in COLOR_PROTECTION_ABILITIES:
                    if found is None:
                        found = set(printed)
                    found.add(COLOR_PROTECTION_ABILITIES[ability])
            for field in ("keywords", "granted_abilities"):
                for value in obj.get(field) or ():
                    addition = _printed(str(value))
                    if addition:
                        if found is None:
                            found = set(printed)
                        found.update(addition)
    removed = raw.get("removed_abilities")
    if not removed:
        return printed if found is None else frozenset(found)
    if found is None:
        found = set(printed)
    for value in removed:
        value = str(value).lower()
        if value in ("all abilities", "protection"):
            return frozenset()
        found.difference_update(_printed(value))
    return frozenset(found)


def protected_from_source(card, source):
    if protected_from_player_source(card, source):
        return True
    qualities = protection_qualities(card)
    if not qualities:
        return False
    if "everything" in qualities:
        return True
    colors = source_colors(source)
    if colors is None:
        return False
    return bool(
        qualities & colors
        or ("colorless" in qualities and not colors)
        or ("monocolored" in qualities and len(colors) == 1)
        or ("multicolored" in qualities and len(colors) > 1)
    )


_UNPREVENTABLE_TRIGGER_PREFIX_RE = re.compile(
    r"^(?:when|whenever|at the beginning|if)\b",
    re.IGNORECASE,
)
_SOURCE_UNPREVENTABLE_SENTENCES = frozenset(
    {
        "damage can't be prevented",
        "damage can't be prevented this turn",
        "combat damage that would be dealt by creatures you control can't be prevented",
        "damage that would be dealt by creatures you control can't be prevented",
    }
)


def _unpreventable_static_sentences(raw_text: str) -> list[str]:
    if "prevented" not in raw_text.lower():
        return []
    cleaned = re.sub(r"<[^>]*>", "", raw_text).lower().replace("’", "'")
    while re.search(r"\([^()]*\)", cleaned):
        cleaned = re.sub(r"\([^()]*\)", "", cleaned)
    sentences: list[str] = []
    for raw_line in cleaned.splitlines():
        line = raw_line.strip()
        if not line or ":" in line or _UNPREVENTABLE_TRIGGER_PREFIX_RE.match(line):
            continue
        for part in line.split("."):
            sent = part.strip()
            if sent and not _UNPREVENTABLE_TRIGGER_PREFIX_RE.match(sent):
                sentences.append(sent)
    return sentences


def damage_is_unpreventable(source):
    raw = _raw(source)
    if source.get("damage_cant_be_prevented") or raw.get("damage_cant_be_prevented"):
        return True
    raw_text = str(raw.get("oracle_text") or "")
    if "prevented" not in raw_text.lower():
        return False
    # Only unconditional statements that apply to this source too. A spell
    # granting this later or a conditional/activated ability is not active evidence.
    sentences = _unpreventable_static_sentences(raw_text)
    if any(sent in _SOURCE_UNPREVENTABLE_SENTENCES for sent in sentences):
        return True
    name = str(raw.get("name") or "").lower().replace("’", "'").strip()
    self_subjects = ["this creature", "this permanent", "this spell", "it", "~"]
    if name:
        self_subjects.append(name)
        short = name.split(",", 1)[0].strip()
        if short and short != name:
            self_subjects.append(short)
    for sent in sentences:
        for subj in self_subjects:
            if sent in (
                f"damage that would be dealt by {subj} can't be prevented",
                f"combat damage that would be dealt by {subj} can't be prevented",
            ):
                return True
    return False


def prevents_damage(card, source):
    return protected_from_source(card, source) and not damage_is_unpreventable(source)


def protection_key(card):
    colors = source_colors(card)
    return (
        None if colors is None else tuple(sorted(colors)),
        tuple(sorted(protection_qualities(card))),
        damage_is_unpreventable(card),
    )


def _sig(value):
    """Hashable form of one field value (a list becomes a tuple)."""
    return tuple(value) if isinstance(value, list) else value


def _colors_signature(card, inner):
    """The first color field ``source_colors`` would read, as a hashable value."""
    for field in ("_source_colors", "modified_colors", "colors"):
        for obj in (card, inner):
            if obj is None:
                continue
            value = obj.get(field)
            if value is not None:
                return _sig(value)
    return None


def _may_have_protection(card, raw):
    """Whether any field other than colors can contribute a protection quality."""
    if card.get("_protection_future"):
        return True
    # Every English printing of the ability contains this stem; checking it
    # without ``lower()`` keeps the common no-protection body allocation-free.
    # ``damage_is_unpreventable`` also reads two printed lines, so a body that
    # says damage can't be prevented must take the slow path too.
    text = str(raw.get("oracle_text") or "")
    if "rotection" in text or "prevented" in text:
        return True
    objects = (card,) if raw is card else (card, raw)
    for obj in objects:
        for ability in obj.get("ability_grp_ids") or ():
            if ability in COLOR_PROTECTION_ABILITIES:
                return True
        for field in ("keywords", "granted_abilities"):
            for value in obj.get(field) or ():
                if "rotection" in str(value):
                    return True
    return False


def protection_matters(card) -> bool:
    """Whether ``protection_key`` of this card can differ from the plain default.

    A fight whose bodies all answer False cannot be changed by protection at
    all: every key would be ``(colors, (), False)`` and colors only matter to a
    body that has a protection quality.
    """
    inner = card.get("_card")
    raw = inner if isinstance(inner, dict) and inner and inner is not card else card
    if card.get("damage_cant_be_prevented") or raw.get("damage_cant_be_prevented"):
        return True
    return _may_have_protection(card, raw)


def protection_signature(card):
    """Every input ``protection_key`` reads, as a cheap hashable fingerprint.

    ``protection_key`` is memoised per search; this lets the memo notice an
    in-place refresh of the body or of its nested ``_card`` backing dict (a
    ``modified_colors`` change must not serve a stale key). It reads the same
    fields ``protection_key`` does, without the parsing and set work.

    Most bodies have no protection at all. For those the key's quality set is
    always empty, so only the color fields and the unpreventable flag can
    change it; skip the other ten field reads and tuple entries.
    """
    inner = card.get("_card")
    if not isinstance(inner, dict) or not inner or inner is card:
        inner = None
    raw = inner if inner is not None else card
    colors = _colors_signature(card, inner)
    if not _may_have_protection(card, raw):
        return ("plain", colors, bool(card.get("damage_cant_be_prevented")))
    parts = [
        colors,
        bool(card.get("_protection_future")),
        _sig(card.get("ability_grp_ids")),
        _sig(card.get("keywords")),
        _sig(card.get("granted_abilities")),
        bool(card.get("damage_cant_be_prevented")),
        raw.get("oracle_text"),
        _sig(raw.get("removed_abilities")),
    ]
    if inner is not None:
        parts.extend(
            (
                _sig(inner.get("ability_grp_ids")),
                _sig(inner.get("keywords")),
                _sig(inner.get("granted_abilities")),
                bool(inner.get("damage_cant_be_prevented")),
            )
        )
    return tuple(parts)


def future_protection(card):
    """Copy a projected body; never mutate the live snapshot or its _card."""
    if protection_qualities(card) <= _printed(str(_raw(card).get("oracle_text") or "")):
        return card
    return {**card, "_protection_future": True}


_GLOBAL_UNPREVENTABLE_LINES = frozenset(
    {
        "damage can't be prevented",
        "damage can't be prevented this turn",
    }
)
_GLOBAL_COMBAT_UNPREVENTABLE_LINES = frozenset(
    {
        "combat damage can't be prevented",
    }
)
_OWN_CREATURE_UNPREVENTABLE_LINES = frozenset(
    {
        "combat damage that would be dealt by creatures you control can't be prevented",
        "damage that would be dealt by creatures you control can't be prevented",
    }
)
_ON_ATTACK_TRIGGER_RE = re.compile(
    r"\bwhenever\s+(?P<subj>[^,\n]*?\battacks?\b[^,\n]*?),\s*(?P<eff>[^.\n]+(?:\.[^.\n]+)*)",
    re.IGNORECASE,
)
_NON_DAMAGE_ATTACK_VALUE_RE = re.compile(
    r"\b(?:draws?|creates?|tokens?|treasure|clue|food|blood|scry|surveil|mill|exiles?|"
    r"counters?|gain\w*\s+(?:\d+|x|that much)\s+life|search your library|returns?|"
    r"destroys?|untaps?|proliferate|investigate|connive|explore|manifest|discover|"
    r"cascade|discards?|sacrifices?|goad|venture|add\s+\{)\b",
    re.IGNORECASE,
)
_NON_DAMAGE_ATTACK_KEYWORDS_RE = re.compile(
    r"(?:^|[\n,;])\s*(?:annihilator\s+\d+|mentor|training|mobilize\s+\d+|myriad)\b",
    re.IGNORECASE,
)


def board_prevents_damage_prevention(state: dict, source: dict | None = None) -> bool:
    """Whether ``source`` or an active battlefield permanent makes damage unpreventable."""
    if isinstance(source, dict) and damage_is_unpreventable(source):
        return True
    if not isinstance(state, dict):
        return False
    if state.get("damage_cant_be_prevented"):
        return True
    src_ctrl = None
    src_is_creature = True
    if isinstance(source, dict):
        raw_src = _raw(source)
        src_ctrl = raw_src.get("controller_seat_id") or raw_src.get("owner_seat_id")
        types = str(raw_src.get("type_line") or "").lower()
        card_types = {str(t).lower().removeprefix("cardtype_") for t in (raw_src.get("card_types") or ())}
        if card_types:
            src_is_creature = "creature" in card_types
        elif types:
            src_is_creature = "creature" in types
    if src_ctrl is None:
        src_ctrl = _local_seat(state)
    for perm in state.get("battlefield") or ():
        if not isinstance(perm, dict) or perm.get("is_phased_out"):
            continue
        removed = {str(r).strip().lower() for r in (perm.get("removed_abilities") or ())}
        if (
            removed & {"all abilities", "all", "*"}
            or perm.get("lost_all_abilities")
            or perm.get("abilities_removed")
        ):
            continue
        raw_text = str(perm.get("oracle_text") or "")
        if "prevented" not in raw_text.lower():
            continue
        if (
            "ability_grp_ids" in perm
            and not perm.get("ability_grp_ids")
            and not perm.get("granted_abilities")
            and not perm.get("keywords")
            and not perm.get("native_abilities_incomplete")
        ):
            continue
        sentences = set(_unpreventable_static_sentences(raw_text))
        if sentences & _GLOBAL_UNPREVENTABLE_LINES:
            return True
        if src_is_creature and (sentences & _GLOBAL_COMBAT_UNPREVENTABLE_LINES):
            return True
        if src_is_creature and (sentences & _OWN_CREATURE_UNPREVENTABLE_LINES):
            pctrl = perm.get("controller_seat_id") or perm.get("owner_seat_id")
            if src_ctrl is None or pctrl == src_ctrl:
                return True
    return False


def damage_to_player_prevented(
    state: dict,
    target_seat: int | None,
    source: dict | None = None,
    *,
    confirmed_only: bool = False,
) -> bool:
    """True when damage from ``source`` to player ``target_seat`` is prevented by protection."""
    if not player_has_protection_from_everything(state, target_seat, confirmed_only=confirmed_only):
        return False
    return not board_prevents_damage_prevention(state, source)


def effective_player_damage(
    damage: int,
    state: dict,
    target_seat: int | None,
    source: dict | None = None,
    *,
    confirmed_only: bool = False,
) -> int:
    """Damage actually dealt to player ``target_seat`` after player protection-from-everything."""
    if damage <= 0:
        return 0
    if damage_to_player_prevented(state, target_seat, source, confirmed_only=confirmed_only):
        return 0
    return int(damage)


def has_meaningful_non_damage_attack_trigger(attacker: dict) -> bool:
    """Whether ``attacker`` has an on-attack trigger that yields value even at 0 player damage.

    Combat-damage triggers ("whenever ~ deals combat damage to a player") do NOT
    qualify because prevented damage never fires them. Pure damage/power-pump
    triggers also do not qualify against a player with protection from everything.
    """
    if not isinstance(attacker, dict):
        return False
    raw = _raw(attacker)
    removed = {str(r).strip().lower() for r in (raw.get("removed_abilities") or ())}
    if "all abilities" in removed:
        return False
    text = re.sub(r"<[^>]*>", "", str(raw.get("oracle_text") or "")).replace("’", "'")
    while re.search(r"\([^()]*\)", text):
        text = re.sub(r"\([^()]*\)", "", text)
    if _NON_DAMAGE_ATTACK_KEYWORDS_RE.search(text):
        return True
    for line in text.splitlines():
        match = _ON_ATTACK_TRIGGER_RE.search(line)
        if not match:
            continue
        subj = match.group("subj").lower()
        if "attacks you" in subj or "planeswalker you control" in subj:
            continue
        if _NON_DAMAGE_ATTACK_VALUE_RE.search(match.group("eff")):
            return True
    return False


def unprotected_opponent_planeswalkers(state: dict, target_seat: int | None = None) -> list[dict]:
    """Opposing non-phased planeswalkers or battles that can be attacked independently."""
    if not isinstance(state, dict):
        return []
    seat = target_seat if target_seat is not None else _opponent_seat(state)
    if seat is None:
        return []
    targets: list[dict] = []
    for perm in state.get("battlefield") or ():
        if not isinstance(perm, dict) or perm.get("is_phased_out"):
            continue
        ctrl = perm.get("controller_seat_id")
        if ctrl is None:
            ctrl = perm.get("owner_seat_id")
        if ctrl != seat:
            continue
        types = str(perm.get("type_line") or "").lower()
        card_types = {str(t).lower().removeprefix("cardtype_") for t in (perm.get("card_types") or ())}
        if "planeswalker" not in types and "planeswalker" not in card_types:
            continue
        if "everything" in protection_qualities(perm):
            continue
        targets.append(perm)
    return targets


def should_attack_protected_player(
    attacker: dict,
    state: dict,
    target_seat: int | None = None,
    *,
    confirmed_only: bool = False,
) -> tuple[bool, str]:
    """Evaluate attacking ``target_seat`` when that player may have protection from everything.

    Returns ``(worth_attacking_player, explanation)``. When protection is inactive
    or damage cannot be prevented, returns ``(True, "")``.
    """
    seat = target_seat if target_seat is not None else _opponent_seat(state)
    if not damage_to_player_prevented(state, seat, attacker, confirmed_only=confirmed_only):
        return True, ""
    name = str(_raw(attacker).get("name") or "attacker")
    if has_meaningful_non_damage_attack_trigger(attacker):
        return (
            True,
            f"{name} deals 0 combat damage to the protected opponent, but has a non-damage attack trigger",
        )
    walkers = unprotected_opponent_planeswalkers(state, seat)
    if walkers:
        pw_names = ", ".join(str(p.get("name") or "planeswalker") for p in walkers)
        return (
            False,
            f"Opponent has protection from everything (0 combat damage to player); "
            f"attack unprotected planeswalker ({pw_names}) instead, not the protected player",
        )
    return (
        False,
        f"Opponent has protection from everything — attacking with {name} deals 0 combat damage "
        "and taps your blocker for nothing",
    )


def protected_player_combat_warning(state: dict) -> str:
    """Concise prompt advisory when the opponent has protection from everything."""
    opp = _opponent_seat(state)
    if not damage_to_player_prevented(state, opp):
        return ""
    confirmed = damage_to_player_prevented(state, opp, confirmed_only=True)
    sources = player_protection_sources(state, opp, confirmed_only=confirmed)
    via = f" ({', '.join(sources)})" if sources else ""
    walkers = unprotected_opponent_planeswalkers(state, opp)
    if walkers:
        pw_names = ", ".join(str(p.get("name") or "planeswalker") for p in walkers)
        target_clause = (
            f"Do NOT attack the protected player for 0 damage — only attack unprotected "
            f"planeswalker ({pw_names}) or creatures with meaningful non-damage attack triggers"
        )
    else:
        target_clause = (
            "Do NOT attack the protected player for 0 damage (tapping blockers for nothing) "
            "unless an attacker has a meaningful non-damage attack trigger"
        )
    if not confirmed:
        return (
            f"PLAYER PROTECTION: Opponent may have protection from everything{via} "
            "(if cast — verify before committing burn or attackers) — "
            f"if active, combat, burn, and fling aimed at them deal 0 damage and cannot target them. {target_clause}."
        )
    return (
        f"PLAYER PROTECTION: Opponent has protection from everything{via} — "
        f"combat, burn, and fling aimed at them deal 0 damage and cannot target them. {target_clause}."
    )
