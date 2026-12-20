"""Deterministic timing notes for typed-decision options (2026-10-10 FRA game 3).

- At 15:28:51 the model cast Divining Duelist (flash) during the opponent's
  first-strike damage step "to add a fresh 3/2 blocker": blockers had been
  declared 13 seconds earlier, so the creature could not block.
- At 15:28:56 it chose the Duelist's "draw a card, then discard a card" mode
  with an empty hand "to dig for removal": the drawn card is the only card
  in hand, so it is the card discarded. The mode is a mill of one.

Both are facts the prompt can state next to the option.
"""

from __future__ import annotations

import re
from typing import Any

_LOOT_RE = re.compile(
    r"\bdraw (?:a|one|1|two|2|three|3|\d+) cards?,? then discard (?:a|one|1|two|2|\d+) cards?", re.I
)
_DRAW_RE = re.compile(r"\bdraw (a|one|1|two|2|three|3|\d+) cards?", re.I)
_DISCARD_RE = re.compile(r"then discard (a|one|1|two|2|\d+) cards?", re.I)
_WORDS = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3}


def _count(token: str) -> int:
    token = token.lower()
    return _WORDS.get(token) or (int(token) if token.isdigit() else 1)


def _step(state: dict) -> str:
    turn = state.get("turn") or {}
    return re.sub(r"^step_", "", str(turn.get("step") or "").strip().lower())


def _in_combat_after_blocks(state: dict) -> bool:
    turn = state.get("turn") or {}
    phase = str(turn.get("phase") or "").lower()
    step = _step(state)
    after = step.startswith(("declareblock", "firststrike", "combatdamage", "endcombat", "end_combat"))
    return after and ("combat" in phase or step != "")


def _in_declare_block_step(state: dict) -> bool:
    turn = state.get("turn") or {}
    phase = str(turn.get("phase") or "").strip().lower()
    step = _step(state)
    return ("combat" in phase) and step in ("declareblock", "declareblockers")


def _exile_cards(state: dict) -> list[dict]:
    zones = state.get("zones") if isinstance(state.get("zones"), dict) else {}
    cards: list[dict] = []
    for zone_list in (state.get("exile"), zones.get("exile")):
        for obj in zone_list or ():
            if isinstance(obj, dict):
                cards.append(obj)
    return cards


def _clean_cast_option_name(state: dict, option: Any) -> str:
    raw_label = str(getattr(option, "label", "") or "").strip()
    name = re.sub(r"^Cast(?:\s+|$)", "", raw_label)
    name = re.sub(r"(?:\s*\[[^\]]*\])+\s*$", "", name).strip()
    if not name or name.lower() == "spell":
        meta = getattr(option, "meta", None) or {}
        if isinstance(meta, dict):
            from arenamcp.play_safety import find_source

            src = find_source(state, meta)
            name = str((src or {}).get("name") or "").strip()
            if not name:
                iid = meta.get("instanceId")
                if iid is not None:
                    for obj in _exile_cards(state):
                        oid = (
                            obj.get("instance_id")
                            if obj.get("instance_id") is not None
                            else obj.get("instanceId")
                        )
                        if oid == iid:
                            name = str(obj.get("name") or "").strip()
                            if name:
                                break
    return name


_EXILE_LABEL_RE = re.compile(
    r"\bforetell\b|\bplot\b|\bfrom exile\b|\[(?:exile|from exile)\b|\((?:exile|from exile)\b",
    re.IGNORECASE,
)


def exile_cast_note(state: dict, option: Any, card: dict | None = None) -> str:
    """Confirm Arena legal permission when a cast option originates from exile (e.g. foretell/plot/impulse)."""
    if not isinstance(state, dict) or option is None:
        return ""
    meta = getattr(option, "meta", None) or {}
    if not isinstance(meta, dict):
        return ""
    action_type = str(meta.get("actionType") or "")
    if "ActionType_Cast" not in action_type:
        return ""
    if getattr(option, "payable", None) is False:
        return ""

    iid = meta.get("instanceId")
    if iid is None and isinstance(card, dict):
        iid = card.get("instance_id") if card.get("instance_id") is not None else card.get("instanceId")
    in_exile = False
    if iid is not None:
        for obj in _exile_cards(state):
            oid = obj.get("instance_id") if obj.get("instance_id") is not None else obj.get("instanceId")
            if oid is not None and oid == iid:
                in_exile = True
                break

    zone_type = str(meta.get("zoneType") or "").lower()
    if zone_type and "exile" not in zone_type and not in_exile:
        return ""
    label = str(getattr(option, "label", "") or "")
    alt_texts = (
        str(meta.get("alternativeCost") or "").lower(),
        str(meta.get("alternative") or "").lower(),
        str(meta.get("alternativeCostText") or "").lower(),
    )
    from_exile_text = bool(_EXILE_LABEL_RE.search(label)) or any(
        tok in alt for alt in alt_texts for tok in ("foretell", "plot", "from exile")
    )
    if in_exile or "exile" in zone_type or from_exile_text:
        return (
            "  [CASTABLE FROM EXILE NOW: Arena confirms you have legal permission to cast this exiled card "
            "right now — do NOT claim hand is empty or that it cannot be cast from exile]"
        )
    return ""


def exile_casts_banner(decision: Any, state: dict) -> str:
    """Summarize all payable exile-castable spells in an ActionsAvailable decision."""
    if not isinstance(state, dict) or decision is None:
        return ""
    if getattr(decision, "request_type", None) != "ActionsAvailable":
        return ""
    names: list[str] = []
    seen: set[str] = set()
    for option in getattr(decision, "options", ()) or ():
        if getattr(option, "payable", None) is False:
            continue
        if not exile_cast_note(state, option):
            continue
        name = _clean_cast_option_name(state, option) or "exiled card"
        if name not in seen:
            seen.add(name)
            names.append(name)
    if not names:
        return ""
    return (
        f"PLAYABLE FROM EXILE NOW: {', '.join(names)} are legally castable from exile right now "
        "(Arena confirmed). Even if your hand is empty, you can cast them before passing — "
        "floating mana drains if you pass phases."
    )


