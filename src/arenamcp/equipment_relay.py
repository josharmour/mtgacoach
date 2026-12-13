"""Bounded free-equip/colorless-mana and target-trigger equip sequences, grounded in current board state."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from arenamcp.coaching_hooks import live_actions_or_none
from arenamcp.combat_keywords import has_combat_keyword, is_creature_now
from arenamcp.optional_prompts import _int, _local_seat

_TAP_TRIBAL = re.compile(r"^\{o?t\}:\s*add \{o?c\} for each (\w+) you control\.?$", re.I | re.M)
_ABILITY_SUPPRESSED = re.compile(
    r"(?:activated abilities|mana abilities)[^.\n]*(?:can't|cannot)|can't activate",
    re.I,
)
_ILLUSION_SACRIFICE = re.compile(
    r"when(?:ever)? (?:this creature|[^,.\n]+) becomes the target of a spell or ability,\s*sacrifice it",
    re.I,
)
_NEGATIVE_TARGET_TRIGGER = re.compile(
    r"becomes the target of [^,.\n]+,\s*[^\n]*?\b(?:"
    r"counter (?:that|it|the) (?:spell|ability)"
    r"|destroy (?:that creature|it|this creature)"
    r"|sacrifice (?:that creature|it|this creature)"
    r"|return (?:that creature|it|this creature) to (?:its|their) owner['’]s hand"
    r")\b",
    re.I,
)
_OPPONENT_ONLY_TARGET = re.compile(
    r"becomes the target of (?:a )?(?:spell|ability|spells or abilities|spell or ability) an opponent controls",
    re.I,
)
_BOARD_TARGET_ENGINE = re.compile(
    r"creatures you control have\s+[\"“]?whenever this creature becomes the target of (?:a spell or |an? )ability\b"
    r"|whenever (?:a|another) creature you control becomes the target of (?:a spell or |an? )ability\b",
    re.I,
)
_SELF_TARGET_ENGINE = re.compile(
    r"\bvaliant\b"
    r"|whenever (?:this creature|[^,.\n]+) becomes the target of (?:a spell or |an? )ability(?: you control)?\b",
    re.I,
)
_EQUIP_COST = re.compile(r"\bequip(?:\s+[^.\n{]+)?\s*\{o?(\d+)\}", re.I)
_EQUIP_TOUGHNESS_PENALTY = re.compile(r"equipped creature gets [+-]?\d+/-(\d+)", re.I)
_DEATH_DRAW = re.compile(r"whenever equipped creature dies,\s*draw", re.I)


@dataclass(frozen=True)
class TargetTriggerEngine:
    """A controlled permanent whose trigger fires when a creature is targeted by an ability."""

    card: dict[str, Any]
    scope: str  # "all_creatures" or "self"
    per_turn_cap: int | None
    summary: str


def _clean_oracle(card: dict[str, Any]) -> str:
    return re.sub(r"<[^>]*>", "", str(card.get("oracle_text") or ""))


def _is_creature_card(card: dict[str, Any]) -> bool:
    types = card.get("card_types")
    if types:
        return any(str(t).removeprefix("CardType_") == "Creature" for t in types)
    return is_creature_now(card)


def _abilities_suppressed(board: Sequence[dict[str, Any]]) -> bool:
    return any(
        _ABILITY_SUPPRESSED.search(str(c.get("oracle_text") or ""))
        for c in board
        if isinstance(c, dict) and not c.get("is_phased_out")
    )


def _per_turn_cap(text: str) -> tuple[int | None, str]:
    low = text.lower()
    if "triggers only twice each turn" in low:
        return 2, "up to twice per creature each turn"
    if "for the first time each turn" in low or "triggers only once each turn" in low:
        return 1, "once each turn"
    if "triggers only three times each turn" in low:
        return 3, "up to three times each turn"
    return None, "each time targeted"


def target_trigger_engines(state: dict[str, Any]) -> list[TargetTriggerEngine]:
    """Return active friendly permanents that trigger on targeting a creature with an ability.

    Recognizes board-wide grants (e.g. ``Creatures you control have "Whenever this
    creature becomes the target of a spell or ability..."``) and self-triggers
    (e.g. ``Valiant``). Excludes opponent-only triggers and Illusion self-sacrifice drawbacks.
    """
    local = _local_seat(state)
    if local is None:
        return []
    engines: list[TargetTriggerEngine] = []
    for card in state.get("battlefield") or []:
        if not isinstance(card, dict) or card.get("is_phased_out") or card.get("removed_abilities"):
            continue
        side = card.get("controller_seat_id")
        if side is None:
            side = card.get("owner_seat_id")
        if side != local:
            continue
        text = _clean_oracle(card)
        if not text:
            continue
        if _BOARD_TARGET_ENGINE.search(text):
            board_lines = [
                line
                for line in text.splitlines()
                if _BOARD_TARGET_ENGINE.search(line)
                and not _OPPONENT_ONLY_TARGET.search(line)
                and not _NEGATIVE_TARGET_TRIGGER.search(line)
            ]
            if board_lines:
                cap, summary = _per_turn_cap(text)
                engines.append(TargetTriggerEngine(card, "all_creatures", cap, summary))
            continue
        if not _SELF_TARGET_ENGINE.search(text):
            continue
        # Reject cards whose only target trigger counters, destroys, sacrifices, bounces
        # (Kira, Horobi, Cowardice, Illusions) or triggers strictly on opponent spells/abilities.
        non_drawback = [
            line
            for line in text.splitlines()
            if _SELF_TARGET_ENGINE.search(line)
            and not _ILLUSION_SACRIFICE.search(line)
            and not _NEGATIVE_TARGET_TRIGGER.search(line)
            and not _OPPONENT_ONLY_TARGET.search(line)
        ]
        if non_drawback:
            cap, summary = _per_turn_cap(text)
            engines.append(TargetTriggerEngine(card, "self", cap, summary))
    return engines


def _would_kill_without_draw(gear: dict[str, Any] | None, target: dict[str, Any]) -> bool:
    if not gear:
        return False
    text = _clean_oracle(gear)
    penalty = _EQUIP_TOUGHNESS_PENALTY.search(text)
    if not penalty or _DEATH_DRAW.search(text):
        return False
    toughness = target.get("toughness")
    return isinstance(toughness, int) and toughness <= int(penalty.group(1))


def is_target_trigger_equip(
    state: dict[str, Any],
    equipment: dict[str, Any] | None = None,
    target: dict[str, Any] | None = None,
) -> bool:
    """True when re-equipping activates a friendly target-trigger engine (not a redundant loop)."""
    board = state.get("battlefield") or []
    if _abilities_suppressed(board):
        return False
    engines = target_trigger_engines(state)
    if not engines:
        return False
    if equipment and (equipment.get("is_phased_out") or equipment.get("removed_abilities")):
        return False
    local = _local_seat(state)
    if local is None:
        return False
    all_creatures = any(engine.scope == "all_creatures" for engine in engines)
    self_ids = {engine.card.get("instance_id") for engine in engines if engine.scope == "self"}
    attached_id = equipment.get("attached_to_id") if equipment else None

    def _valid_target(creature: dict[str, Any]) -> bool:
        if not isinstance(creature, dict) or creature.get("is_phased_out") or not _is_creature_card(creature):
            return False
        side = creature.get("controller_seat_id")
        if side is None:
            side = creature.get("owner_seat_id")
        if side != local:
            return False
        if attached_id is not None and creature.get("instance_id") == attached_id:
            return False
        if has_combat_keyword(creature, "shroud"):
            return False
        if _ILLUSION_SACRIFICE.search(_clean_oracle(creature)):
            return False
        if _would_kill_without_draw(equipment, creature):
            return False
        return all_creatures or creature.get("instance_id") in self_ids

    if target is not None:
        return _valid_target(target)
    return any(_valid_target(c) for c in board)


def _option_equip_mana(option: Any, gear: dict[str, Any]) -> int | None:
    meta = getattr(option, "meta", None) or {}
    if meta.get("actionType") != "ActionType_Activate" or getattr(option, "payable", None) is False:
        return None
    label = str(getattr(option, "label", "") or "")
    oracle = _clean_oracle(gear)
    if label.strip():
        if not re.search(r"\bequip\b", label, re.I):
            return None
    elif not re.search(r"\bequip\b", oracle, re.I):
        return None
    mana_cost = meta.get("manaCost")
    if isinstance(mana_cost, list) and mana_cost:
        total = 0
        for part in mana_cost:
            count = _int(part.get("count"))
            if count is None or count < 0:
                return None
            total += count
        return total
    match = _EQUIP_COST.search(label) or _EQUIP_COST.search(oracle)
    return int(match.group(1)) if match else None


def target_trigger_pingpong_note(
    decision: Any,
    state: dict[str, Any],
    *,
    gear: dict[str, Any] | None = None,
    targets: Sequence[dict[str, Any]] | None = None,
    max_equip_mana: int = 2,
) -> str:
    """Note cheap/free equip ping-pong lines when a target-trigger engine is active."""
    turn = state.get("turn") or {}
    local = _local_seat(state)
    phase = str(turn.get("phase") or "").removeprefix("Phase_")
    if (
        getattr(decision, "request_type", None) != "ActionsAvailable"
        or local is None
        or turn.get("active_player") != local
        or phase not in {"Main1", "Main2"}
        or state.get("stack")
    ):
        return ""
    board = state.get("battlefield") or []
    if _abilities_suppressed(board):
        return ""
    engines = target_trigger_engines(state)
    if not engines:
        return ""
    cards = {c.get("instance_id"): c for c in board if isinstance(c, dict)}
    clauses: list[str] = []
    for option in getattr(decision, "options", ()) or ():
        meta = getattr(option, "meta", None) or {}
        eq = cards.get(meta.get("instanceId"))
        if not eq:
            continue
        if gear is not None and eq.get("instance_id") != gear.get("instance_id"):
            continue
        side = eq.get("controller_seat_id")
        if side is None:
            side = eq.get("owner_seat_id")
        is_equipment = "equipment" in str(eq.get("type_line") or "").lower() or any(
            str(s).lower() == "equipment" for s in (eq.get("subtypes") or ())
        )
        if side != local or not is_equipment:
            continue
        cost = _option_equip_mana(option, eq)
        if cost is None or cost > max_equip_mana:
            continue
        if targets is not None:
            pool = list(targets)
        else:
            slot_ids = {
                _int(t.get("targetInstanceId"))
                for slot in meta.get("targets") or []
                for t in slot.get("targets") or []
            } - {None}
            pool = [cards[iid] for iid in sorted(slot_ids) if iid in cards] if slot_ids else list(board)
        eligible = [c for c in pool if is_target_trigger_equip(state, eq, c)]
        if not eligible:
            continue
        target_names = ", ".join(
            f"{c.get('name') or 'Creature'} [id:{c.get('instance_id')}]" for c in eligible
        )
        clauses.append(f"{eq.get('name') or 'Equipment'} (Equip {{{cost}}}) -> {target_names}")
    if not clauses:
        return ""
    engine_desc = ", ".join(f"{e.card.get('name') or 'Engine'} ({e.summary})" for e in engines)
    return (
        f"TARGET-TRIGGER EQUIP PING-PONG: {engine_desc} turn cheap/free re-equips into a primary "
        "card-advantage engine, NOT a redundant loop. Legal lines: "
        + "; ".join(clauses)
        + ". Re-equip across creatures to farm every legal non-lethal trigger; recheck after each activation."
    )


def relay_cast_costs(state):
    """Cost evidence only, before typed-menu binding drops unpayable actions.

    Never appended to the legal options or used to submit a cast. Rebuilt for
    each incoming decision so a previous private quote is not carried forward.
    """
    ids = {c.get("instance_id") for c in state.get("hand") or []}
    return [
        {
            key: action[key]
            for key in ("actionType", "instanceId", "manaCost", "alternativeGrpId", "disqualifyingSourceId")
            if key in action
        }
        for action in [*(live_actions_or_none(state) or []), *(state.get("legal_actions_raw") or [])]
        if str(action.get("actionType") or "").removeprefix("ActionType_") == "Cast"
        and action.get("instanceId") in ids
    ]


def colorless_relay_note(decision, state, gear, targets):
    """Called only after validating the current free haste-equip and legal targets.

    No colored/variable/additional-cost payoff, assumed future draw, or absent
    cast action is priced. Recheck Arena after each step; this is not an executor.
    """
    local = _local_seat(state)
    board = state.get("battlefield") or []
    mine = [c for c in board if c.get("controller_seat_id") == local and not c.get("is_phased_out")]
    # Suppression/conditional activation rules are not interpreted by this helper.
    if any(
        re.search(
            r"(?:activated abilities|mana abilities)[^.\n]*(?:can't|cannot)|can't activate",
            str(c.get("oracle_text") or ""),
            re.I,
        )
        for c in board
        if not c.get("is_phased_out")
    ):
        return ""
    candidates = list(targets)
    wearer = next((c for c in mine if c.get("instance_id") == gear.get("attached_to_id")), None)
    if wearer and any(
        o.meta.get("hasteRelayMana") and o.meta.get("instanceId") == wearer.get("instance_id")
        for o in decision.options
    ):
        candidates.insert(0, wearer)
    yields = []
    for card in candidates:
        if card.get("is_tapped") or card.get("removed_abilities"):
            continue
        match = _TAP_TRIBAL.search(str(card.get("oracle_text") or "").strip())
        if not match:
            continue
        tribe = match.group(1).lower()
        amount = sum(
            tribe in {str(t).lower().removeprefix("subtype_") for t in c.get("subtypes") or []}
            or bool(re.search(rf"\b{re.escape(tribe)}\b", str(c.get("type_line") or "").lower()))
            for c in mine
        )
        if amount:
            yields.append((card, amount))
    pingpong = target_trigger_pingpong_note(decision, state, gear=gear, targets=targets)
    if not yields:
        return pingpong
    player = next((p for p in state.get("players") or [] if p.get("seat_id") == local), {})
    pool = player.get("mana_pool") or {}
    banked = max(0, _int(pool.get("C")) or 0) if isinstance(pool, dict) else 0
    total = sum(amount for _, amount in yields)
    actions = [
        *(live_actions_or_none(state) or []),
        *(state.get("legal_actions_raw") or []),
        *(state.get("_equipment_relay_costs") or []),
    ]
    payoffs = []
    for card in state.get("hand") or []:
        if (
            card.get("owner_seat_id", local) != local
            or "as an additional cost" in str(card.get("oracle_text") or "").lower()
        ):
            continue
        for action in actions:
            if (
                str(action.get("actionType") or "").removeprefix("ActionType_") != "Cast"
                or action.get("instanceId") != card.get("instance_id")
                or action.get("alternativeGrpId")
                or action.get("disqualifyingSourceId")
            ):
                continue
            costs = action.get("manaCost") or []
            if not costs:
                continue
            needed = 0
            for cost in costs:
                colors = {
                    s.lower().removeprefix("manacolor_")
                    for s in re.findall(r"[A-Za-z_]+", str(cost.get("color") or ""))
                }
                count = _int(cost.get("count"))
                if not colors or not colors <= {"generic", "colorless"} or count is None or count < 0:
                    break
                needed += count
            else:
                if banked < needed <= banked + total:
                    payoffs.append(
                        f"{card.get('name')} [id:{card.get('instance_id')}] costs {needed} generic/colorless"
                    )
            break
    if not payoffs:
        return pingpong
    steps = "; ".join(
        f"{card.get('name')} [id:{card.get('instance_id')}] taps for {amount} colorless"
        for card, amount in yields
    )
    colorless_note = (
        f"COLORLESS RELAY: {steps}; {total} colorless from these untapped producers"
        + (f" plus {banked} already banked" if banked else "")
        + ". Current Arena cast costs: "
        + "; ".join(payoffs)
        + ". Equip one legal target, wait for resolution, then use its offered Bank mana action before moving the equipment. "
        "Recheck every fresh menu. Once the spell is payable using banked mana and the current wearer, cast with auto-pay; "
        "do not tap extra creatures unnecessarily. Spend within this main phase; passing to combat loses ordinary floating mana. "
        "This is a concrete payment route, not a guarantee against responses or a requirement to cast. Compare spending the bodies' taps and moving protection."
    )
    return f"{colorless_note} {pingpong}" if pingpong else colorless_note
