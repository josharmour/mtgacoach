"""Deterministic answers to an opponent's spell that targets one of our permanents.

2026-10-18 pro game (PremierDraft_YFRA, match 3 turn 12): the opponent cast
Silence the Echo ("Destroy target creature or planeswalker") on Valgavoth; the
pro flashed in Teyo, Lightshield Expert in response ("target permanent you
control gains hexproof until end of turn") and the spell fizzled. The coach
only had a prompt rule ("decide whether to respond"); this module finds the
window from the snapshot itself: an opponent object on the stack whose
targets include our permanent, and an instant-speed card in hand we can pay
for whose effect (an instant's text, or a flash creature's enters trigger)
gives a permanent we control hexproof, shroud, protection or indestructible.

Rules read from Oracle text, never card names. Pure: no I/O, no LLM.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

from arenamcp.mulligan_policy import COLORS, _land_colors, _pip_matching, hand_card

# "Target permanent you control gains hexproof and indestructible", "target creature you
# control gains protection from the color of your choice", "... can't be the target of ...".
_SHIELD = re.compile(
    r"\btarget (?P<what>permanent|creature|planeswalker|nonland permanent|artifact or creature)"
    r"(?: or (?:planeswalker|creature))? you control (?:gains?|has|have|gets?[^.]*?and gains?) "
    r"(?P<grant>[^.]*)"
)
_GROUP_SHIELD = re.compile(
    r"^(?P<what>permanents|creatures|artifacts|planeswalkers) you control "
    r"(?:gain|have) (?P<grant>[^.]*)"
)
_INDESTRUCTIBLE = re.compile(r"\bindestructible\b")
# An effect indestructible does not stop: exile, -N/-N, bounce, tuck, base 0/0.
_NOT_DESTROY = re.compile(
    r"\bexile\b|\bgets? -\d+/-\d+|\breturn [^.]*to (?:its|their) owner'?s? hand\b"
    r"|\bon (?:the )?(?:top|bottom) of (?:its|their) owner'?s? library\b|\bbase power and toughness 0/0\b"
)


@dataclass(frozen=True)
class ShieldResponse:
    threat: str  # the opponent's spell or ability on the stack
    target: str  # our permanent it targets
    answers: tuple[str, ...]  # castable cards in hand that protect it
    fizzles: bool  # every target of the threat is protected: it does nothing


@dataclass(frozen=True)
class DiscardThreat:
    threat: str
    opponent_chooses: bool
    instants_eligible: bool


_REVEAL_OR_LOOK_HAND_RE = re.compile(
    r"\b(?:reveals?\s+(?:their|his or her|your)\s+hand|looks?\s+at\s+[^.\n]*?\bhand)\b",
    re.IGNORECASE,
)
_REVEAL_CHOOSE_WHAT_RE = re.compile(
    r"\b(?:choose|exile)\s+(?:a|an|up to \w+|\d+)\s+(?P<what>[^.\n]*?\bcards?\b)"
    r"(?:\s+from\s+(?:it|that player'?s? hand|their hand))?",
    re.IGNORECASE,
)
_REVEAL_LOSS_RE = re.compile(
    r"\bdiscards?\s+(?:that|those|a|an|\d+|two|three|it|them)\b"
    r"|\bexiles?\s+(?:a|an|that|those|up to \w+|\d+)[^.\n]*\b(?:card|from\s+(?:it|that player'?s? hand|their hand))\b",
    re.IGNORECASE,
)
_BLIND_FORCED_DISCARD_RE = re.compile(
    r"(?<!\bunless that player )\b(?:target\s+(?:opponent|player)|each\s+(?:opponent|player)"
    r"|that player|defending player)\s+discards?\s+"
    r"(?:(?:a|an|\d+|two|three|four)\s+(?P<what>[^.\n]*?\bcards?\b)|their\s+hand|all\b)",
    re.IGNORECASE,
)
_NON_TYPE_PREFIX_RE = re.compile(
    r"\bnon[-\s]?(?:creature|land|artifact|enchantment|planeswalker|permanent|instant|sorcery|battle)\b",
    re.IGNORECASE,
)
_EXCLUDES_INSTANT_RE = re.compile(
    r"\b(?:creature|artifact|enchantment|planeswalker|battle|sorcery|land)\b",
    re.IGNORECASE,
)
_NON_INSTANT_RE = re.compile(r"\bnon[-\s]?instant\b", re.IGNORECASE)


def _instants_eligible(what: str) -> bool:
    if not what:
        return True
    low = what.lower()
    if _NON_INSTANT_RE.search(low):
        return False
    if re.search(r"\binstants?\b", low):
        return True
    stripped = _NON_TYPE_PREFIX_RE.sub("", low)
    return not bool(_EXCLUDES_INSTANT_RE.search(stripped))


def discard_threat_on_stack(state: dict[str, Any]) -> DiscardThreat | None:
    """Detect an opposing discard or hand-exile threat on the stack aimed at us."""
    seat = _local_seat(state)
    stack = state.get("stack") or []
    if seat is None or not stack:
        return None
    for obj in stack:
        if not isinstance(obj, dict):
            continue
        ctrl = obj.get("controller_seat_id") or obj.get("owner_seat_id")
        if ctrl in (None, seat):
            continue
        raw_lines = [
            line
            for line in _clean(str(obj.get("oracle_text") or "")).splitlines()
            if not line.strip().startswith("as an additional cost")
        ]
        text = "\n".join(raw_lines)
        if not text:
            continue
        targets = [t for t in obj.get("targeting") or [] if t is not None]
        global_opp = bool(re.search(r"\b(?:each\s+(?:opponent|player)|defending player)\b", text))
        if targets:
            if seat not in targets and not global_opp:
                continue
        elif not re.search(
            r"\b(?:target\s+(?:opponent|player)|each\s+(?:opponent|player)|defending player)\b",
            text,
        ):
            continue
        threat_name = str(obj.get("name") or "an opponent's spell")
        if _REVEAL_OR_LOOK_HAND_RE.search(text):
            choose = _REVEAL_CHOOSE_WHAT_RE.search(text)
            if (
                choose
                and _REVEAL_LOSS_RE.search(text)
                and not re.search(r"\bfrom\s+[^.\n]*graveyard\b", text)
            ):
                return DiscardThreat(
                    threat=threat_name,
                    opponent_chooses=True,
                    instants_eligible=_instants_eligible(choose.group("what") or ""),
                )
        if not re.search(r"\b(?:may discard|(?:its|their) controller discards)\b", text):
            blind = _BLIND_FORCED_DISCARD_RE.search(text)
            if blind:
                return DiscardThreat(
                    threat=threat_name,
                    opponent_chooses=False,
                    instants_eligible=_instants_eligible(blind.group("what") or ""),
                )
    return None


def untapped_sources(state: dict[str, Any], seat: Any) -> list[SimpleNamespace]:
    """Our untapped lands as mana sources (``produces``) for ``_pip_matching``.

    A land whose colours the snapshot doesn't say (no text, no colour
    production) counts as any colour: an unknown never hides a response.
    """
    sources = []
    for card in state.get("battlefield") or []:
        if not isinstance(card, dict):
            continue
        if (card.get("controller_seat_id") or card.get("owner_seat_id")) != seat:
            continue
        if "land" not in str(card.get("type_line") or "").lower() or card.get("is_tapped"):
            continue
        colors = _land_colors(card)
        if not colors:
            known = card.get("oracle_text") or card.get("color_production")
            colors = frozenset({"C"}) if known else frozenset(COLORS)
        sources.append(SimpleNamespace(produces=colors))
    return sources


def affordable_at_instant_speed(card: dict, sources: list) -> bool:
    """An instant or Flash card (not Flashback) these sources can pay for."""
    info = hand_card({**card, "rarity": card.get("rarity") or "-"})
    if info.is_land or not info.instant_speed:
        return False
    return info.mana_value <= len(sources) and _pip_matching(info.pips, sources)


def _local_seat(state: dict[str, Any]) -> Any:
    seat = state.get("local_seat_id")
    if seat is not None:
        return seat
    for player in state.get("players") or []:
        if isinstance(player, dict) and player.get("is_local"):
            return player.get("seat_id")
    return None


def _clean(text: str) -> str:
    from arenamcp.opponent_tricks import clean_oracle

    return clean_oracle(text).lower()


def _effect_text(card: dict) -> str:
    """What casting ``card`` does at instant speed: an instant's text, a flash creature's enters trigger."""
    from arenamcp.opponent_tricks import _enters_text, clean_oracle

    cleaned = clean_oracle(str(card.get("oracle_text") or ""))
    types = str(card.get("type_line") or "").lower()
    if "instant" not in types and "creature" in types:
        return _enters_text(cleaned).lower()
    return cleaned.lower()


def _aura_grant(card: dict, target: dict, text: str) -> str:
    """Only unconditional attachments and immediate grants on the enchanted creature."""
    from arenamcp.combat_keywords import has_combat_keyword, is_creature_now
    from arenamcp.combat_protection import protected_from_source
    from arenamcp.target_effects import creature_aura_scope

    if not is_creature_now(target) or target.get("is_phased_out"):
        return ""
    if not hand_card({**card, "rarity": card.get("rarity") or "-"}).instant_speed:
        return ""
    host = str(target.get("oracle_text") or "").lower()
    if has_combat_keyword(target, "shroud") or protected_from_source(target, card):
        return ""
    if re.search(r"can['’]t be (?:enchanted|the target)|protection from (?:auras|enchantments)", host):
        return ""
    if creature_aura_scope(card) not in ("either", "self"):
        return ""
    match = re.search(
        r"(?m)^(?:enchanted creature has (hexproof|shroud|indestructible)"
        r"|when this aura enters(?: the battlefield)?, enchanted creature gains "
        r"(hexproof|shroud|indestructible) until end of turn)\.?$",
        text,
    )
    return (match[1] or match[2]) if match else ""


def _shield_kind(card: dict, target: dict, threat_text: str) -> str:
    """Return the supported mechanism, not a blanket promise of protection."""
    target_types = str(target.get("type_line") or "").lower()
    text = _effect_text(card)
    if re.search(r"\baura\b", str(card.get("type_line") or "").lower()):
        grant = _aura_grant(card, target, text)
        return _grant_kind(grant, target_types, threat_text)
    matches = [*_SHIELD.finditer(text), *_GROUP_SHIELD.finditer(text)]
    for match in matches:
        what = match.group(0).split(" you control")[0]
        if "permanent" not in what and not any(
            kind in target_types and kind in what for kind in ("creature", "planeswalker", "artifact")
        ):
            continue
        grant = match.group("grant")
        targeted = match.re is _SHIELD
        keywords = str(target.get("oracle_text") or "").lower()
        if targeted and ("shroud" in keywords or "shroud" in target.get("keywords", ())):
            continue
        kind = _grant_kind(grant, target_types, threat_text)
        if kind:
            return kind
    return ""


def _grant_kind(grant: str, target_types: str, threat_text: str) -> str:
    # Unqualified hexproof/shroud stops opposing targeting regardless of color.
    if re.search(r"\b(?:hexproof(?! from)|shroud)\b", grant):
        return "targeting"
    if "protection from the color of your choice" in grant:
        return ""
    if _INDESTRUCTIBLE.search(grant) and not _NOT_DESTROY.search(threat_text):
        if re.search(r"\bdestroy\b", threat_text):
            return "destruction"
        if (
            "creature" in target_types
            and "planeswalker" not in target_types
            and re.search(r"\bdeals?\b.*\bdamage\b", threat_text)
        ):
            return "destruction"
    return ""


def _protects(card: dict, target: dict, threat_text: str) -> bool:
    return bool(_shield_kind(card, target, threat_text))


def shield_responses(state: dict[str, Any], *, payable_ids=None) -> list[ShieldResponse]:
    """Each opponent stack object targeting our permanent that a castable card in hand can protect."""
    seat = _local_seat(state)
    stack = state.get("stack") or []
    hand = [c for c in state.get("hand") or [] if isinstance(c, dict)]
    if seat is None or not stack or not hand:
        return []
    ours = {
        card.get("instance_id"): card
        for card in state.get("battlefield") or []
        if isinstance(card, dict) and (card.get("controller_seat_id") or card.get("owner_seat_id")) == seat
    }
    sources = untapped_sources(state, seat)
    castable = [
        c
        for c in hand
        if (
            affordable_at_instant_speed(c, sources)
            if payable_ids is None
            else c.get("instance_id") in payable_ids
        )
    ]
    if not castable:
        return []
    targets_by_cast = state.get("_shield_cast_targets") or {}
    found: list[ShieldResponse] = []
    for obj in stack:
        if not isinstance(obj, dict):
            continue
        if (obj.get("controller_seat_id") or obj.get("owner_seat_id")) == seat:
            continue
        targets = [t for t in obj.get("targeting") or [] if t is not None]
        hit = [ours[t] for t in targets if t in ours]
        if not hit:
            continue
        threat_text = "\n".join(  # its effect, not an additional cost ("sacrifice a creature or pay {3}")
            line
            for line in _clean(str(obj.get("oracle_text") or "")).splitlines()
            if not line.startswith("as an additional cost")
        )
        for target in hit:
            answers = tuple(
                dict.fromkeys(
                    str(c.get("name") or "?")
                    for c in castable
                    if (
                        "aura" not in str(c.get("type_line") or "").lower()
                        or not (hosts := targets_by_cast.get(c.get("instance_id")))
                        or target.get("instance_id") in hosts
                    )
                    and _protects(c, target, threat_text)
                )
            )
            if answers:
                found.append(
                    ShieldResponse(
                        threat=str(obj.get("name") or "an opponent's spell"),
                        target=str(target.get("name") or "your permanent"),
                        answers=answers,
                        fizzles=len(set(targets)) == 1
                        and all(
                            _shield_kind(c, target, threat_text) == "targeting"
                            for c in castable
                            if str(c.get("name") or "?") in answers
                        ),
                    )
                )
    return found


def shield_response_note(state: dict[str, Any]) -> str:
    """One prompt line per protectable target, or "" (no opponent removal aimed at us we can answer)."""
    lines = []
    for response in shield_responses(state, payable_ids=state.get("_shield_cast_targets")):
        outcome = (
            "it then has no legal target and does nothing"
            if response.fizzles
            else "the supported protection applies to your permanent; other effects may still resolve"
        )
        lines.append(
            f"RESPOND NOW: OPP {response.threat} targets your {response.target}. "
            f"Cast {' or '.join(response.answers)} in response to protect it — {outcome}. "
            "Once it resolves the window is gone."
        )
    return "\n".join(lines)


def protective_pass(decision, state, chosen):
    """Narrow pass correction: a payable, unconditional group shield vs targeted removal.

    Never guesses a legal action, targets, payment, optional costs or spell mode.
    Other choices remain the planner's; this only prevents throwing away an
    established protection window with a pure group-protection instant in hand.
    """
    if chosen != ["pass"] or decision.request_type != "ActionsAvailable" or not decision.can_pass:
        return None
    local = _local_seat(state)
    turn = state.get("turn") or state.get("turn_info") or {}
    if local is None or turn.get("priority_player") != local:
        return None
    stack = state.get("stack") or []
    if not stack or (stack[0].get("controller_seat_id") or stack[0].get("owner_seat_id")) in (None, local):
        return None
    threat = stack[0]
    text = _clean(str(threat.get("oracle_text") or ""))
    # Only an explicit detrimental effect; no inference from a name or mere targeting.
    if not re.search(
        r"\b(?:exile|destroy) target|\bdeals?\b.*\bdamage to|\btarget.*gets? -\d+/-\d+|\breturn target.*hand",
        text,
    ):
        return None
    options = {
        o.meta.get("instanceId"): o
        for o in decision.options
        if o.payable is True and o.meta.get("actionType") == "ActionType_Cast"
    }
    hand = []
    for card in state.get("hand") or []:
        effect = _effect_text(card)
        # Exact full effect keeps conditional, modal, extra-cost and delayed shields out.
        if (
            card.get("instance_id") in options
            and "instant" in str(card.get("type_line") or "").lower()
            and re.fullmatch(
                r"(?:permanents|creatures|artifacts|planeswalkers) you control gain (?:hexproof|indestructible)(?: and (?:hexproof|indestructible))? until end of turn\.?",
                effect,
            )
        ):
            hand.append(card)
    for card in hand:
        responses = shield_responses({**state, "stack": [threat], "hand": [card]}, payable_ids=options)
        if not responses:
            continue
        option = options[card["instance_id"]]
        if not decision.selection_is_valid([option.option_id]):
            continue
        response = responses[0]
        mechanism = "make its target illegal" if response.fizzles else "protect against destruction"
        return (
            option.option_id,
            f"Cast {card['name']} before {response.threat} resolves to {mechanism} and save {response.target}.",
        )
    return None


def _discard_mode_label(bullet: str) -> str:
    stripped = bullet.lstrip("•").strip()
    m = re.match(r"^([^—–\n]{1,40}?)\s*[—–]\s*(?:\{[^}]+\})+\s*[—–]", stripped)
    if m:
        return m.group(1).strip()
    return stripped[:40].strip()


def _discard_response_hint(card: dict[str, Any], sources: list, state: dict[str, Any]) -> tuple[bool, str]:
    """Return ``(worth_casting_into_discard, optional_mode_hint)`` for an instant/flash card."""
    if not affordable_at_instant_speed(card, sources):
        return False, ""

    from arenamcp.modal_rules import (
        has_lasting_discard_value_text,
        is_pure_temporary_protection_text,
        modal_option_additional_cost,
        modal_option_effect_text,
    )
    from arenamcp.opponent_tricks import _enters_text, clean_oracle
    from arenamcp.rules_engine import _normalize_mana_symbols

    cleaned = clean_oracle(str(card.get("oracle_text") or ""))
    types = str(card.get("type_line") or "").lower()
    if "instant" not in types and "creature" in types:
        cleaned = _enters_text(cleaned)

    bullets = [seg.strip() for seg in cleaned.split("•")[1:] if seg.strip()] if "•" in cleaned else []
    if bullets and len(bullets) >= 2:
        base_cost = _normalize_mana_symbols(str(card.get("mana_cost") or ""))
        lasting_modes: list[tuple[int, str]] = []
        non_prot_count = 0
        has_prot_mode = False
        has_free_prot_mode = False
        for bullet in bullets:
            effect = modal_option_effect_text(bullet)
            is_prot = is_pure_temporary_protection_text(effect)
            add_cost = modal_option_additional_cost(bullet)
            if is_prot:
                has_prot_mode = True
                if add_cost in ("", "{0}"):
                    has_free_prot_mode = True
            combined = f"{base_cost}{add_cost}" if add_cost else base_cost
            if combined:
                mode_info = hand_card({"type_line": "Instant", "mana_cost": combined, "rarity": "-"})
                affordable = mode_info.mana_value <= len(sources) and _pip_matching(mode_info.pips, sources)
                mode_cmc = mode_info.mana_value
            else:
                affordable = True
                mode_cmc = 0
            if affordable and not is_prot:
                non_prot_count += 1
            if affordable and has_lasting_discard_value_text(effect):
                lasting_modes.append((mode_cmc, _discard_mode_label(bullet)))
        if non_prot_count == 0 and not lasting_modes:
            return False, ""
        if has_prot_mode and lasting_modes:
            best_name = max(lasting_modes, key=lambda item: item[0])[1]
            avoid = "a free protection-only mode" if has_free_prot_mode else "a protection-only mode"
            return True, f"choose an affordable lasting-value mode such as {best_name}, not {avoid}"
        return True, ""

    if is_pure_temporary_protection_text(cleaned) and not shield_responses(state):
        return False, ""
    return True, ""


def discard_response_note(state: dict[str, Any]) -> str:
    """One prompt line when an opposing discard spell threatens a castable instant in hand."""
    threat = discard_threat_on_stack(state)
    if threat is None or not threat.instants_eligible:
        return ""
    seat = _local_seat(state)
    hand = [c for c in state.get("hand") or [] if isinstance(c, dict)]
    if seat is None or not hand:
        return ""
    sources = untapped_sources(state, seat)
    answers: list[str] = []
    hints: list[str] = []
    seen_answers: set[str] = set()
    for c in hand:
        worth, hint = _discard_response_hint(c, sources, state)
        if not worth:
            continue
        name = str(c.get("name") or "?")
        if name not in seen_answers:
            seen_answers.add(name)
            answers.append(name)
        if hint and hint not in hints:
            hints.append(hint)
    if not answers:
        return ""
    hint_suffix = f" ({'; '.join(hints)})" if hints else ""
    if threat.opponent_chooses:
        return (
            f"RESPOND NOW: OPP {threat.threat} will look at your hand and force you to discard. "
            f"Cast {' or '.join(answers)} in response before losing it to discard.{hint_suffix}"
        )
    has_lands = any("land" in str(c.get("type_line") or "").lower() for c in hand)
    if len(hand) <= 2 or not has_lands:
        return (
            f"RESPOND NOW: OPP {threat.threat} forces a discard while your hand is tight. "
            f"Consider casting {' or '.join(answers)} in response rather than discarding it.{hint_suffix}"
        )
    return ""


def discard_response_pass(decision, state, chosen):
    """Override a Pass into casting payable instant face burn before opposing discard resolves."""
    if chosen != ["pass"] or decision.request_type != "ActionsAvailable" or not decision.can_pass:
        return None
    local = _local_seat(state)
    turn = state.get("turn") or state.get("turn_info") or {}
    if local is None or turn.get("priority_player") != local:
        return None
    threat = discard_threat_on_stack(state)
    if threat is None or not threat.instants_eligible:
        return None
    hand = [c for c in state.get("hand") or [] if isinstance(c, dict)]
    if not threat.opponent_chooses:
        lands_in_hand = sum(1 for c in hand if "land" in str(c.get("type_line") or "").lower())
        nonlands_in_hand = len(hand) - lands_in_hand
        if not (lands_in_hand == 0 and nonlands_in_hand <= 1):
            return None

    from arenamcp.burn_timing import _cost, damage_only, face_damage, instant_speed

    by_id = {c.get("instance_id"): c for c in hand if c.get("instance_id") is not None}
    best: tuple[tuple[int, int], Any, dict] | None = None
    for option in getattr(decision, "options", ()) or ():
        meta = getattr(option, "meta", None) or {}
        if getattr(option, "payable", None) is not True or meta.get("actionType") != "ActionType_Cast":
            continue
        card = by_id.get(meta.get("instanceId"))
        if not card or not decision.selection_is_valid([option.option_id]):
            continue
        if not (instant_speed(card) and damage_only(card, state)):
            continue
        dmg = face_damage(card)
        if dmg <= 0:
            continue
        key = (dmg, _cost(card))
        if best is None or key > best[0]:
            best = (key, option, card)
    if best is None:
        return None
    _key, option, card = best
    name = str(card.get("name") or option.label)
    return (
        option.option_id,
        f"Cast {name} before {threat.threat} resolves and strips it from hand.",
    )


# --- Cascade stack countermagic & recursive self-sacrifice exile windows ------

# Verified in Arena GRE stack ability objects for Cascade cast triggers.
CASCADE_ABILITY_GRP_IDS = frozenset({86})

_CASCADE_TRIGGER_TEXT_RE = re.compile(
    r"\bexile cards from the top of your library until you exile a nonland card "
    r"(?:that costs less|with lesser mana value)\b",
    re.IGNORECASE,
)
_CASCADE_KEYWORD_TOKEN_RE = re.compile(r"(?:^|,\s*)cascade(?:\s*,|\s*$)", re.IGNORECASE)
_CASCADE_NON_KEYWORD_VERB_RE = re.compile(
    r"\b(?:target|deals?|damage|destroy|exile|draw|add|search|return|put|sacrifice|gains?|gets?|enters)\b",
    re.IGNORECASE,
)

_RECURSION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("Escape", re.compile(r"\bescape\s*[—–-]", re.IGNORECASE)),
    ("Unearth", re.compile(r"\bunearth\b", re.IGNORECASE)),
    ("Disturb", re.compile(r"\bdisturb\b", re.IGNORECASE)),
    ("Embalm", re.compile(r"\bembalm\b", re.IGNORECASE)),
    ("Eternalize", re.compile(r"\beternalize\b", re.IGNORECASE)),
    ("Encore", re.compile(r"\bencore\b", re.IGNORECASE)),
)
_RECURSION_KEYWORDS: dict[str, str] = {
    "escape": "Escape",
    "unearth": "Unearth",
    "disturb": "Disturb",
    "embalm": "Embalm",
    "eternalize": "Eternalize",
    "encore": "Encore",
}
_EXILE_CREATURE_EFFECT_RE = re.compile(
    r"\bexile\s+(?:up to (?:one|two|\d+)\s+)?(?:other\s+)?target\s+"
    r"(?:(?:tapped|untapped|attacking|blocking|nonland|nonblack|nonwhite|nonred|nongreen|nonblue|"
    r"multicolored|monocolored|legendary|nonlegendary)\s+)*"
    r"(?:creature(?:\s+or\s+(?:planeswalker|artifact|enchantment))?|nonland permanent|permanent|"
    r"artifact or creature|planeswalker or creature)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class CascadeStackWarning:
    """An opposing Cascade spell whose Cascade triggered ability is still on the stack."""

    spell: str
    spell_id: Any
    trigger_id: Any


@dataclass(frozen=True)
class RecursiveSacrificeExile:
    """An opposing self-sacrificing creature with graveyard recursion and payable exile answers."""

    creature: str
    creature_id: Any
    recursion_kind: str
    answers: tuple[str, ...]


def _strip_tags_and_parens(text: str) -> str:
    cleaned = re.sub(r"<[^>]*>", "", str(text or "")).replace("’", "'")
    while re.search(r"\([^()]*\)", cleaned):
        cleaned = re.sub(r"\([^()]*\)", "", cleaned)
    return cleaned


def _is_stack_ability(obj: dict[str, Any]) -> bool:
    kind = str(obj.get("object_kind") or "").strip().upper().removeprefix("GAMEOBJECTTYPE_")
    if kind in ("ABILITY", "TRIGGER_HOLDER", "TRIGGERHOLDER"):
        return True
    if kind and kind != "UNKNOWN":
        return False
    if "ability" in str(obj.get("type_line") or "").lower():
        return True
    return obj.get("parent_instance_id") is not None


def _has_cascade_keyword_line(text: str) -> bool:
    for line in _strip_tags_and_parens(text).splitlines():
        line_s = line.strip().rstrip(".")
        if not line_s or _CASCADE_NON_KEYWORD_VERB_RE.search(line_s):
            continue
        if _CASCADE_KEYWORD_TOKEN_RE.search(line_s):
            return True
    return False


def has_cascade_keyword(card: dict[str, Any]) -> bool:
    """Whether ``card`` has the Cascade keyword (via Oracle text, keywords, or ability grpId)."""
    if not isinstance(card, dict):
        return False
    for kw in card.get("keywords") or ():
        if str(kw).strip().lower().removeprefix("keyword_") == "cascade":
            return True
    for gid in card.get("ability_grp_ids") or ():
        if isinstance(gid, int) and not isinstance(gid, bool) and gid in CASCADE_ABILITY_GRP_IDS:
            return True
    raw = str(card.get("oracle_text") or card.get("ability_text") or "")
    if not raw:
        return False
    return _has_cascade_keyword_line(raw) or bool(_CASCADE_TRIGGER_TEXT_RE.search(raw))


def cascade_stack_warnings(state: dict[str, Any]) -> list[CascadeStackWarning]:
    """Detect opposing Cascade spells whose Cascade triggered ability is still on the stack.

    When the Cascade trigger has already resolved (for example, only the cascaded
    payoff spell and the original Cascade spell remain on the stack with no
    Cascade trigger), returns an empty list so countering the payoff is not suppressed.
    """
    seat = _local_seat(state)
    stack = [obj for obj in (state.get("stack") or []) if isinstance(obj, dict)]
    if seat is None or not stack:
        return []

    opp_cascade_spells: dict[Any, dict[str, Any]] = {}
    for obj in stack:
        ctrl = obj.get("controller_seat_id")
        if ctrl is None:
            ctrl = obj.get("owner_seat_id")
        if ctrl in (None, seat) or _is_stack_ability(obj):
            continue
        if has_cascade_keyword(obj):
            opp_cascade_spells[obj.get("instance_id")] = obj

    warnings: list[CascadeStackWarning] = []
    seen_spells: set[Any] = set()
    for obj in stack:
        ctrl = obj.get("controller_seat_id")
        if ctrl is None:
            ctrl = obj.get("owner_seat_id")
        if ctrl in (None, seat) or not _is_stack_ability(obj):
            continue
        parent_id = obj.get("parent_instance_id")
        raw_text = str(obj.get("oracle_text") or obj.get("ability_text") or "")
        explicit_cascade = (
            (
                isinstance(obj.get("grp_id"), int)
                and not isinstance(obj.get("grp_id"), bool)
                and obj.get("grp_id") in CASCADE_ABILITY_GRP_IDS
            )
            or bool(_CASCADE_TRIGGER_TEXT_RE.search(raw_text))
            or _has_cascade_keyword_line(raw_text)
        )
        parent = opp_cascade_spells.get(parent_id) if parent_id is not None else None
        if not explicit_cascade and parent is not None:
            stripped = _strip_tags_and_parens(raw_text).strip().lower()
            parent_stripped = _strip_tags_and_parens(str(parent.get("oracle_text") or "")).strip().lower()
            if not stripped or "cascade" in raw_text.lower() or stripped == parent_stripped:
                explicit_cascade = True
        if not explicit_cascade:
            continue
        if parent is None and len(opp_cascade_spells) == 1:
            parent = next(iter(opp_cascade_spells.values()))
        spell_id = parent.get("instance_id") if parent is not None else parent_id
        spell_name = (
            str(parent.get("name") or "")
            if parent is not None
            else re.sub(r"\s+ability$", "", str(obj.get("name") or ""), flags=re.IGNORECASE).strip()
        ) or "an opponent's Cascade spell"
        dedup_key = spell_id if spell_id is not None else spell_name.lower()
        if dedup_key in seen_spells:
            continue
        seen_spells.add(dedup_key)
        warnings.append(
            CascadeStackWarning(
                spell=spell_name,
                spell_id=spell_id,
                trigger_id=obj.get("instance_id"),
            )
        )
    return warnings


def cascade_warning_note(state: dict[str, Any]) -> str:
    """Prompt warning when an opponent's Cascade trigger is still pending on the stack."""
    lines: list[str] = []
    for warning in cascade_stack_warnings(state):
        lines.append(
            f"CASCADE STACK WARNING (CR 702.85a): OPP {warning.spell}'s Cascade trigger is still on the stack. "
            f"Do NOT counter {warning.spell} expecting to stop Cascade — countering the original spell does NOT "
            "stop its Cascade triggered ability. Pass to let Cascade resolve and counter the cascaded payoff "
            f"spell instead, unless {warning.spell} itself is a threat you strategically must counter while "
            "accepting Cascade still resolves."
        )
    return "\n".join(lines)