def _our_turn(state: dict) -> bool | None:
    turn = state.get("turn") or {}
    active = turn.get("active_player")
    local = state.get("local_seat_id")
    if active is None or local is None:
        return None
    return active == local


def creature_payment_note(payments, battlefield, local_seat) -> str:
    """Name local creatures in Arena's proposed mana sources for this specific action."""
    from arenamcp.combat_keywords import is_creature_now

    if not local_seat or not payments:
        return ""
    names = []
    seen = set()
    for payment in payments:
        if not isinstance(payment, dict):
            continue
        iid = payment.get("instanceId")
        if type(iid) is not int or iid in seen:
            continue
        seen.add(iid)
        card = battlefield.get(iid)
        if not card or card.get("controller_seat_id") != local_seat or not is_creature_now(card):
            continue
        name = card.get("name") or "creature"
        power = card.get("modified_power", card.get("power"))
        toughness = card.get("modified_toughness", card.get("toughness"))
        names.append(f"{name} ({power}/{toughness})" if power is not None and toughness is not None else name)
    if not names:
        return ""
    summary = ", ".join(names[:3])
    if len(names) > 3:
        summary += f" and {len(names) - 3} more creatures"
    return f"  [Arena proposes using {summary} for mana. Check combat availability after payment.]"


def combat_cast_note(state: dict, card: dict | None) -> str:
    """'[enters after blockers were declared: cannot block this combat]' for a creature cast now, else ''."""
    if not isinstance(state, dict) or not card:
        return ""
    types = " ".join(str(t) for t in (card.get("card_types") or card.get("types") or []))
    if "Creature" not in types and "Creature" not in str(card.get("type_line") or ""):
        return ""
    if not _in_combat_after_blocks(state):
        return ""
    ours = _our_turn(state)
    if ours is False:
        return "  [enters after blockers were declared: it CANNOT block this combat; it is not a blocker against this attack]"
    if ours is True:
        return "  [enters after attackers were declared: it cannot attack this combat]"
    return "  [enters mid-combat after blocks: it cannot block or attack this combat]"


def loot_mode_note(label: Any, state: dict) -> str:
    """'[hand is empty: ...]' for a draw-then-discard mode when the only card to discard is the one drawn."""
    text = str(label or "")
    if not isinstance(state, dict) or not _LOOT_RE.search(text):
        return ""
    draw_match, discard_match = _DRAW_RE.search(text), _DISCARD_RE.search(text)
    draws = _count(draw_match.group(1)) if draw_match else 1
    discards = _count(discard_match.group(1)) if discard_match else 1
    hand = len(state.get("hand") or [])
    if hand + draws - discards <= 0 and draws <= discards:
        return (
            f"  [your hand has {hand} card(s): you would draw {draws} and must discard {discards}, "
            "so the card(s) drawn are the card(s) discarded — no card is gained; it only fills the graveyard]"
        )
    if hand == 0:
        return f"  [your hand is empty: you keep {draws - discards} of the {draws} drawn]"
    return ""


_PUMP_RE = re.compile(r"gets \+(\d+)/\+\d+[^.\n]*\buntil end of turn", re.IGNORECASE)
_COMBAT_TRICK_EFFECT_RE = re.compile(
    r"\b(?:gets?\s+[+-]\d+/[+-]?\d+|double\s+target\s+creature'?s\s+power|"
    r"doubles?\s+(?:its|that\s+creature'?s)\s+power|"
    r"gains?\s+(?:double strike|first strike|trample|indestructible|hexproof|deathtouch|lifelink))\b",
    re.IGNORECASE,
)
_END_STEP_SAC_RE = re.compile(r"at the beginning of (?:the|your) end step, sacrifice", re.IGNORECASE)
_HEXPROOF_OR_WARD_RE = re.compile(r"\b(?:hexproof|ward)\b", re.IGNORECASE)
_ANTI_HEXPROOF_BOARD_RE = re.compile(r"can't have hexproof|lose(?:s)? hexproof", re.IGNORECASE)
_TURN_LIMITED_HEXPROOF_RE = re.compile(
    r"entered this turn[^.\n]*hexproof|gains?\b[^.\n]*hexproof until end of turn",
    re.IGNORECASE,
)
_ONE_SPELL_RULE_RE = re.compile(
    r"\bcan(?:'t|not) cast more than one spell each turn\b",
    re.IGNORECASE,
)
_SURVIVAL_RE = re.compile(
    r"(?:^|\n)\s*survival\b|\bsurvival\b\s*[—–\-:]"
    r"|at the beginning of your second main phase,\s*if\s+(?:this creature|it|~|cardname)\s+is\s+tapped\b",
    re.IGNORECASE,
)
_ENCHANTMENT_PAYOFF_RE = re.compile(
    r"\b(?:eerie|constellation)\b"
    r"|\bwhenever (?:an|another) enchantment(?: you control)? enters\b"
    r"|\bwhenever you cast an enchantment\b"
    r"|\bfor each\b[^.\n]*\benchantment\b"
    r"|\b(?:number of|each) enchantments you control\b",
    re.IGNORECASE,
)
_MODIFIED_PAYOFF_BOARD_RE = re.compile(
    r"\bmodified\b[^.\n]*\byou control\b|\byou control\b[^.\n]*\bmodified\b",
    re.IGNORECASE,
)
_AURA_POWER_PUMP_RE = re.compile(
    r"\bgets? \+(\d+)/\+[+-]?\d+\b"
    r"|\bput (a|an|one|two|three|\d+) \+1/\+1 counters?\b",
    re.IGNORECASE,
)


def _strip_tags(text: Any) -> str:
    return re.sub(r"<[^>]*>", "", str(text or ""))


def _local_seat(state: dict) -> int | None:
    local = state.get("local_seat_id")
    if local is None:
        local = next((p.get("seat_id") for p in state.get("players") or [] if p.get("is_local")), None)
    return local


def _is_ours(card: dict, local: int | None) -> bool:
    if local is None:
        return True
    ctrl = card.get("controller_seat_id")
    if ctrl is None:
        ctrl = card.get("owner_seat_id")
    return ctrl is None or ctrl == local


def _same_card_hand_copies(state: dict, card: dict) -> int:
    name = str(card.get("name") or "").strip().casefold()
    grp_id = card.get("grp_id")
    count = 0
    for item in state.get("hand") or []:
        if not isinstance(item, dict):
            continue
        if name:
            if str(item.get("name") or "").strip().casefold() == name:
                count += 1
        elif grp_id is not None and item.get("grp_id") == grp_id:
            count += 1
    return count


def _card_type_blob(card: dict) -> str:
    return (
        f"{card.get('type_line') or ''} "
        f"{' '.join(str(t) for t in (card.get('card_types') or card.get('types') or []))} "
        f"{' '.join(str(s) for s in (card.get('subtypes') or []))}"
    ).lower()


def _is_enchantment_spell(card: dict) -> bool:
    types = _card_type_blob(card)
    oracle = _strip_tags(card.get("oracle_text")).lower()
    return "enchantment" in types or "aura" in types or "role token" in oracle


def _modifies_creature_spell(card: dict) -> bool:
    types = _card_type_blob(card)
    oracle = _strip_tags(card.get("oracle_text")).lower()
    return (
        "aura" in types
        or "equipment" in types
        or "enchant creature" in oracle
        or "+1/+1 counter" in oracle
        or "role token" in oracle
    )


def _has_enchantment_payoff_on_board(state: dict, card: dict, local: int | None) -> bool:
    if not _is_enchantment_spell(card):
        return False
    for perm in state.get("battlefield") or []:
        if not isinstance(perm, dict) or perm.get("is_phased_out") or not _is_ours(perm, local):
            continue
        if _ENCHANTMENT_PAYOFF_RE.search(_strip_tags(perm.get("oracle_text"))):
            return True
    return False


def _has_unmodified_modified_payoff(state: dict, card: dict, local: int | None) -> bool:
    if not _modifies_creature_spell(card):
        return False
    from arenamcp.combat_keywords import has_modified_condition, is_creature_modified, is_creature_now

    battlefield = [p for p in (state.get("battlefield") or []) if isinstance(p, dict)]
    board_modified_payoff = any(
        not perm.get("is_phased_out")
        and _is_ours(perm, local)
        and _MODIFIED_PAYOFF_BOARD_RE.search(_strip_tags(perm.get("oracle_text")))
        for perm in battlefield
    )
    for perm in battlefield:
        if perm.get("is_phased_out") or not _is_ours(perm, local) or not is_creature_now(perm):
            continue
        if is_creature_modified(perm, battlefield=battlefield, controller_seat=local):
            continue
        perm_oracle = _strip_tags(perm.get("oracle_text"))
        if (
            board_modified_payoff
            or has_modified_condition(str(perm.get("oracle_text") or ""))
            or re.search(r"\bmodified\b", perm_oracle, re.IGNORECASE)
        ):
            return True
    return False


def _spell_power_boost(card: dict) -> int:
    oracle = _strip_tags(card.get("oracle_text"))
    boost = 0
    for match in _AURA_POWER_PUMP_RE.finditer(oracle):
        token = match.group(1) or match.group(2)
        if token and token.isdigit():
            boost += int(token)
        elif token:
            boost += _count(token)
    if boost == 0 and re.search(r"\b(?:monster|royal|wicked) role token\b", oracle, re.IGNORECASE):
        boost = 1
    return boost


def _enables_double_strike_lethal(state: dict, card: dict, local: int | None) -> bool:
    from arenamcp.combat_keywords import has_combat_keyword, is_creature_now, with_attached_keywords

    opp_life = next(
        (
            p.get("life_total")
            for p in (state.get("players") or [])
            if isinstance(p, dict) and not p.get("is_local")
        ),
        None,
    )
    if not isinstance(opp_life, int) or isinstance(opp_life, bool) or opp_life <= 0:
        return False
    battlefield = [p for p in (state.get("battlefield") or []) if isinstance(p, dict)]
    turn = int(((state.get("turn") or {}).get("turn_number")) or 0)
    ours_raw = [
        p for p in battlefield if not p.get("is_phased_out") and _is_ours(p, local) and is_creature_now(p)
    ]
    if not ours_raw:
        return False
    ours = with_attached_keywords(ours_raw, battlefield)
    ready: list[dict] = []
    for creature in ours:
        if creature.get("is_tapped"):
            continue
        sick = bool(
            creature.get("summoning_sickness") or (turn and creature.get("turn_entered_battlefield") == turn)
        )
        if sick and not has_combat_keyword(creature, "haste"):
            continue
        ready.append(creature)
    if not ready:
        return False
    oracle = _strip_tags(card.get("oracle_text")).lower()
    grants_ds = "double strike" in oracle
    boost = _spell_power_boost(card)
    if _is_enchantment_spell(card):
        boost += sum(
            1
            for perm in battlefield
            if not perm.get("is_phased_out")
            and _is_ours(perm, local)
            and re.search(r"\bfor each\b[^.\n]*\benchantment\b", _strip_tags(perm.get("oracle_text")), re.I)
        )
    if boost <= 0 and not grants_ds:
        return False
    base_damage = 0
    best_ds_gain = 0
    for creature in ready:
        try:
            power = max(0, int(creature.get("power") or 0))
        except (TypeError, ValueError):
            continue
        has_ds = has_combat_keyword(creature, "double strike")
        base_damage += power * (2 if has_ds else 1)
        if has_ds:
            best_ds_gain = max(best_ds_gain, 2 * boost)
        elif grants_ds:
            best_ds_gain = max(best_ds_gain, power + 2 * boost)
    return best_ds_gain > 0 and base_damage + best_ds_gain >= opp_life