def _self_subject_pattern(card: dict[str, Any]) -> str:
    alts = ["this creature", "this permanent", "this", "it", "~", "cardname"]
    name = str(card.get("name") or "").strip()
    if name:
        alts.append(re.escape(name))
        short = name.split(",", 1)[0].strip()
        if short and short != name:
            alts.append(re.escape(short))
        before_of = short.split(" of ", 1)[0].strip()
        if len(before_of) >= 3 and before_of != short:
            alts.append(re.escape(before_of))
    return "(?:" + "|".join(dict.fromkeys(alts)) + ")"


def creature_graveyard_recursion(card: dict[str, Any]) -> str:
    """Return canonical graveyard-recursion keyword/label for ``card``, or '' if none."""
    if not isinstance(card, dict):
        return ""
    for kw in card.get("keywords") or ():
        norm = str(kw).strip().lower().removeprefix("keyword_")
        if norm in _RECURSION_KEYWORDS:
            return _RECURSION_KEYWORDS[norm]
    cleaned = _strip_tags_and_parens(str(card.get("oracle_text") or ""))
    if not cleaned:
        return ""
    for label, pattern in _RECURSION_PATTERNS:
        if pattern.search(cleaned):
            return label
    subject = _self_subject_pattern(card)
    self_gy_re = re.compile(
        rf"\b(?:return\s+(?:this card|{subject})\s+from your graveyard|"
        rf"you may cast\s+(?:this card|{subject})\s+from your graveyard)\b",
        re.IGNORECASE,
    )
    if self_gy_re.search(cleaned):
        return "graveyard recursion"
    return ""