def _main_phase_before_combat(state: dict) -> bool:
    turn = state.get("turn") or {}
    phase = str(turn.get("phase") or "").lower()
    return "main" in phase and "2" not in phase and "second" not in phase and not str(turn.get("step") or "")


def _main_phase_2(state: dict) -> bool:
    turn = state.get("turn") or {}
    phase = str(turn.get("phase") or "").lower()
    return "main" in phase and ("2" in phase or "second" in phase)


def _is_instant_combat_trick(card: dict | None) -> bool:
    if not isinstance(card, dict) or not card:
        return False
    tline = str(card.get("type_line") or "").lower()
    ctypes = " ".join(str(t) for t in (card.get("card_types") or card.get("types") or [])).lower()
    if "instant" not in tline and "instant" not in ctypes:
        return False
    oracle = _strip_tags(card.get("oracle_text"))
    return bool(_PUMP_RE.search(oracle) or _COMBAT_TRICK_EFFECT_RE.search(oracle))


def declare_block_window_note(decision: Any, state: dict) -> str:
    """Warn that blockers are already locked in DeclareBlock when an instant combat trick is castable."""
    if not isinstance(state, dict) or decision is None:
        return ""
    if getattr(decision, "request_type", None) != "ActionsAvailable":
        return ""
    if not _in_declare_block_step(state):
        return ""
    from arenamcp.play_safety import find_source

    for option in getattr(decision, "options", ()) or ():
        meta = getattr(option, "meta", None) or {}
        if not isinstance(meta, dict):
            continue
        action_type = str(meta.get("actionType") or "")
        if "ActionType_Cast" not in action_type:
            continue
        if getattr(option, "payable", None) is False:
            continue
        card = find_source(state, meta)
        if not card and not meta.get("instanceId"):
            clean_name = _clean_cast_option_name(state, option)
            if clean_name:
                card = find_source(state, meta, name=clean_name)
        if _is_instant_combat_trick(card):
            return (
                "COMBAT WINDOW (AFTER BLOCKERS — LAST CHANCE BEFORE DAMAGE): Blockers are ALREADY declared "
                "and locked. This is the FINAL priority window before combat damage is dealt. Cast combat "
                "tricks/pumps NOW if you want them to change combat trades, save a creature, or push "
                "lethal/extra damage — do NOT pass waiting for blockers."
            )
    return ""


def declare_block_cast_note(state: dict, card: dict | None) -> str:
    """Inline prompt tag during DeclareBlock for instant combat tricks (both turns)."""
    if not isinstance(state, dict) or not card:
        return ""
    if _in_declare_block_step(state) and _is_instant_combat_trick(card):
        return (
            "  [AFTER BLOCKERS — LAST WINDOW BEFORE COMBAT DAMAGE: blockers are already declared; "
            "cast now if you want this trick to apply to this combat]"
        )
    return ""


def _opponent_has_untapped_land(state: dict, local: int | None) -> bool:
    if local is None:
        return False
    for perm in state.get("battlefield") or ():
        if not isinstance(perm, dict) or perm.get("is_phased_out") or perm.get("is_tapped"):
            continue
        ctrl = perm.get("controller_seat_id")
        if ctrl is None:
            ctrl = perm.get("owner_seat_id")
        if ctrl is None or ctrl == local:
            continue
        if "land" in _card_type_blob(perm):
            return True
    return False


def _has_one_spell_cap(state: dict) -> bool:
    for perm in state.get("battlefield") or ():
        if not isinstance(perm, dict) or perm.get("is_phased_out"):
            continue
        if str(perm.get("name") or "").strip().casefold() == "high noon":
            return True
        if _ONE_SPELL_RULE_RE.search(_strip_tags(perm.get("oracle_text"))):
            return True
    return False


def trick_timing_note(state: dict, card: dict | None) -> str:
    """'[a combat trick cast before combat: ...]' plus anti-hexproof and Main 2 flash hexproof notes."""
    if not isinstance(state, dict) or not card:
        return ""
    oracle = str(card.get("oracle_text") or "")
    tline = str(card.get("type_line") or "").lower()
    ctypes = " ".join(str(t) for t in (card.get("card_types") or card.get("types") or [])).lower()
    notes: list[str] = []
    local = _local_seat(state)
    if _HEXPROOF_OR_WARD_RE.search(oracle):
        blocker_name = next(
            (
                str(p.get("name") or "an opposing permanent")
                for p in state.get("battlefield") or []
                if isinstance(p, dict)
                and (local is None or p.get("controller_seat_id") != local)
                and _ANTI_HEXPROOF_BOARD_RE.search(str(p.get("oracle_text") or ""))
            ),
            "",
        )
        if blocker_name:
            notes.append(
                f"  [HEXPROOF DISABLED: opponent controls {blocker_name}, so hexproof/ward from this spell "
                "WILL NOT work — only cast it if its toughness/pump alone saves the creature or wins combat "
                "(verify exact toughness math against -X/-X)]"
            )
    if _our_turn(state) is not True:
        return "".join(notes)
    has_spare_copy = _same_card_hand_copies(state, card) >= 2
    has_proactive_payoff = (
        has_spare_copy
        or _has_enchantment_payoff_on_board(state, card, local)
        or _has_unmodified_modified_payoff(state, card, local)
    )
    is_instant = "instant" in tline or "instant" in ctypes
    is_flash_or_instant = is_instant or bool(re.search(r"\bflash\b", oracle, re.IGNORECASE))
    if (
        is_flash_or_instant
        and _main_phase_2(state)
        and not (state.get("stack") or [])
        and _TURN_LIMITED_HEXPROOF_RE.search(oracle)
        and not has_proactive_payoff
    ):
        notes.append(
            "  [flash hexproof cast in MAIN 2 with empty stack: combat has already passed, so turn-limited "
            "hexproof expires at end of turn without dealing damage or answering removal. Hold it open for "
            "the opponent's turn instead]"
        )
    if (
        is_instant
        and _PUMP_RE.search(oracle)
        and _main_phase_before_combat(state)
        and not (state.get("stack") or [])
        and not has_proactive_payoff
        and not _enables_double_strike_lethal(state, card, local)
    ):
        opp_open_mana = _opponent_has_untapped_land(state, local)
        has_turn_hexproof = bool(_TURN_LIMITED_HEXPROOF_RE.search(oracle))
        one_spell_cap = _has_one_spell_cap(state)
        if opp_open_mana or one_spell_cap:
            trick_kind = "hexproof+pump trick" if has_turn_hexproof else "combat trick"
            reasons: list[str] = []
            if opp_open_mana:
                reasons.append(
                    f"DO NOT fire this {trick_kind} into opponent's open mana before blockers or removal "
                    "(risking a bounce/counter like Remand and letting them block knowing the pump)"
                )
            else:
                reasons.append("the opponent blocks knowing the pump")
            if one_spell_cap:
                reasons.append(
                    "casting it now consumes your turn's ONLY spell under the 1-spell-per-turn rule (High Noon)"
                )
            notes.append(
                f"  [HOLD — combat trick cast BEFORE combat: {' AND '.join(reasons)}. "
                "Pass to combat and hold it for after blockers are declared or in response to removal]"
            )
        else:
            notes.append(
                "  [a combat trick cast BEFORE combat: the opponent blocks knowing the pump, and it is wasted unless the "
                "creature then attacks. Hold it for combat (after blockers) or for a response; cast it now only if the "
                "attack is already decided and the pump itself wins something]"
            )
    return "".join(notes)


def _printed_power(card: dict, catalog: dict | None) -> int | None:
    entry = (catalog or {}).get(card.get("grp_id")) or (catalog or {}).get(str(card.get("grp_id")))
    raw = (entry or {}).get("power", card.get("printed_power"))
    try:
        return int(raw) if raw not in (None, "") else None
    except (TypeError, ValueError):
        return None


def turn_investments_note(state: dict) -> str:
    """Our creatures that only pay off by attacking now: end-step sacrifices, this turn's pumps, and Survival."""
    if not isinstance(state, dict) or _our_turn(state) is not True:
        return ""
    from arenamcp.combat_keywords import has_combat_keyword, is_creature_now, with_attached_keywords

    local = _local_seat(state)
    turn_dict = state.get("turn") or {}
    turn = int(turn_dict.get("turn_number") or 0)
    phase = str(turn_dict.get("phase") or "").lower()
    before_main2 = not _main_phase_2(state) and "end" not in phase
    catalog = state.get("deck_catalog") if isinstance(state.get("deck_catalog"), dict) else {}
    battlefield = [c for c in (state.get("battlefield") or []) if isinstance(c, dict)]
    ours = with_attached_keywords(
        [
            card
            for card in battlefield
            if (local is None or card.get("controller_seat_id") in (None, local))
            and not card.get("is_phased_out")
            and not card.get("is_tapped")
            and is_creature_now(card)
        ],
        battlefield,
    )
    lines = []
    for card in ours:
        name = str(card.get("name") or "a creature")
        oracle = str(card.get("oracle_text") or "")
        if _END_STEP_SAC_RE.search(oracle) and card.get("turn_entered_battlefield", -1) == turn:
            lines.append(
                f"{name} is sacrificed at the beginning of this end step: it has no value after this combat, "
                "so attacking with it costs nothing (it dies either way)"
            )
        if before_main2 and _SURVIVAL_RE.search(_strip_tags(oracle)):
            sick = bool(
                card.get("summoning_sickness") or (turn and card.get("turn_entered_battlefield") == turn)
            ) and not has_combat_keyword(card, "haste")
            if has_combat_keyword(card, "vigilance"):
                lines.append(
                    f"{name} has Survival and Vigilance: attacking does NOT tap it, so Survival will only "
                    "trigger in Main 2 if another effect taps it"
                )
            elif not sick:
                lines.append(
                    f"{name} has Survival — Survival ONLY triggers in Main 2 if this creature is TAPPED. "
                    "Passing without attacking will NOT trigger Survival; attacking (when it survives) is "
                    "how you tap it to trigger Survival (do not force suicide into lethal blockers)"
                )
        printed = _printed_power(card, catalog)
        try:
            power = int(card.get("power"))
        except (TypeError, ValueError):
            power = None
        if printed is not None and power is not None and power > printed and not card.get("counters"):
            lines.append(
                f"{name} is pumped to {card.get('power')}/{card.get('toughness')} until end of turn by your own spell "
                f"this turn (printed {printed}): the pump is wasted unless it attacks"
            )
    if not lines:
        return ""
    return (
        "THIS TURN'S INVESTMENTS (deterministic; made after the game plan above was formed, so follow through on them):\n"
        + "\n".join(f"  - {line}" for line in lines)
    )


_TEMP_GY_GRANT_RE = re.compile(
    r"\btarget (?P<kind>instant or sorcery|instant|sorcery|nonland) card in your graveyard gains flashback until end of turn\b"
    r"|\byou may cast target (?P<cast_kind>instant or sorcery|instant|sorcery|nonland) card from your graveyard (?:this turn|until end of turn)\b"
    r"|\buntil end of turn, you may cast target (?P<uet_kind>instant or sorcery|instant|sorcery|nonland) card from your graveyard\b",
    re.IGNORECASE,
)


def _matches_gy_kind(gy_card: dict, kind: str) -> bool:
    types = (
        f"{gy_card.get('type_line') or ''} "
        f"{' '.join(str(t) for t in (gy_card.get('card_types') or gy_card.get('types') or []))}"
    ).lower()
    if kind == "instant or sorcery":
        return "instant" in types or "sorcery" in types
    if kind == "instant":
        return "instant" in types
    if kind == "sorcery":
        return "sorcery" in types
    if kind == "nonland":
        return bool(types.strip()) and "land" not in types
    return False