def _has_self_sacrifice_etb_text(card: dict[str, Any]) -> bool:
    cleaned = _strip_tags_and_parens(str(card.get("oracle_text") or ""))
    if not cleaned:
        return False
    subject = _self_subject_pattern(card)
    etb_sac_re = re.compile(
        rf"\bwhen\s+{subject}\s+enters(?: the battlefield)?,\s*"
        rf"sacrifice\s+(?:it|{subject})\b",
        re.IGNORECASE,
    )
    if etb_sac_re.search(cleaned):
        return True
    # Also recognize named self-ETB sacrifice on copied/renamed objects (excluding "another/a/an/each").
    generic_self_etb_sac_re = re.compile(
        r"\bwhen\s+(?!another\b|a\b|an\b|each\b|any\b|one or more\b|target\b)[^,.\n]{1,50}\s+"
        r"enters(?: the battlefield)?,\s*sacrifice\s+it\b",
        re.IGNORECASE,
    )
    if generic_self_etb_sac_re.search(cleaned):
        return True
    return any(re.match(r"^\s*evoke\b", line, re.IGNORECASE) for line in cleaned.splitlines())


def self_sacrifice_etb_on_stack(creature: dict[str, Any], state: dict[str, Any]) -> bool:
    """Whether ``creature`` currently has an opposing self-sacrifice ETB trigger on the stack."""
    if not isinstance(creature, dict) or not isinstance(state, dict):
        return False
    seat = _local_seat(state)
    ctrl = creature.get("controller_seat_id")
    if ctrl is None:
        ctrl = creature.get("owner_seat_id")
    if seat is not None and ctrl == seat:
        return False
    stack = [obj for obj in (state.get("stack") or []) if isinstance(obj, dict)]
    if not stack:
        return False

    cid = creature.get("instance_id")
    cname = str(creature.get("name") or "").strip().lower()
    subject = _self_subject_pattern(creature)
    sac_text_re = re.compile(rf"\bsacrifice\s+(?:it|{subject})\b", re.IGNORECASE)
    creature_has_etb_sac = _has_self_sacrifice_etb_text(creature)

    turn = state.get("turn") or state.get("turn_info") or {}
    turn_num = turn.get("turn_number")
    etb_turn = creature.get("turn_entered_battlefield")
    known_different_turn = (
        isinstance(turn_num, int)
        and not isinstance(turn_num, bool)
        and isinstance(etb_turn, int)
        and not isinstance(etb_turn, bool)
        and etb_turn >= 0
        and turn_num != etb_turn
    )

    for obj in stack:
        octrl = obj.get("controller_seat_id")
        if octrl is None:
            octrl = obj.get("owner_seat_id")
        if seat is not None and octrl == seat:
            continue
        if not _is_stack_ability(obj):
            continue
        pid = obj.get("parent_instance_id")
        name_matches = bool(cname) and str(obj.get("name") or "").strip().lower().startswith(cname)
        linked = (cid is not None and pid == cid) or (pid is None and name_matches)
        if not linked:
            continue
        atext = _strip_tags_and_parens(str(obj.get("oracle_text") or obj.get("ability_text") or "")).strip()
        if sac_text_re.search(atext):
            return True
        if creature_has_etb_sac and not known_different_turn:
            low = atext.lower()
            if not low:
                return True
            if "attacks" in low and "enters" not in low and "sacrifice" not in low:
                continue
            return True
    return False


def recursive_sacrifice_targets(state: dict[str, Any]) -> list[tuple[dict[str, Any], str]]:
    """Opposing battlefield creatures with a pending self-sacrifice ETB trigger AND graveyard recursion."""
    seat = _local_seat(state)
    if seat is None:
        return []
    found: list[tuple[dict[str, Any], str]] = []
    for perm in state.get("battlefield") or ():
        if not isinstance(perm, dict) or perm.get("is_phased_out"):
            continue
        ctrl = perm.get("controller_seat_id")
        if ctrl is None:
            ctrl = perm.get("owner_seat_id")
        if ctrl in (None, seat):
            continue
        types = str(perm.get("type_line") or "").lower()
        card_types = {str(t).lower().removeprefix("cardtype_") for t in (perm.get("card_types") or ())}
        if "creature" not in types and "creature" not in card_types:
            continue
        recursion = creature_graveyard_recursion(perm)
        if not recursion:
            continue
        if self_sacrifice_etb_on_stack(perm, state):
            found.append((perm, recursion))
    return found


def _can_exile_creature_at_instant_speed(card: dict[str, Any], target: dict[str, Any]) -> bool:
    from arenamcp.combat_keywords import has_combat_keyword
    from arenamcp.combat_protection import protected_from_source

    if has_combat_keyword(target, "hexproof") or has_combat_keyword(target, "shroud"):
        return False
    if protected_from_source(target, card):
        return False
    effect = _effect_text(card)
    if not effect or "from a graveyard" in effect or "from any graveyard" in effect:
        return False
    for match in _EXILE_CREATURE_EFFECT_RE.finditer(effect):
        tail = effect[match.end() : match.end() + 40]
        if re.match(r"^\s+you control\b", tail, re.IGNORECASE):
            continue
        if re.match(r"^\s+from\b[^.\n]*\bgraveyard\b", tail, re.IGNORECASE):
            continue
        return True
    return False