def unpayable_graveyard_flashback(
    state: dict, card: dict | None, meta: dict | None = None
) -> dict[str, Any] | None:
    """When ``card`` grants temporary 'until end of turn' flashback/cast to a card in your graveyard
    and either your graveyard has no legal target or casting ``card`` leaves too little mana to cast
    any target in your graveyard this turn (e.g. Snapcaster Mage with 2 mana open and only Cryptic
    Command in the graveyard), return a structured dict describing why; else None."""
    if not isinstance(state, dict) or not card:
        return None
    oracle = str(card.get("oracle_text") or "")
    match = _TEMP_GY_GRANT_RE.search(oracle)
    if match is None or "without paying its mana cost" in oracle.lower():
        return None
    kind = (
        match.group("kind") or match.group("cast_kind") or match.group("uet_kind") or "instant or sorcery"
    ).lower()
    local = state.get("local_seat_id")
    if local is None:
        local = next((p.get("seat_id") for p in state.get("players") or [] if p.get("is_local")), None)
    gy_targets = [
        c
        for c in (state.get("graveyard") or [])
        if isinstance(c, dict)
        and (local is None or c.get("owner_seat_id") in (None, local))
        and _matches_gy_kind(c, kind)
    ]
    from arenamcp.mana import mana_cost_to_cmc
    from arenamcp.play_safety import _effective_cost, exact_mana_total

    total_mana = exact_mana_total(state)
    auto_tap = (meta or {}).get("autoTapActions")
    printed_cmc = mana_cost_to_cmc(_effective_cost(card, meta or {}))
    cast_cost = max(len(auto_tap) if isinstance(auto_tap, list) else 0, printed_cmc)
    mana_after = max(0, total_mana - cast_cost) if total_mana is not None else None
    card_name = str(card.get("name") or "this card")
    if not gy_targets:
        return {
            "reason": "empty_graveyard",
            "card_name": card_name,
            "kind": kind,
            "mana_after": mana_after,
            "targets": [],
        }
    if mana_after is None:
        return None
    targets_info: list[tuple[str, str, int]] = []
    for g in gy_targets:
        g_cost = str(g.get("mana_cost") or "").strip()
        if not g_cost:
            return None
        g_cmc = mana_cost_to_cmc(g_cost)
        if g_cmc <= mana_after:
            return None
        targets_info.append((str(g.get("name") or "card"), g_cost, g_cmc))
    return {
        "reason": "unpayable_targets",
        "card_name": card_name,
        "kind": kind,
        "mana_after": mana_after,
        "targets": targets_info,
    }


def graveyard_flashback_note(state: dict, card: dict | None, meta: dict | None = None) -> str:
    """Warn on an option when casting ``card`` grants temporary 'until end of turn' graveyard flashback
    that cannot be paid for this turn."""
    info = unpayable_graveyard_flashback(state, card, meta)
    if info is None:
        return ""
    if info["reason"] == "empty_graveyard":
        return (
            f"  [FLASHBACK UNTIL END OF TURN ONLY: your graveyard has no {info['kind']} card to target "
            f"— casting {info['card_name']} now gets no flashback spell]"
        )
    targets_desc = ", ".join(f"{name} ({cost})" if cost else name for name, cost, _cmc in info["targets"][:3])
    return (
        f"  [FLASHBACK UNTIL END OF TURN ONLY: casting {info['card_name']} leaves {info['mana_after']} mana, "
        f"not enough to cast {targets_desc} this turn — the flashback expires at end of turn and does NOT "
        "carry over to future turns]"
    )


_IMPENDING_LABEL_RE = re.compile(r"\[[^\]]*\bimpending\b[^\]]*\]", re.IGNORECASE)
_IMPENDING_COUNT_RE = re.compile(r"\bimpending\s+(\d+)\b", re.IGNORECASE)


def impending_cast_note(option: Any, card: dict | None = None) -> str:
    """Warn when a cast option uses the Impending alternative cost (enters as a non-creature enchantment)."""
    if option is None:
        return ""
    if getattr(option, "payable", None) is False:
        return ""
    label = str(getattr(option, "label", "") or "")
    meta = getattr(option, "meta", None) or {}
    if not isinstance(meta, dict):
        meta = {}
    alt_texts = (
        str(meta.get("alternativeCost") or ""),
        str(meta.get("alternative") or ""),
        str(meta.get("alternativeCostText") or ""),
    )
    has_impending_alt = bool(_IMPENDING_LABEL_RE.search(label)) or any(
        "impending" in text.lower() for text in alt_texts
    )
    if not has_impending_alt:
        return ""
    oracle = _strip_tags((card or {}).get("oracle_text")) if isinstance(card, dict) else ""
    count_match = (
        _IMPENDING_COUNT_RE.search(label)
        or next((m for t in alt_texts if (m := _IMPENDING_COUNT_RE.search(t))), None)
        or _IMPENDING_COUNT_RE.search(oracle)
    )
    counters_desc = f"{count_match.group(1)} time counters" if count_match else "time counters"
    return (
        f"  [IMPENDING ALTERNATIVE COST: enters as a NON-CREATURE enchantment with {counters_desc} — "
        "it CANNOT block or attack until the last time counter is removed "
        "(use the normal mana-cost cast if you need a creature/blocker now)]"
    )