def _affordable_instant_with_modified_cost(card: dict[str, Any], sources: list) -> bool:
    if affordable_at_instant_speed(card, sources):
        return True
    mod_cost = card.get("modified_cost")
    if isinstance(mod_cost, str) and mod_cost and mod_cost != card.get("mana_cost"):
        return affordable_at_instant_speed({**card, "mana_cost": mod_cost}, sources)
    return False


def recursive_sacrifice_exile_responses(
    state: dict[str, Any], *, payable_ids=None
) -> list[RecursiveSacrificeExile]:
    """Payable instant-speed exile answers against self-sacrificing recursive creatures on the stack."""
    seat = _local_seat(state)
    hand = [c for c in (state.get("hand") or []) if isinstance(c, dict)]
    if seat is None or not hand:
        return []
    targets = recursive_sacrifice_targets(state)
    if not targets:
        return []
    sources = untapped_sources(state, seat)
    castable = [
        c
        for c in hand
        if (
            _affordable_instant_with_modified_cost(c, sources)
            if payable_ids is None
            else c.get("instance_id") in payable_ids
        )
    ]
    if not castable:
        return []
    found: list[RecursiveSacrificeExile] = []
    for target, recursion_kind in targets:
        answers = tuple(
            dict.fromkeys(
                str(c.get("name") or "?") for c in castable if _can_exile_creature_at_instant_speed(c, target)
            )
        )
        if answers:
            found.append(
                RecursiveSacrificeExile(
                    creature=str(target.get("name") or "an opponent's creature"),
                    creature_id=target.get("instance_id"),
                    recursion_kind=recursion_kind,
                    answers=answers,
                )
            )
    return found


def recursive_sacrifice_exile_note(state: dict[str, Any]) -> str:
    """Prompt line encouraging exile removal before a recursive creature self-sacrifices."""
    lines: list[str] = []
    for window in recursive_sacrifice_exile_responses(state):
        lines.append(
            f"RESPOND NOW: OPP {window.creature} has a self-sacrifice trigger on the stack, "
            f"but has {window.recursion_kind} graveyard recursion — do NOT treat it as already dealt with. "
            f"Cast {' or '.join(window.answers)} in response to exile it permanently before it hits the graveyard."
        )
    return "\n".join(lines)


_REMOVAL_NEGATES_ABILITY_RE = re.compile(
    r"\bfights?\b"
    r"|\bexchange control\b"
    r"|\bif\b[^.\n]{0,60}\bis (?:still )?on the battlefield\b"
    r"|\bas long as (?:you control|it(?:'s| is) on the battlefield)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class StackAbilitySourceFact:
    """Authoritative CR 113.7a fact for an opposing stack ability whose source is on board."""

    ability_name: str
    ability_id: Any
    source_name: str
    source_id: Any
    source_on_battlefield: bool
    removal_negates_ability: bool
    advisory: str


def stack_ability_source_facts(state: dict[str, Any]) -> list[StackAbilitySourceFact]:
    """Identify opposing stack abilities whose source permanent is on the battlefield (CR 113.7a)."""
    seat = _local_seat(state)
    stack = [obj for obj in (state.get("stack") or []) if isinstance(obj, dict)]
    if seat is None or not stack:
        return []
    battlefield = [
        c for c in (state.get("battlefield") or []) if isinstance(c, dict) and not c.get("is_phased_out")
    ]
    bf_by_id = {c.get("instance_id"): c for c in battlefield if c.get("instance_id") is not None}
    opp_bf_by_name: dict[str, list[dict[str, Any]]] = {}
    for perm in battlefield:
        ctrl = perm.get("controller_seat_id")
        if ctrl is None:
            ctrl = perm.get("owner_seat_id")
        if ctrl in (None, seat):
            continue
        pname = str(perm.get("name") or "").strip().casefold()
        if pname:
            opp_bf_by_name.setdefault(pname, []).append(perm)

    facts: list[StackAbilitySourceFact] = []
    seen: set[Any] = set()
    for obj in stack:
        ctrl = obj.get("controller_seat_id")
        if ctrl is None:
            ctrl = obj.get("owner_seat_id")
        if ctrl in (None, seat) or not _is_stack_ability(obj):
            continue
        parent_id = obj.get("parent_instance_id")
        source = bf_by_id.get(parent_id) if parent_id is not None else None
        raw_name = str(obj.get("name") or "").strip()
        stripped_name = re.sub(r"\s+(?:ability|trigger)$", "", raw_name, flags=re.IGNORECASE).strip()
        if source is None and stripped_name:
            matches = opp_bf_by_name.get(stripped_name.casefold()) or []
            if len(matches) == 1:
                source = matches[0]
        if source is None:
            continue
        src_id = source.get("instance_id")
        src_name = str(source.get("name") or stripped_name or "permanent")
        dedup_key = src_id if src_id is not None else src_name.casefold()
        if dedup_key in seen:
            continue
        seen.add(dedup_key)
        ability_text = _strip_tags_and_parens(str(obj.get("ability_text") or obj.get("oracle_text") or ""))
        removal_negates = bool(ability_text and _REMOVAL_NEGATES_ABILITY_RE.search(ability_text))
        advisory = (
            ""
            if removal_negates
            else (
                f"STACK RULES FACT (CR 113.7a): OPP {src_name}'s ability is already on the stack and "
                f"exists independently of its source. Destroying, exiling, or bouncing {src_name} will "
                "NOT counter or stop this ability from resolving (only an ability-counter stops it). "
                f"You may still remove {src_name} to prevent future activations or triggers."
            )
        )
        facts.append(
            StackAbilitySourceFact(
                ability_name=raw_name or f"{src_name} ability",
                ability_id=obj.get("instance_id"),
                source_name=src_name,
                source_id=src_id,
                source_on_battlefield=True,
                removal_negates_ability=removal_negates,
                advisory=advisory,
            )
        )
    return facts


def ability_source_independence_note(state: dict[str, Any]) -> str:
    """Prompt line stating CR 113.7a when an opposing permanent's ability is on the stack."""
    return "\n".join(
        fact.advisory
        for fact in stack_ability_source_facts(state)
        if not fact.removal_negates_ability and fact.advisory
    )


def stack_advisory_notes(state: dict[str, Any]) -> str:
    """All deterministic stack-response prompt lines (shields, discard, Cascade, CR 113.7a, recursive self-sac)."""
    notes = [
        note
        for note in (
            shield_response_note(state),
            discard_response_note(state),
            cascade_warning_note(state),
            ability_source_independence_note(state),
            recursive_sacrifice_exile_note(state),
        )
        if note
    ]
    return "\n".join(notes)


# --- Low-clock emergency tactical resolver (deterministic, non-LLM) ----------

_EXTRA_COST_OR_MODAL_RE = re.compile(
    r"\bas an additional cost\b|\bchoose (?:one|two|three|up to)\b|•"
    r"|\b(?:kicker|spree|entwine|escalate|offspring|bargain|cleave)\b",
    re.IGNORECASE,
)
_PURE_LIFEGAIN_RE = re.compile(r"^\s*you gain (?P<amount>\d+) life\.?\s*$", re.IGNORECASE)
_TARGETED_PLAYER_DAMAGE_RE = re.compile(
    r"\b(?:any target|target player or planeswalker|target player|target opponent)\b",
    re.IGNORECASE,
)
_EACH_PLAYER_DAMAGE_RE = re.compile(r"\beach player\b", re.IGNORECASE)
_PLAYER_HEXPROOF_TEXT_RE = re.compile(r"\byou have (?:hexproof|shroud)\b", re.IGNORECASE)


@dataclass(frozen=True)
class EmergencyResponse:
    """Verified deterministic action that overrides a low-clock pass."""

    option_id: str
    kind: str  # "prevent_loss" | "lethal" | "protective_stack" | "discard_response"
    reason: str
    is_verified: bool = True


def _seat_life(state: dict[str, Any], seat: int | None) -> int | None:
    if seat is None:
        return None
    for player in state.get("players") or ():
        if not isinstance(player, dict):
            continue
        pseat = player.get("seat_id")
        if pseat is None or isinstance(pseat, bool):
            continue
        try:
            if int(pseat) != int(seat):
                continue
        except (TypeError, ValueError):
            continue
        raw = player.get("life") if "life" in player else player.get("life_total")
        if isinstance(raw, int) and not isinstance(raw, bool):
            return raw
    return None


def _opponent_has_hexproof_or_shroud(state: dict[str, Any], opp_seat: int) -> bool:
    for player in state.get("players") or ():
        if not isinstance(player, dict):
            continue
        pseat = player.get("seat_id")
        if pseat is None or isinstance(pseat, bool):
            continue
        try:
            if int(pseat) != int(opp_seat):
                continue
        except (TypeError, ValueError):
            continue
        for kw in player.get("keywords") or ():
            norm = str(kw).strip().lower().removeprefix("keyword_")
            if norm in ("hexproof", "shroud"):
                return True
    for perm in state.get("battlefield") or ():
        if not isinstance(perm, dict) or perm.get("is_phased_out"):
            continue
        ctrl = perm.get("controller_seat_id")
        if ctrl is None:
            ctrl = perm.get("owner_seat_id")
        if ctrl != opp_seat:
            continue
        if _PLAYER_HEXPROOF_TEXT_RE.search(_clean(str(perm.get("oracle_text") or ""))):
            return True
    return False


def _is_unconditional_emergency_spell(card: dict[str, Any]) -> bool:
    mana_cost = str(card.get("mana_cost") or "").lower()
    if "{x}" in mana_cost:
        return False
    text = _clean(str(card.get("oracle_text") or ""))
    if not text or _EXTRA_COST_OR_MODAL_RE.search(text):
        return False
    return True


def _payable_cast_candidates(decision: Any, state: dict[str, Any]) -> list[tuple[Any, dict[str, Any]]]:
    from arenamcp.play_safety import unsafe_play_reason

    hand_by_id = {
        c.get("instance_id"): c
        for c in (state.get("hand") or ())
        if isinstance(c, dict) and c.get("instance_id") is not None
    }
    found: list[tuple[Any, dict[str, Any]]] = []
    for option in getattr(decision, "options", ()) or ():
        meta = getattr(option, "meta", None) or {}
        if getattr(option, "payable", None) is not True or meta.get("actionType") != "ActionType_Cast":
            continue
        if not decision.selection_is_valid([option.option_id]):
            continue
        card = hand_by_id.get(meta.get("instanceId"))
        if not card:
            continue
        if unsafe_play_reason(state, card, "ActionType_Cast", meta):
            continue
        found.append((option, card))
    return found


def _verified_lethal_burn(
    state: dict[str, Any],
    local: int,
    cast_cards: list[tuple[Any, dict[str, Any]]],
    *,
    require_instant: bool,
    available_execution_time: float | None,
) -> EmergencyResponse | None:
    from arenamcp.burn_timing import _cost, damage_only, face_damage, instant_speed
    from arenamcp.player_protection import (
        _opponent_seat,
        opponent_has_protection_from_everything,
        player_protected_from_source,
    )

    opp_seat = _opponent_seat(state)
    opp_life = _seat_life(state, opp_seat)
    if opp_seat is None or opp_life is None or opp_life <= 0:
        return None
    if opponent_has_protection_from_everything(state):
        return None
    our_life = _seat_life(state, local)
    opp_hexproof = _opponent_has_hexproof_or_shroud(state, opp_seat)
    best: tuple[tuple[int, int, int], Any, dict[str, Any], int] | None = None
    for option, card in cast_cards:
        if require_instant and not instant_speed(card):
            continue
        if not _is_unconditional_emergency_spell(card) or not damage_only(card, state):
            continue
        dmg = face_damage(card)
        if dmg < opp_life:
            continue
        text = _clean(str(card.get("oracle_text") or ""))
        if _EACH_PLAYER_DAMAGE_RE.search(text) and (our_life is None or our_life <= dmg):
            continue
        needs_target = bool(_TARGETED_PLAYER_DAMAGE_RE.search(text))
        if needs_target:
            if opp_hexproof or player_protected_from_source(state, opp_seat, card):
                continue
            if available_execution_time is not None and available_execution_time < 2.0:
                continue
        # Prefer untargeted (zero follow-up steps), then lowest mana cost, then highest damage.
        key = (0 if needs_target else 1, -_cost(card), dmg)
        if best is None or key > best[0]:
            best = (key, option, card, dmg)
    if best is None:
        return None
    _key, option, card, dmg = best
    name = str(card.get("name") or option.label)
    return EmergencyResponse(
        option_id=option.option_id,
        kind="lethal",
        reason=f"Verified lethal: cast {name} ({dmg} damage vs opponent at {opp_life} life) instead of passing.",
    )


def _lethal_stack_threat_damage(state: dict[str, Any], local: int, our_life: int) -> tuple[str, int] | None:
    from arenamcp.burn_timing import face_damage

    stack = state.get("stack") or []
    if not stack or not isinstance(stack[0], dict):
        return None
    threat = stack[0]
    ctrl = threat.get("controller_seat_id")
    if ctrl is None:
        ctrl = threat.get("owner_seat_id")
    if ctrl in (None, local):
        return None
    raw_lines = [
        line
        for line in _clean(str(threat.get("oracle_text") or "")).splitlines()
        if not line.strip().startswith("as an additional cost")
    ]
    text = "\n".join(raw_lines)
    if not text:
        return None
    targets = [t for t in (threat.get("targeting") or ()) if t is not None]
    hits_us = (local in targets) or (not targets and bool(re.search(r"\beach (?:opponent|player)\b", text)))
    if not hits_us:
        return None
    dmg = face_damage({**threat, "oracle_text": text})
    if dmg >= our_life:
        return str(threat.get("name") or "opponent's spell"), dmg
    return None


def _verified_prevent_loss_response(
    state: dict[str, Any],
    local: int,
    cast_cards: list[tuple[Any, dict[str, Any]]],
    *,
    available_execution_time: float | None,
) -> EmergencyResponse | None:
    from arenamcp.burn_timing import _cost, instant_speed

    our_life = _seat_life(state, local)
    if our_life is None or our_life <= 0:
        return None
    threat = _lethal_stack_threat_damage(state, local, our_life)
    if threat is None:
        return None
    threat_name, incoming = threat
    # Winning on top of their lethal spell prevents our loss and ends the game immediately.
    stack_lethal = _verified_lethal_burn(
        state,
        local,
        cast_cards,
        require_instant=True,
        available_execution_time=available_execution_time,
    )
    if stack_lethal is not None:
        return EmergencyResponse(
            option_id=stack_lethal.option_id,
            kind="prevent_loss",
            reason=f"Respond to lethal {threat_name}: {stack_lethal.reason}",
        )
    # Otherwise check an unconditional untargeted instant lifegain spell that keeps us alive.
    best: tuple[tuple[int, int], Any, dict[str, Any], int] | None = None
    for option, card in cast_cards:
        if not instant_speed(card) or not _is_unconditional_emergency_spell(card):
            continue
        if "instant" not in str(card.get("type_line") or "").lower():
            continue
        effect = _effect_text(card)
        match = _PURE_LIFEGAIN_RE.match(effect)
        if not match:
            continue
        gain = int(match.group("amount"))
        if our_life + gain <= incoming:
            continue
        key = (-_cost(card), gain)
        if best is None or key > best[0]:
            best = (key, option, card, gain)
    if best is None:
        return None
    _key, option, card, gain = best
    name = str(card.get("name") or option.label)
    return EmergencyResponse(
        option_id=option.option_id,
        kind="prevent_loss",
        reason=(
            f"Prevent immediate loss: cast {name} (+{gain} life) before {threat_name} "
            f"deals {incoming} damage at {our_life} life."
        ),
    )


def emergency_pass_override(
    decision: Any,
    state: dict[str, Any],
    *,
    available_execution_time: float | None = None,
) -> EmergencyResponse | None:
    """Deterministic, strictly bounded override before a low-clock pass.

    Evaluates only already-verified legal actions without launching a tactical
    search or model call. Candidate priority:
    1. Prevent verified immediate loss on the stack.
    2. Execute verified immediate lethal.
    3. Use an established protective stack response (``protective_pass``).
    4. Use an established discard response (``discard_response_pass``).
    Returns None when passing remains the right low-clock action.
    """
    if (
        decision is None
        or getattr(decision, "request_type", "") != "ActionsAvailable"
        or not getattr(decision, "can_pass", False)
    ):
        return None
    local = _local_seat(state)
    turn = state.get("turn") or state.get("turn_info") or {}
    if local is None or turn.get("priority_player") != local:
        return None
    if available_execution_time is not None and available_execution_time <= 0.25:
        return None

    cast_cards = _payable_cast_candidates(decision, state)

    prevent = _verified_prevent_loss_response(
        state, local, cast_cards, available_execution_time=available_execution_time
    )
    if prevent is not None:
        return prevent

    lethal = _verified_lethal_burn(
        state,
        local,
        cast_cards,
        require_instant=bool(state.get("stack")),
        available_execution_time=available_execution_time,
    )
    if lethal is not None:
        return lethal

    protection = protective_pass(decision, state, ["pass"])
    if protection is not None:
        option_id, reason = protection
        return EmergencyResponse(option_id=option_id, kind="protective_stack", reason=reason)

    if available_execution_time is None or available_execution_time >= 2.0:
        discard_resp = discard_response_pass(decision, state, ["pass"])
        if discard_resp is not None:
            option_id, reason = discard_resp
            return EmergencyResponse(option_id=option_id, kind="discard_response", reason=reason)

    return None