_GY_TO_HAND_RE = re.compile(
    r"\b(?:return|put)\b[^.\n]{0,140}\bfrom (?:your|a|any) graveyard\b[^.\n]{0,80}\bto (?:your|its owner'?s) hand\b",
    re.IGNORECASE,
)
_PROMPT_GY_TO_HAND_RE = re.compile(
    r"\breturn\b[^.\n]{0,90}\bto your hand\b",
    re.IGNORECASE,
)
_REANIMATE_OR_GY_COPY_RE = re.compile(
    r"\b(?:return|put)\b[^.\n]{0,60}\b(?:(?:target|a|an|up to [a-z0-9]+|all|each|any)\s+){0,3}"
    r"(?:(?:non\w+|legendary|artifact|enchantment|historic)\s+)*creature\s+cards?\b"
    r"[^.\n]{0,60}\bfrom (?:a|your|any|all|each) graveyards?\b[^.\n]{0,60}\b(?:onto|to) the battlefield\b"
    r"|\benter(?:s)?\b[^.\n]{0,70}\bas a copy of\b[^.\n]{0,90}\bcreature card in (?:a|your|any) graveyard\b"
    r"|\bexile\b[^.\n]{0,90}\bcreature card from (?:a|your|any) graveyard\b[^.\n]{0,90}"
    r"\b(?:enter(?:s)? as a copy|token that'?s a copy|create a token)\b",
    re.IGNORECASE,
)
_BATTLEFIELD_DEST_RE = re.compile(
    r"\b(?:onto|to) the battlefield\b|\bas a copy of\b[^.\n]{0,90}\bgraveyard\b|\bwithout paying its mana cost\b",
    re.IGNORECASE,
)
_CHEAP_HAND_PLAY_RE = re.compile(
    r"\b(?:impending|channel|cycling|prototype|convoke|delve|affinity|evoke|dash|blitz|ninjutsu|foretell|plot|warp|emerge)\b"
    r"|\bcosts?\s+\{[^}]+\}\s+less\s+to\s+cast\b",
    re.IGNORECASE,
)
_BASIC_SUBTYPE_COLOR: tuple[tuple[str, str], ...] = (
    ("plains", "W"),
    ("island", "U"),
    ("swamp", "B"),
    ("mountain", "R"),
    ("forest", "G"),
)
_MANA_ADD_CLAUSE_RE = re.compile(r"\badd\b([^.\n]+)", re.IGNORECASE)
_ANY_COLOR_COUNT_RE = re.compile(
    r"\badd\s+(a|an|one|two|three|four|five|\d+)\s+mana\s+of\s+any(?:\s+one)?\s+color\b",
    re.IGNORECASE,
)
_MANA_WORDS = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5}
_RESTRICTED_TRIBAL_MANA_RE = re.compile(
    r"\bof the chosen type\b|\bspend this mana only to cast an? (?:instant|sorcery|artifact|enchantment|planeswalker|legendary)\b",
    re.IGNORECASE,
)


def _card_produced_colors(card: dict) -> dict[str, int]:
    """Max mana pips per color a permanent/land can generally produce (excluding tribal/type-restricted 'any color')."""
    from arenamcp.rules_engine import _normalize_mana_symbols

    pips: dict[str, int] = {}
    tblob = _card_type_blob(card)
    for subtype, color in _BASIC_SUBTYPE_COLOR:
        if re.search(rf"\b{subtype}\b", tblob):
            pips[color] = max(pips.get(color, 0), 1)
    oracle = _normalize_mana_symbols(_strip_tags(card.get("oracle_text")))
    for clause in re.split(r"\n|(?=\{T\})", oracle):
        if _RESTRICTED_TRIBAL_MANA_RE.search(clause):
            continue
        any_match = _ANY_COLOR_COUNT_RE.search(clause)
        if any_match:
            tok = any_match.group(1).lower()
            amount = _MANA_WORDS.get(tok) or (int(tok) if tok.isdigit() else 1)
            for color in ("W", "U", "B", "R", "G"):
                pips[color] = max(pips.get(color, 0), amount)
            continue
        if re.search(r"\badd\b[^.\n]*\bany(?:\s+one)?\s+color\b", clause, re.IGNORECASE):
            for color in ("W", "U", "B", "R", "G"):
                pips[color] = max(pips.get(color, 0), 1)
            continue
        for match in _MANA_ADD_CLAUSE_RE.finditer(clause):
            for branch in re.split(r"\bor\b", match.group(1), flags=re.IGNORECASE):
                branch_counts: dict[str, int] = {}
                for sym in re.findall(r"\{([WUBRG])\}", branch.upper()):
                    branch_counts[sym] = branch_counts.get(sym, 0) + 1
                for color, count in branch_counts.items():
                    pips[color] = max(pips.get(color, 0), count)
    return pips


def _available_mana_color_capacity(state: dict, local: int | None) -> tuple[dict[str, int], int, bool]:
    """Return (color_pip_capacity, own_bf_mana_capacity, has_mana_source_info)."""
    capacity = {"W": 0, "U": 0, "B": 0, "R": 0, "G": 0}
    own_bf_mana = 0
    has_source_info = False

    def _accumulate(card: dict, *, is_battlefield: bool) -> None:
        nonlocal own_bf_mana, has_source_info
        tblob = _card_type_blob(card)
        is_land = "land" in tblob
        if not is_land and not is_battlefield:
            return
        produced = _card_produced_colors(card)
        if is_battlefield and (is_land or produced):
            own_bf_mana += max(produced.values(), default=1)
        if produced:
            has_source_info = True
            for color, count in produced.items():
                capacity[color] += count

    for perm in state.get("battlefield") or ():
        if not isinstance(perm, dict) or perm.get("is_phased_out") or not _is_ours(perm, local):
            continue
        _accumulate(perm, is_battlefield=True)
    for item in state.get("hand") or ():
        if isinstance(item, dict):
            _accumulate(item, is_battlefield=False)
    return capacity, own_bf_mana, has_source_info


def _has_reanimation_engine(state: dict, local: int | None) -> bool:
    """True when the player's visible zones or deck catalog contain a graveyard-reanimation or copy spell."""
    zones = state.get("zones") if isinstance(state.get("zones"), dict) else {}

    def _matches(card: Any) -> bool:
        if not isinstance(card, dict):
            return False
        oracle = _strip_tags(card.get("oracle_text"))
        return bool(oracle and _REANIMATE_OR_GY_COPY_RE.search(oracle))

    for zone_cards in (
        state.get("hand"),
        state.get("library"),
        zones.get("hand"),
        zones.get("library"),
    ):
        for card in zone_cards or ():
            if _matches(card):
                return True
    for zone_cards in (
        state.get("battlefield"),
        state.get("graveyard"),
        state.get("exile"),
        zones.get("battlefield"),
        zones.get("graveyard"),
    ):
        for card in zone_cards or ():
            if isinstance(card, dict) and _is_ours(card, local) and _matches(card):
                return True
    catalog = state.get("deck_catalog")
    if isinstance(catalog, dict):
        for card in catalog.values():
            if _matches(card):
                return True
    for key in ("deck_cards", "decklist", "deck_list"):
        deck_items = state.get(key)
        if isinstance(deck_items, list):
            for card in deck_items:
                if _matches(card):
                    return True
    return False


def _is_in_own_graveyard(state: dict, card: dict, local: int | None) -> bool:
    zones = state.get("zones") if isinstance(state.get("zones"), dict) else {}
    gy_cards = [
        c
        for seq in (state.get("graveyard"), zones.get("graveyard"))
        for c in (seq or ())
        if isinstance(c, dict) and _is_ours(c, local)
    ]
    if not gy_cards:
        return False
    cid = card.get("instance_id") if card.get("instance_id") is not None else card.get("instanceId")
    if cid is not None:
        # Never match a permanent/object that actually lives in a non-graveyard zone.
        for zone_name in ("battlefield", "hand", "stack", "exile", "command", "library"):
            for seq in (state.get(zone_name), zones.get(zone_name)):
                for obj in seq or ():
                    if not isinstance(obj, dict):
                        continue
                    oid = (
                        obj.get("instance_id")
                        if obj.get("instance_id") is not None
                        else obj.get("instanceId")
                    )
                    if oid is not None and oid == cid:
                        return False
        gy_ids = [
            g.get("instance_id") if g.get("instance_id") is not None else g.get("instanceId")
            for g in gy_cards
        ]
        if any(gid is not None for gid in gy_ids):
            return any(gid is not None and gid == cid for gid in gy_ids)
    cname = str(card.get("name") or "").strip().casefold()
    if cname:
        return any(str(g.get("name") or "").strip().casefold() == cname for g in gy_cards)
    return False


def graveyard_reanimation_target_note(
    state: dict,
    decision: Any,
    option: Any,
    card: dict | None = None,
    *,
    source_oracle: str = "",
) -> str:
    """Warn against returning an uncastable reanimation payoff from graveyard to hand in a reanimator deck.

    Fires ONLY when the resolving effect returns a card from graveyard to hand (never when the resolving
    effect reanimates or copies onto the battlefield), the player's deck/zones have a graveyard-copy or
    reanimation spell, and the offered graveyard creature cannot currently be cast cleanly.
    """
    if not isinstance(state, dict) or option is None or not isinstance(card, dict) or not card:
        return ""
    meta = getattr(option, "meta", None) or {}
    if isinstance(meta, dict) and meta.get("choice") == "decline":
        return ""
    if "creature" not in _card_type_blob(card):
        return ""
    local = _local_seat(state)
    if not _is_in_own_graveyard(state, card, local):
        return ""

    from arenamcp.rules_engine import _normalize_mana_symbols

    # Never warn against returning a card that IS itself a reanimator / graveyard-copy spell.
    card_oracle = _normalize_mana_symbols(_strip_tags(card.get("oracle_text")))
    if card_oracle and _REANIMATE_OR_GY_COPY_RE.search(card_oracle):
        return ""

    stack = state.get("stack") or []
    top_stack = stack[0] if stack and isinstance(stack[0], dict) else {}
    src_text = _strip_tags(source_oracle or top_stack.get("oracle_text") or "")
    prompt_text = _strip_tags(getattr(decision, "prompt_text", "") if decision is not None else "")

    # Never warn when the resolving effect puts/copies the graveyard creature onto the battlefield.
    if _BATTLEFIELD_DEST_RE.search(src_text) or _BATTLEFIELD_DEST_RE.search(prompt_text):
        return ""
    if not (_GY_TO_HAND_RE.search(src_text) or _PROMPT_GY_TO_HAND_RE.search(prompt_text)):
        return ""
    if not _has_reanimation_engine(state, local):
        return ""

    mana_cost = _normalize_mana_symbols(str(card.get("mana_cost") or "").strip())
    if not mana_cost:
        return ""
    from arenamcp.mana import mana_cost_to_cmc

    cmc = mana_cost_to_cmc(mana_cost)
    req_counts: dict[str, int] = {}
    for sym in re.findall(r"\{([WUBRG])\}", mana_cost.upper()):
        req_counts[sym] = req_counts.get(sym, 0) + 1

    capacity, own_bf_mana, has_source_info = _available_mana_color_capacity(state, local)
    missing_colors: list[str] = []
    if has_source_info and req_counts:
        for color, needed in sorted(req_counts.items()):
            if capacity.get(color, 0) < needed:
                missing_colors.append(color)
    has_cheap_hand_play = bool(card_oracle and _CHEAP_HAND_PLAY_RE.search(card_oracle))
    too_expensive = not has_cheap_hand_play and cmc >= 7 and own_bf_mana > 0 and cmc > own_bf_mana + 1
    if not missing_colors and not too_expensive:
        return ""

    name = str(card.get("name") or "this creature")
    if missing_colors:
        pips = "".join(f"{{{c}}}" for c in missing_colors)
        reason = f"requires {pips} mana your lands cannot produce"
    else:
        reason = f"costs {mana_cost} (MV {cmc}) vs {own_bf_mana} mana"
    return (
        f"  [REANIMATION PAYOFF — KEEP IN GRAVEYARD: returning {name} to hand strands it ({reason}) "
        "and removes it as a graveyard reanimation/copy target; prefer returning a reanimator, enabler, "
        "or castable creature — or decline if no castable target exists]"
    )
