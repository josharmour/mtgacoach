"""Bounded joint attack-recipient and defending-block assignment search."""

import inspect
import json
import logging
import math
import re
import time
from collections import Counter
from dataclasses import dataclass, field
from itertools import combinations, product
from typing import Any

from arenamcp import combat_solver
from arenamcp.big_board import BIG_ATTACK_MENU
from arenamcp.combat_hit import (
    TriggerKillLine,
    combat_damage_trigger_kill,
    loses_on_combat_hit,
)
from arenamcp.combat_keywords import (
    annotate_cant_be_blocked,
    attached_combat_limits,
    has_combat_keyword,
    is_creature_modified,
    is_creature_now,
    modified_conditional_keywords,
    unmet_modified_flag,
    with_attached_keywords,
)
from arenamcp.combat_loss import LossState, loss_state
from arenamcp.combat_solver import (
    _can_block,
    _cards_key,
    _has,
    _material,
    _memoized,
    _resolve_attacker,
    can_attack_next_turn,
    leaves_at_our_end_step,
    optimal_blocks,
    walker_crackback_cost,
)
from arenamcp.combat_targets import attack_candidates, recipient_key, recipient_label
from arenamcp.death_triggers import annotate_death_swings, swing_of
from arenamcp.token_lifetime import dies_anyway

logger = logging.getLogger(__name__)


def unproductive_attackers(state: dict, pending: dict | None = None) -> set[int]:
    """Known zero-power choices with no visible non-damage reason to attack.

    Preserve mandatory attacks and abstain when rules text offers an attack
    payoff, a pump trick, or damage based on toughness. Unknown power is not
    zero. Pump text only abstains while it can still reach the attacker
    (recorded game). A "this creature gets +" pump on another known
    positive-power source feeds only itself; an ambiguous "it" subject may
    name the pump's target and is not read as self; and an until-end-of-turn
    enters-trigger pump is spent once the card has outlived its entry turn.
    None of those excuse a different zero-power creature.
    """
    local = next((p.get("seat_id") for p in state.get("players", []) if p.get("is_local")), None)
    if local is None:
        return set()
    battlefield = state.get("battlefield") or []
    try:
        turn = int((state.get("turn") or {}).get("turn_number"))
    except (TypeError, ValueError):
        turn = None
    for card in battlefield:
        text = (card.get("oracle_text") or "").lower()
        if "combat damage" in text and "toughness" in text:
            return set()
        if card.get("controller_seat_id", card.get("owner_seat_id")) != local:
            continue
        if _ATTACK_WORD_PAYOFF.search(text) or _pump_reaches_zero_power(card, text, turn):
            return set()
    for card in state.get("hand") or []:
        text = (card.get("oracle_text") or "").lower()
        if re.search(r"\braid\b|you attacked this turn", text) or (
            "instant" in (card.get("type_line") or "").lower()
            and re.search(r"gets?\s+\+|base power|combat damage", text)
        ):
            return set()
    cards = {card.get("instance_id"): card for card in battlefield}
    result = set()
    for candidate in attack_candidates(state, pending) or []:
        identity = candidate.get("attackerInstanceId")
        if candidate.get("mustAttack") or identity not in cards:
            continue
        try:
            if int(cards[identity].get("power")) <= 0:
                result.add(identity)
        except (ValueError, TypeError):
            continue
    return result


# recorded game: the zero-power guard stood aside for a 0/1 Birds of Paradise on
# two pumps that could never reach it: Aberrant Manawurm's "this creature gets
# +X/+0" (a self-pump on a known positive-power source) and Nylea's Oracle's
# "When this creature enters, ... creatures you control get +X/+X ... until end
# of turn" (a one-shot trigger that resolved turns before the attack). Attack-
# trigger and keyword text still abstains the whole guard, as before; only pump
# text is judged on whether it can actually reach a different creature: a
# zero-power candidate may pump itself, an ambiguous "it" subject may name the
# pump's target, and a spent pump must be an until-end-of-turn effect that
# belongs to an enters trigger the card has outlived (never one on a later
# line, since oracle text puts each ability on its own line).
_ATTACK_WORD_PAYOFF = re.compile(
    r"\battack(?:s|ing|ed|ers?)?\b|\b(?:exert|exalted|annihilator|battle cry|myriad|melee)\b"
)
_PUMP_TEXT = re.compile(r"gets?\s+\+|base power")
# "it" is deliberately absent: "Choose target creature. It gets +2/+0" may
# refer to the target, so only an explicit "this creature"/"~" subject proves
# the pump feeds its own card.
_SELF_PUMP_SUBJECT = re.compile(r"\b(?:this creature|~)(?:'s)?\s+$")
_ENTERS_TRIGGER = re.compile(r"\bwhen(?:ever)?\s+(?:this creature|~)\s+enters\b")
_THEN_CONTINUATION = re.compile(r"^then\b")
_END_OF_TURN_DURATION = re.compile(r"\buntil end of turn\b")


def _pump_reaches_zero_power(card: dict, text: str, turn: int | None) -> bool:
    """Whether any pump on this card could still reach a zero-power attacker."""
    for match in _PUMP_TEXT.finditer(text):
        if _SELF_PUMP_SUBJECT.search(text[: match.start()]) and _pump_source_is_other(card):
            continue  # "this creature gets +X/+0" on another creature feeds only itself
        if _spent_enters_pump(card, text, turn, match.start()):
            continue  # the enters trigger resolved; its "until end of turn" pump is gone
        return True
    return False


def _pump_source_is_other(card: dict) -> bool:
    """True when a self-pump sits on a different known positive-power source.

    A zero-power (or unknown-power) creature that pumps itself can still
    reach a zero-power attacker — itself — so only a known positive-power
    source makes "this creature gets +" feed nobody the guard cares about.
    """
    power = card.get("power")
    if power is None:
        return False  # unknown power: conservative, the pump may still matter
    try:
        return int(power) > 0
    except (TypeError, ValueError):
        return False


def _spent_enters_pump(card: dict, text: str, turn: int | None, pos: int) -> bool:
    """True when the pump lives inside an enters trigger the card has outlived.

    An "until end of turn" pump from a one-shot enters trigger is spent once
    the next turn begins, so it only excuses a zero-power attacker while the
    trigger can still be live: the creature entered this turn, or the state
    does not say when it entered. The pump must itself be an until-end-of-
    turn effect (a permanent pump never expires), and it counts as part of
    the trigger when its sentence is the trigger itself or a "Then ..."
    continuation of it. A separate static or activated ability — including
    one on its own line after the trigger — keeps the guard abstaining.
    """
    if not _ENTERS_TRIGGER.search(text):
        return False
    try:
        entered = int(card.get("turn_entered_battlefield"))
    except (TypeError, ValueError):
        return False  # unknown entry turn: assume the trigger may still be live
    if turn is None or entered < 0 or entered >= turn:
        return False
    spans = _sentence_spans(text)
    index = max(i for i, (start, _) in enumerate(spans) if start <= pos)
    pump_sentence = text[spans[index][0] : spans[index][1]]
    if not _END_OF_TURN_DURATION.search(pump_sentence):
        return False  # a pump without an end-of-turn duration never expires
    while True:
        sentence = text[spans[index][0] : spans[index][1]].strip()
        if _ENTERS_TRIGGER.search(sentence):
            return True
        if index > 0 and _THEN_CONTINUATION.match(sentence):
            index -= 1
            continue
        return False


def _sentence_spans(text: str) -> list[tuple[int, int]]:
    """(start, end) spans of the sentences in ``text``.

    Splits on ". " AND on newlines: oracle text puts each ability on its own
    line, so an enters trigger must never swallow a separate ability that
    follows it across a line break.
    """
    spans = []
    start = 0
    for match in re.finditer(r"\.\s+|\n", text):
        spans.append((start, match.start()))
        start = match.end()
    spans.append((start, len(text)))
    return spans


@dataclass
class CombatChoice:
    assignments: dict[int, dict] = field(default_factory=dict)
    player_damage: int = 0
    planeswalkers_removed: list[int] = field(default_factory=list)
    crackback: int = 0
    score: float = 0
    explanation: str = ""
    bounded: bool = False
    poison_given: int = 0
    cards_milled: int = 0
    attack_life_gain: int = 0
    block_life_gain: int = 0
    line_push: bool = False


def loyalty(card: dict) -> int | None:
    """A planeswalker's loyalty: its loyalty counters, else the ``loyalty`` field.

    Loyalty IS the number of loyalty counters, and the log parser keeps that
    counter live from each GRE object update. The top-level ``loyalty`` field
    can be stale: recorded game's empowered Jace token had
    ``counters={"Loyalty": 1}`` but ``loyalty=0`` from the macOS bridge
    snapshot, so a lethal hit on it was valued at nothing.
    """
    counters = card.get("counters") or {}
    counted = next((count for kind, count in counters.items() if str(kind).lower().endswith("loyalty")), None)
    for value in (counted, card.get("loyalty")):
        if value is None or isinstance(value, bool):
            continue
        try:
            return int(value)
        except (TypeError, ValueError):
            continue
    return None


def combat_choice(state: dict, *, budget: int = 20000, deadline_s: float = 0.7) -> CombatChoice | None:
    raw = attack_candidates(state)
    if not raw:
        return None
    # Board-granted "can't be blocked" (Tetsuko Umezawa) must reach _can_block.
    annotate_cant_be_blocked(state.get("battlefield"))
    relevant = {
        key: state.get(key)
        for key in (
            "players",
            "battlefield",
            "decision_context",
            "turn",
            "annotations",
            "persistent_annotations",
            "persistentAnnotations",
            "stack",
        )
    }
    # Alternate-loss clocks live in ``zones`` (#247): without them a milled
    # library or a fresh poison count reuses the previous board's answer.
    zones = state.get("zones") or {}
    relevant["loss"] = {
        key: zones.get(key, state.get(key))
        for key in (
            "library_count",
            "library_count_source",
            "opponent_library_count",
            "opponent_library_count_source",
        )
    }
    key = ("combat_recipients", json.dumps(relevant, sort_keys=True, default=str), budget, deadline_s)
    best = _memoized(key, lambda: _search(state, raw, budget, deadline_s))
    if best is None or best.assignments or len(raw) < BIG_ATTACK_MENU:
        return best
    override = _line_search_hold_attack(state, raw, best)
    return best if override is None else override


def _line_search_hold_attack(state: dict, raw: list[dict], best: CombatChoice) -> CombatChoice | None:
    """The assessment line search's attack when the solver held every attacker on a big board.

    Ledger #212 (match 51a59f12 T14, 2026-10-20 18:35:49): 21 attackers
    (Leonardo 28/3) against a snowballing Cloud, Ex-SOLDIER board; the
    visible-board search held everything — the tokens it would lose and their
    crackback outweighed one turn's damage — while the line search's best line
    attacked, lethal on T16 with the race ahead. The hold stood (the #178
    planner push declined silently) and the opponent won: we conceded on T17
    having never attacked. A big-board hold-all is therefore judged by the
    line search: when its best line attacks with legal attackers (posture
    'attack' or 'lethal', a usable search, no unknown power/toughness), the
    solver declares that attack. Gated on ``line-search attack evaluation`` 'on' (the
    default): in shadow the declaration stays the solver's hold and the #178
    push logs what it would do.
    """
    try:
        from arenamcp.coaching_hooks import get_attack_line_hook

        hook = get_attack_line_hook()
        if hook is None:
            return None
        hook_res = hook(state)
        if hook_res is None:
            return None
        best_line, attack_ids = hook_res
    except Exception:  # the strategic layer never blocks a declaration
        logger.debug("line-search hold override failed", exc_info=True)
        return None
    if best_line is None or not attack_ids:
        return None
    allowed = set()
    for entry in raw:
        try:
            allowed.add(int(entry.get("attackerInstanceId") or 0))
        except (TypeError, ValueError):
            continue
    allowed.discard(0)
    from arenamcp.attack_tax import AttackBudget

    budget = AttackBudget(state)
    if budget.player_payment([{"instance_id": iid} for iid in attack_ids]) is None:
        return None
    if not attack_ids <= allowed:
        return None
    players = state.get("players") or []
    local = next((player for player in players if player.get("is_local")), None)
    opponent = next((player for player in players if not player.get("is_local")), None)
    if local is None or opponent is None:
        return None
    cards = {card.get("instance_id"): card for card in state.get("battlefield") or []}
    names = ", ".join(str((cards.get(i) or {}).get("name") or f"#{i}") for i in sorted(attack_ids))
    return CombatChoice(
        assignments={iid: {"playerSystemSeatId": opponent["seat_id"]} for iid in sorted(attack_ids)},
        explanation=(
            f"line search over the hold-all (#212): attack with {names} — {best_line.outcome_text()}; "
            f"the visible-board search held all ({best.explanation})"
        ),
        line_push=True,
    )


def _finishes(before: LossState, after: LossState) -> bool:
    """Whether this combat's hits end the game for ``before``'s player (#247).

    Only a *new* loss counts: a state that already shows ten poison or an empty
    library is not something this attack line caused, and scoring it as a win
    would make every option terminal.
    """
    return (after.lost and not before.lost) or (after.draw_loses and not before.draw_loses)


def _search(state: dict, raw: list[dict], budget: int, deadline_s: float) -> CombatChoice | None:
    players = state.get("players") or []
    local = next((player for player in players if player.get("is_local")), None)
    opponent = next((player for player in players if not player.get("is_local")), None)
    if local is None or opponent is None:
        return None
    local_id, opponent_id = local["seat_id"], opponent["seat_id"]
    opp_commanders = set(opponent.get("commander_ids") or ())
    your_life, opponent_life = int(local.get("life_total", 20)), int(opponent.get("life_total", 20))
    battlefield = state.get("battlefield") or []
    creatures = with_attached_keywords([card for card in battlefield if is_creature_now(card)], battlefield)
    yours = [
        card for card in creatures if card.get("controller_seat_id", card.get("owner_seat_id")) == local_id
    ]
    theirs = [
        card for card in creatures if card.get("controller_seat_id", card.get("owner_seat_id")) == opponent_id
    ]
    cards = {card["instance_id"]: card for card in battlefield if card.get("instance_id")}
    for creature in creatures:
        if creature.get("instance_id"):
            cards[creature["instance_id"]] = creature
    yours_ids = {card["instance_id"] for card in yours if card.get("instance_id")}
    blockers = [card for card in theirs if not card.get("is_tapped")]
    # Alternate-loss clocks (#247): a toxic/infect hit wins at ten poison and
    # combat mill can empty a known library, so the race is not life-only. The
    # same states feed the crackback forecast so its blocks can stop a poison
    # or mill death instead of only life damage.
    our_loss = loss_state(state)
    their_loss = loss_state(state, opponent=True)
    # Our planeswalkers: their crackback may finish one instead of hitting us.
    our_walkers = tuple(
        value
        for card in battlefield
        if card.get("controller_seat_id", card.get("owner_seat_id")) == local_id
        and "planeswalker" in str(card.get("type_line", "")).lower()
        and (value := loyalty(card)) is not None
        and value > 0
    )
    from arenamcp.attack_tax import AttackBudget

    tax_budget = AttackBudget(state)
    candidates, choices = [], []
    for entry in raw:
        identity = int(entry.get("attackerInstanceId") or 0)
        card = cards.get(identity)
        if identity not in yours_ids or card is None:
            continue
        legal = []
        for recipient in entry.get("legalDamageRecipients") or []:
            try:
                kind, target_id = recipient_key(recipient)
            except (TypeError, ValueError):
                continue
            if (kind == "player" and target_id == opponent_id) or (
                kind == "planeswalker" and target_id in cards
            ):
                legal.append(recipient)
        if not legal:
            return None
        candidates.append(card)
        # Paying an attack cost is never mandatory. A free legal recipient
        # still satisfies mustAttack and cannot be silently skipped.
        free = any(tax_budget.cost({identity: r}) == 0 for r in legal)
        choices.append(legal if entry.get("mustAttack") and free else [None, *legal])
    if not candidates:
        return None
    from arenamcp.line_search_moves import life_gain_prevented

    gain_allowed = not life_gain_prevented(battlefield, local_id, opponent_id)
    from arenamcp.combat_protection import damage_to_player_prevented

    _dtpp_params = inspect.signature(damage_to_player_prevented).parameters
    _dtpp_kwargs: dict[str, Any] = {"confirmed_only": True} if "confirmed_only" in _dtpp_params else {}
    player_dmg_prevented_by_id: dict[int, bool] = {
        card["instance_id"]: damage_to_player_prevented(state, opponent_id, source=card, **_dtpp_kwargs)
        for card in candidates
    }
    started = time.monotonic()
    remaining = budget
    best = None
    seen = set()
    # The same blocker eligibility drives both candidate ordering and the
    # complete defending assignments evaluated for each candidate.
    blockable_by = [
        {card["instance_id"] for card in candidates if _can_block(card, blocker)} for blocker in blockers
    ]
    blockable = set().union(*blockable_by)
    clean = [i for i, card in enumerate(candidates) if card["instance_id"] not in blockable]
    has_evasive_clock = any(
        _is_int(candidates[i].get("power")) and int(candidates[i]["power"]) > 0 for i in clean
    )
    our_open_mana = _untapped_mana(state, local)
    # Precompute live material values and combat-damage trigger kills once before the
    # combinatorial search loops so regex/ability-loss scans never repeat per block assignment.
    live_material_by_id: dict[int, float] = {}
    for card in theirs:
        iid = card.get("instance_id")
        if iid is not None:
            live_material_by_id[iid] = _live_material(card, battlefield) * (
                0.6 if iid in opp_commanders else 1.0
            )
    for card in yours:
        iid = card.get("instance_id")
        if iid is not None:
            live_material_by_id[iid] = float(
                _live_material(card, battlefield, evasive_clock=has_evasive_clock, is_ours=True)
            )
    trigger_kill_table: dict[tuple[int, int], TriggerKillLine | None] = {}
    for blocker, eligible in zip(blockers, blockable_by, strict=True):
        blk_id = blocker["instance_id"]
        for attacker in candidates:
            atk_id = attacker["instance_id"]
            if atk_id in eligible:
                trigger_kill_table[(atk_id, blk_id)] = combat_damage_trigger_kill(
                    attacker, blocker, battlefield, available_mana=our_open_mana
                )
    # Local read-only memo tables scoped to this single immutable board snapshot:
    # avoids repeated _cards_key/deepcopy overhead across thousands of block permutations.
    resolve_cache: dict[tuple[int, tuple[int, ...]], Any] = {}
    response_cache: dict[tuple[tuple[int, ...], tuple[int, ...], int], Any] = {}
    defend_eligible_yours = [
        card for card in yours if not card.get("is_tapped") and not leaves_at_our_end_step(card)
    ]
    can_attack_next_by_died = {
        died_flag: {
            card["instance_id"] for card in theirs if can_attack_next_turn(card, creature_died=died_flag)
        }
        for died_flag in (None, True)
    }
    has_vigilance_ids = {card["instance_id"] for card in defend_eligible_yours if _has(card, "vigilance")}
    has_survival_ids = {
        card["instance_id"] for card in candidates if _has_survival(card) and not _has(card, "vigilance")
    }
    has_menace_ids = {card["instance_id"] for card in candidates if _has(card, "menace")}
    has_lifelink_ids = {card["instance_id"] for card in candidates if _has(card, "lifelink")}

    def player_loses(damage: int, poison: int, mill: int, ends_game: bool) -> bool:
        return damage >= opponent_life or ends_game or _finishes(their_loss, their_loss.hit(poison, mill))

    def pressure(hits):
        damage = sum(hit.damage_through for hit in hits)
        poison = sum(hit.poison_given for hit in hits)
        mill = sum(hit.cards_milled for hit in hits)
        return player_loses(damage, poison, mill, any(hit.player_loses for hit in hits)), damage

    def assignments():
        yield tuple(None for _card in candidates)
        targets = {recipient_key(recipient) for options in choices for recipient in options if recipient}
        for target in sorted(targets):
            all_to_target = tuple(
                next(
                    (recipient for recipient in options if recipient and recipient_key(recipient) == target),
                    None,
                )
                for options in choices
            )
            # A mixed attack can have thousands of defenses. When the player is
            # the only recipient, try two one-defense candidates first, giving
            # visible wins priority. With competing recipients keep the joint
            # search order: the same hit could kill a walker or win the game.
            if targets == {("player", opponent_id)} and blockable and clean:
                hits = {i: _resolve_attacker(candidates[i], []) for i in clean}

                strongest = max(clean, key=lambda i: pressure((hits[i],)))
                singleton = (strongest,)
                combined_win = pressure(hits.values())[0] and not pressure((hits[strongest],))[0]
                seeds = (clean, singleton) if combined_win else (singleton, clean)
                for indices in seeds:
                    selected = set(indices)
                    yield tuple(
                        recipient if i in selected else None for i, recipient in enumerate(all_to_target)
                    )
            # If the return swing deals at least our current life, compare gaining
            # life on attack with gaining it on blocks before the larger search.
            if (
                blockable
                and gain_allowed
                and len(candidates) > 1
                and best is not None
                and best.crackback >= your_life
            ):
                group = {card["instance_id"] for card, r in zip(candidates, all_to_target, strict=True) if r}
                defenses = math.prod(1 + len(group & eligible) for eligible in blockable_by)
                if defenses <= min(remaining, combat_solver.BIG_BLOCK_SEARCH):
                    yield all_to_target
                gains = [
                    _resolve_attacker(card, []).life_gained if recipient else 0
                    for card, recipient in zip(candidates, all_to_target, strict=True)
                ]
                if max(gains) > 0:
                    index = gains.index(max(gains))
                    yield tuple(r if i == index else None for i, r in enumerate(all_to_target))
            yield all_to_target
        yield from product(*choices)

    for selection in assignments():
        if any(recipient not in options for recipient, options in zip(selection, choices, strict=True)):
            continue
        signature = tuple(recipient_key(recipient) if recipient else None for recipient in selection)
        if signature in seen:
            continue
        seen.add(signature)
        if best is not None and (remaining <= 0 or time.monotonic() - started > deadline_s):
            best.bounded = True
            break
        attacking = [card for card, recipient in zip(candidates, selection, strict=True) if recipient]
        mapping = {
            card["instance_id"]: recipient
            for card, recipient in zip(candidates, selection, strict=True)
            if recipient
        }
        payment = tax_budget.payment(mapping)
        if payment is None:
            continue
        block_options = [
            [None, *(card["instance_id"] for card in attacking if card["instance_id"] in eligible)]
            for eligible in blockable_by
        ]
        cost = 1
        for options in block_options:
            cost *= len(options)
        if cost > remaining:
            if best is not None:
                best.bounded = True
            continue
        worst = None
        for blocks in product(*block_options):
            if best is not None and time.monotonic() - started > deadline_s:
                best.bounded = True
                remaining = 0
                worst = None
                break
            remaining -= 1
            counts = Counter(identity for identity in blocks if identity is not None)
            if any(
                card["instance_id"] in has_menace_ids and counts[card["instance_id"]] == 1
                for card in attacking
            ):
                continue
            damage = Counter()
            poison_given = 0
            cards_milled = 0
            attack_life_gain = 0
            ends_game = False
            dead_attackers, dead_blockers = set(), set()
            open_mana_left = our_open_mana
            for attacker in attacking:
                atk_id = attacker["instance_id"]
                assigned = [
                    blocker for blocker, identity in zip(blockers, blocks, strict=True) if identity == atk_id
                ]
                res_key = (atk_id, tuple(b["instance_id"] for b in assigned))
                outcome = resolve_cache.get(res_key)
                if outcome is None:
                    outcome = _resolve_attacker(attacker, assigned)
                    resolve_cache[res_key] = outcome
                if gain_allowed:
                    attack_life_gain += outcome.life_gained
                recipient = recipient_key(mapping[atk_id])
                if recipient == ("player", opponent_id) and player_dmg_prevented_by_id.get(atk_id, False):
                    if gain_allowed and atk_id in has_lifelink_ids and outcome.damage_through > 0:
                        attack_life_gain -= outcome.damage_through
                else:
                    damage[recipient] += outcome.damage_through
                    if recipient == ("player", opponent_id):
                        poison_given += outcome.poison_given
                        cards_milled += outcome.cards_milled
                        ends_game |= outcome.player_loses
                if outcome.attacker_died:
                    dead_attackers.add(atk_id)
                dead_blockers.update(card["instance_id"] for card in outcome.blockers_died)
                if len(assigned) == 1 and not outcome.blockers_died:
                    blk_id = assigned[0]["instance_id"]
                    trigger_kill = trigger_kill_table.get((atk_id, blk_id))
                    if trigger_kill is not None and trigger_kill.mana_spent <= open_mana_left:
                        dead_blockers.add(blk_id)
                        open_mana_left -= trigger_kill.mana_spent
            # Fleeting Effigy returns to hand at our end step: no blocker next
            # turn, so its attack is free (2026-10-19 T10, match 92c09c7a).
            defenders = [
                card
                for card in defend_eligible_yours
                if card["instance_id"] not in dead_attackers
                and card["instance_id"] not in payment.tapped_creatures
                and (card["instance_id"] not in mapping or card["instance_id"] in has_vigilance_ids)
            ]
            died = True if (dead_attackers or dead_blockers) else None
            can_crack_ids = can_attack_next_by_died[died]
            survivors = [
                card
                for card in theirs
                if card["instance_id"] not in dead_blockers and card["instance_id"] in can_crack_ids
            ]
            life_after_attack = your_life + attack_life_gain
            resp_key = (
                tuple(card["instance_id"] for card in survivors),
                tuple(card["instance_id"] for card in defenders),
                life_after_attack,
            )
            if resp_key in response_cache:
                response = response_cache[resp_key]
            else:
                response = guarded_block_plan(
                    survivors, defenders, life_after_attack, max_options=2000, defender=our_loss
                )
                response_cache[resp_key] = response
            crackback = response.damage_through if response else 0
            block_life_gain = response.blocker_life_gained if response and gain_allowed else 0
            net_counterattack = crackback - block_life_gain
            crack_poison = response.poison_given if response else 0
            crack_milled = response.cards_milled if response else 0
            crackback_loses = bool(response and response.player_loses)
            player_damage = damage[("player", opponent_id)]
            removed = []
            walker_value = 0.0
            for (kind, identity), amount in damage.items():
                if kind != "planeswalker":
                    continue
                remaining_loyalty = loyalty(cards[identity])
                if remaining_loyalty is not None and remaining_loyalty > 0:
                    if amount >= remaining_loyalty:
                        removed.append(identity)
                        walker_value += 9 + min(remaining_loyalty, 6)
                    else:
                        walker_value += min(amount, remaining_loyalty) * 0.5
            # An opposing commander returns to the command zone rather than
            # staying permanently gone, so trading into it is worth less
            # material credit than permanently removing a non-commander card
            # (2026-11-22 match 639f4fba T15: Titan of Industry into Aerid).
            material = sum(live_material_by_id.get(identity, 0.0) for identity in dead_blockers) - sum(
                live_material_by_id.get(identity, 0.0) for identity in dead_attackers
            )
            # A clean/favorable forced trade (dead_blockers non-empty, material >= 0) carries
            # initiative value: opponent must either trade equal/better material or take face damage.
            # Keep the conservative face-damage weight (5) when throwing away an attacker for zero
            # blockers killed so we never chump-attack into a bigger blocker for minor chip damage.
            trade_initiative = 0.25 if (dead_blockers and material >= 0.0) else 0.0
            survival_tap_bonus = sum(
                0.3
                for card in attacking
                if card["instance_id"] not in dead_attackers and card["instance_id"] in has_survival_ids
            )
            dmg_weight = 5 if (dead_attackers and not dead_blockers) else 10
            score = (
                player_damage * dmg_weight / max(1, opponent_life - player_damage)
                + walker_value
                + material
                + trade_initiative
                + survival_tap_bonus
                + (attack_life_gain - net_counterattack) * 6 / max(1, life_after_attack - net_counterattack)
                - walker_crackback_cost(crackback, life_after_attack, our_walkers)
            )
            if player_loses(player_damage, poison_given, cards_milled, ends_game):
                score = 10000
            elif (
                net_counterattack >= life_after_attack
                or crackback_loses
                or _finishes(our_loss, our_loss.hit(crack_poison, crack_milled))
            ):
                score = -1000 + material
            evaluated = CombatChoice(
                mapping,
                player_damage,
                removed,
                crackback,
                score,
                poison_given=poison_given,
                cards_milled=cards_milled,
                attack_life_gain=attack_life_gain,
                block_life_gain=block_life_gain,
            )
            if worst is None or evaluated.score < worst.score:
                worst = evaluated
        if worst is not None:
            # Equal scores used to keep the first all-in attack, including
            # zero-power mana creatures. Prefer real pressure at equal value,
            # then keep unnecessary attackers available for mana and defense.
            tied = best is not None and math.isclose(worst.score, best.score, abs_tol=1e-9)
            if (
                best is None
                or (worst.score > best.score and not tied)
                or (
                    tied
                    and (worst.player_damage, -len(worst.assignments))
                    > (best.player_damage, -len(best.assignments))
                )
            ):
                best = worst
    if best is not None:
        attacks = (
            "; ".join(
                f"{cards[identity]['name']} -> {recipient_label(recipient, state)}"
                for identity, recipient in best.assignments.items()
            )
            or "hold all attackers"
        )
        removed_names = (
            ", ".join(cards[identity]["name"] for identity in best.planeswalkers_removed) or "none"
        )
        hits = f"{best.player_damage} damage to player"
        if best.poison_given or best.cards_milled:
            hits += f", {best.poison_given} poison, {best.cards_milled} milled"
        if best.attack_life_gain:
            hits += f", you gain {best.attack_life_gain} life"
        best.explanation = f"{attacks}; {hits}, planeswalkers removed: {removed_names}; counterattack {best.crackback}. Approximate visible-board search; unknown tricks and triggers excluded."
        if any(_has(cards[identity], "vigilance") for identity in best.assignments if identity in cards):
            best.explanation += " Vigilance attackers do not tap and stay untapped to block."
        if any(
            _has_survival(cards[identity]) and not _has(cards[identity], "vigilance")
            for identity in best.assignments
            if identity in cards
        ):
            best.explanation += " Attacking taps Survival creatures to trigger Survival in Main 2."
        trigger_notes = [
            kill.advisory
            for identity in best.assignments
            if identity in cards
            for blocker in blockers
            if (kill := trigger_kill_table.get((identity, blocker["instance_id"]))) is not None
        ]
        if trigger_notes:
            best.explanation += " " + trigger_notes[0]
    return best


# --- Losing-attack guard ------------------------------------------------------
#
# recorded game: the model sent a lone 1/1 Fblthp at a 1-loyalty Jace
# token past an untapped 3/2 Keeper of the Quiet Hour with both our lands
# tapped. Keeper blocked, Fblthp died, Jace and Keeper survived. The bridge's
# solver override only reviews player-only attacks without explicit
# recipients, and the zero-power filter ignores 1-power creatures, so nothing
# stood between the plan and submission. Everything below is deliberately
# conservative: any visible reason the attack might gain something keeps it.

# The attacker's own text: attack/block/death payoffs, evasion, and fight
# value. A combat-damage-to-a-player payoff (Fblthp's draw) needs the attacker
# to connect, which is exactly what the blocker prevents, so it is not here.
_ATTACKER_PAYOFF = re.compile(
    r"\battack(?:s|ing|ed|ers?)?\b|\bblock(?:s|ed|ing|ers?)?\b"
    r"|\bdies\b|\bdie\b|leaves the battlefield|put into (?:a|your|its owner's|their owner's) graveyard"
    r"|\bis dealt (?:combat )?damage\b|\bdeals? (?:combat )?damage to (?:a|another|that|target|each) creature\b"
    r"|\b(?:mobilize|exert|exalted|annihilator|battle cry|myriad|melee|afflict|bushido|rampage|flanking|provoke"
    r"|dethrone|mentor|training|renown|ninjutsu|undying|persist|skulk|shadow|horsemanship|fear|intimidate"
    r"|protection|daunt|[a-z]+walk)\b"
)
# An attack trigger that only pings is worth its number, not the creature.
# 2026-10-19 10:25 T15 (match a51dea64): Hired Claw 2/3 ("Whenever you attack
# with one or more Lizards, this creature deals 1 damage to target opponent")
# attacked into two untapped Lyra Dawnbringers; one blocked, killed it and
# gained 6. Its "attack" text had exempted it from the guard.
_ATTACK_PING = re.compile(
    r"^whenever (?:you attack with [^,.]+|[^,.]+? attacks?),\s*"
    r"(?:(?:this creature|it|~|cardname|[^,.]+?) deals (?P<d>\d+) damage to "
    r"(?:target opponent|each opponent|defending player|target player|the player it's attacking)"
    r"|(?:each opponent|defending player|target opponent) loses (?P<l>\d+) life"
    r"|you gain (?P<g>\d+) life)\.?$"
)


def _attack_payoff(card: dict) -> int | None:
    """None when its own text has an attack/block/death payoff the guard can't price.

    Otherwise the damage or life its attack triggers are worth (0: no payoff).
    """
    value = 0
    for line in _rules_text(card).splitlines():
        line = line.strip()
        if not _ATTACKER_PAYOFF.search(line):
            continue
        ping = _ATTACK_PING.match(line)
        if ping is None:
            return None
        value += int(ping.group("d") or ping.group("l") or ping.group("g"))
    return value


def _attack_ping_damage(card: dict) -> int:
    """Damage or life loss its attack triggers deal the opponent (lifegain left out)."""
    total = 0
    for line in _rules_text(card).splitlines():
        ping = _ATTACK_PING.match(line.strip())
        if ping is not None:
            total += int(ping.group("d") or ping.group("l") or 0)
    return total


# Our other permanents: anything that pays off creatures attacking, blocking
# restrictions, or creatures dying.
_SIDE_PAYOFF = re.compile(
    r"\battack(?:s|ing|ed|ers?)?\b|\bblock(?:s|ed|ing|ers?)?\b|\b(?:exalted|battle cry|myriad|melee)\b"
    r"|\bwhenever (?:a|an|another|one or more|each)\b[^.]*?\b(?:dies|die)\b"
    r"|put into a graveyard from the battlefield"
)
# An attack payoff limited to a creature type rewards only attackers of that
# type. 2026-10-19 (match f9e0ec3b): Hired Claw's "Whenever you attack with
# one or more Lizards" switched the guard off for every attacker.
_TYPED_ATTACK = re.compile(
    r"\battack with (?:one or more |two or more |a |an |another )?(?P<a>[a-z]+?)s?\b"
    r"|\b(?:one or more|a|an|another|each) (?:other )?(?P<b>[a-z]+?)s? you control attacks?\b"
)
_GENERIC_TYPES = frozenset({"creature", "creatures", "permanent", "token", "nontoken"})


def _typed_attack_payoff(text: str) -> frozenset[str] | None:
    """Creature types a side payoff is limited to; None when it rewards any attacker.

    Empty when the text pays off nothing (``_SIDE_PAYOFF`` does not match).
    """
    if not _SIDE_PAYOFF.search(text):
        return frozenset()
    types, masked = set(), text
    for match in _TYPED_ATTACK.finditer(text):
        kind = match.group("a") or match.group("b")
        if kind in _GENERIC_TYPES:
            continue
        types.add(kind)
        masked = masked.replace(match.group(0), " ")
    return None if _SIDE_PAYOFF.search(masked) else frozenset(types)


def _has_type(card: dict, kind: str) -> bool:
    words = set(re.findall(r"[a-z]+", _types(card)))
    return kind in words or (kind.endswith("ve") and f"{kind[:-2]}f" in words)


_HAND_PAYOFF = re.compile(r"\braid\b|\bmorbid\b|attacked this turn|died this turn")
_CANT_BLOCK = re.compile(r"can(?:'|no)t block|can block only")
_ANSWER_SEARCH_LIMIT = 20_000


def _rules_text(card: dict) -> str:
    """Lower-case rules text without markup or reminder text."""
    text = re.sub(r"<[^>]*>", "", card.get("oracle_text") or "").lower()
    # Arena writes hybrid symbols in parentheses inside braces ("{o1o(U/R)}");
    # park every brace group so only real reminder text is removed.
    symbols = re.findall(r"\{[^}]*\}", text)
    text = re.sub(r"\{[^}]*\}", lambda _m, n=iter(range(len(symbols))): f"\x00{next(n)}\x00", text)
    while re.search(r"\([^()]*\)", text):
        text = re.sub(r"\([^()]*\)", "", text)
    return re.sub(r"\x00(\d+)\x00", lambda match: symbols[int(match.group(1))], text)


def _types(card: dict) -> str:
    return f"{card.get('type_line') or ''} {' '.join(card.get('card_types') or [])}".lower()


def _controller(card: dict) -> int | None:
    return card.get("controller_seat_id", card.get("owner_seat_id"))


def _mana_symbols(cost: str) -> list[str]:
    """Mana symbols in a cost; Arena writes several per brace ("{o1o(U/R)}")."""
    symbols = []
    for group in re.findall(r"\{([^}]*)\}", cost.lower()):
        symbols.extend(token for token in re.split(r"[o\s]+", group) if token)
    return symbols


def _mana_value(cost: str) -> int:
    """Total mana a cost asks for; colors are ignored, which only overstates affordability."""
    value = 0
    for symbol in _mana_symbols(cost):
        if symbol.isdigit():
            value += int(symbol)
        elif symbol not in ("t", "q", "x"):
            value += 1
    return value


def _activated_abilities(card: dict) -> list[tuple[str, str]]:
    """(cost, effect) of non-mana, non-loyalty activated abilities without a sorcery-speed limit."""
    abilities = []
    for line in _rules_text(card).splitlines():
        line = line.strip()
        if ":" not in line or re.match(r"(?:when|whenever|at the beginning|if|as long as)\b", line):
            continue
        cost, effect = line.split(":", 1)
        if re.match(r"\s*[+\-−–]?\s*(?:\d+|x)\s*$", cost):
            continue  # planeswalker loyalty ability: sorcery speed
        if re.search(r"\badd\b[^.]*?(?:\{|\bmana\b)", effect):
            continue  # mana ability
        if re.search(r"activate only as a sorcery", effect):
            continue
        abilities.append((cost, effect))
    return abilities


# What an affordable instant-speed play can do to OUR attack (2026-10-13
# recorded game: a 1/1 attacked into four untapped blockers because the
# guard counted Divining Duelist -- a flash tapper that removes one blocker --
# and Heartwood Crafter's prepared SORCERY as tricks that could save it).
_SAVES_ATTACKER = re.compile(
    r"\bgets? \+\d+/\+\d+|\bindestructible\b|\bhexproof\b|\bfirst strike\b|\bprotection from\b"
    r"|can't be blocked|prevent all (?:combat )?damage|\bphases? out\b|\+\d+/\+\d+ counter"
    # Shrinking the blocker saves the attacker; a sacrifice outlet cashes it in.
    r"|\bgets? [-−]\d+/[-−+]?\d+|\bsacrifice (?:a|an|another|this) creature"
)
_REMOVES_BLOCKER = re.compile(
    r"\btap target creature|\bstun counter|\b(?:destroy|exile) target (?:[a-z]+ )*?creature"
    r"|deals? (?:\d+|x) damage to (?:any target|target (?:[a-z]+ )*?creature)"
    r"|target creature can't block|return target (?:[a-z]+ )*?creature to its owner's hand"
)
# A pump that only makes a creature bigger. It saves an attacker only when the
# bigger creature is no longer answered: Hired Claw's own {1}{R} +1/+1 counter
# made it a 2/3, and an untapped 4/4 still ate it (2026-10-19 T10, match
# abde2a07), yet the guard stepped aside for it as for any pump.
_PUMP = re.compile(
    r"\bgets? \+(?P<p>\d+)/\+(?P<t>\d+)"
    r"|\b(?P<n>a|an|one|two|three|\d+) \+1/\+1 counters?\b"
)
# Arena's ability text says "this" alone ("Put a +1/+1 counter on this.").
_PUMP_SELF = re.compile(r"\b(?:this creature|this permanent|cardname)\b|~|\bthis(?=\s*(?:[.,;]|$|gets?\b))")
_PUMP_OTHERS = re.compile(r"\btarget\b|\beach (?:other )?creature|\bcreatures you control\b|\banother\b")


def _pump_only(text: str | None) -> tuple[int, int, bool] | None:
    """(power, toughness, self only) when a play's only attacker-saving effect is a plain pump.

    None when there is no pump or it comes with anything else that could save
    an attacker (indestructible, first strike, protection, a shrink ...).
    """
    if not text:
        return None
    pumps = list(_PUMP.finditer(text))
    if not pumps or _SAVES_ATTACKER.search(_PUMP.sub(" ", text)):
        return None
    power = toughness = 0
    for pump in pumps:
        if pump.group("p"):
            power += int(pump.group("p"))
            toughness += int(pump.group("t"))
        else:
            count = pump.group("n")
            amount = int(count) if count.isdigit() else _COUNT_WORDS[count]
            power += amount
            toughness += amount
    return power, toughness, bool(_PUMP_SELF.search(text)) and not _PUMP_OTHERS.search(text)


def _pumped(card: dict, power: int, toughness: int) -> dict:
    return {**card, "power": int(card["power"]) + power, "toughness": int(card["toughness"]) + toughness}


_ONCE_EACH_TURN = re.compile(r"\bonly once each turn\b|\bactivate only once\b")


def _pump_activations(text: str, cost: int, mana: int, *, ability: bool) -> int | None:
    """How many times an affordable pump can be used now; None when it is free and repeatable."""
    if not ability or _ONCE_EACH_TURN.search(text):
        return 1
    if cost <= 0:
        return None
    return max(1, mana // cost)


def _prepared_spell(card: dict) -> dict | None:
    """The spell a prepared creature can copy: its linked face, or None when unknown."""
    faces = card.get("related_faces")
    if faces is None and card.get("grp_id"):
        try:
            from arenamcp.match_context import _local_card

            faces = _local_card(int(card["grp_id"]), int(time.monotonic() // 30)).get("related_faces")
        except Exception:
            faces = None
    for face in faces or []:
        kind = str(face.get("type_line") or "").lower()
        if "instant" in kind or "sorcery" in kind:
            return face
    return None


def _untapped_mana(state: dict, local: dict) -> int:
    total = 0
    for card in state.get("battlefield") or []:
        if _controller(card) != local.get("seat_id") or card.get("is_tapped"):
            continue
        raw = (card.get("oracle_text") or "").lower()
        if "land" in _types(card) or re.search(r"\badd\b[^.]*?(?:\{|\bmana\b)", raw):
            total += 1
    pool = local.get("mana_pool") or {}
    amounts = pool.values() if isinstance(pool, dict) else pool if isinstance(pool, list) else []
    for amount in amounts:
        if isinstance(amount, (int, float)) and not isinstance(amount, bool):
            total += max(0, int(amount))
        elif amount:
            total += 1
    return total


def _possible_tricks(
    state: dict, local: dict, attacker_ids: set[int] | None = None
) -> list[tuple[str, int, str | None, int | None]]:
    """Instant-speed plays visible to us now, as (source, mana value, effect text, permanent id).

    0 means free; the text is None when the effect is unknown (treated as a
    trick that could matter). The id is the battlefield permanent whose
    ability it is (None for cards in hand or graveyard): a self-pump helps
    only that creature.
    """
    seat = local.get("seat_id")
    tricks = []
    for card in state.get("hand") or []:
        if _controller(card) not in (None, seat):
            continue
        text = _rules_text(card)
        flash = "flash" in (card.get("keywords") or ()) or re.search(r"(?m)^\s*flash\b", text)
        if "instant" not in _types(card) and not flash:
            continue
        alternative = re.search(r"rather than pay|without paying|\bconvoke\b|\bdelve\b|\bimprovise\b", text)
        if not alternative:
            from arenamcp.combat_trick_mana import missing_trick_color

            if missing_trick_color(state, local, card, attacker_ids or set()):
                continue
        cost = 0 if alternative else _mana_value(card.get("mana_cost") or "")
        tricks.append((card.get("name") or "an instant", cost, text, None))
    for card in state.get("graveyard") or []:
        if card.get("owner_seat_id", seat) != seat or "instant" not in _types(card):
            continue
        text = _rules_text(card)
        if re.search(r"\b(?:flashback|jump-start|retrace|escape)\b", text):
            flashback = re.search(r"flashback\s*\S?\s*((?:\{[^}]*\})+)", text)
            cost = flashback.group(1) if flashback else card.get("mana_cost") or "{1}"
            tricks.append((card.get("name") or "a graveyard instant", max(1, _mana_value(cost)), text, None))
    for card in state.get("battlefield") or []:
        if _controller(card) != seat or "planeswalker" in _types(card):
            continue
        name = card.get("name") or "a permanent"
        if re.search(r"\bprepared\b", _rules_text(card)):
            spell = _prepared_spell(card)
            if spell is None:
                tricks.append((name, 1, None, None))  # unknown spell: assume it could matter
            elif "instant" in str(spell.get("type_line") or "").lower():
                text = str(spell.get("oracle_text") or "").lower()
                tricks.append((name, max(1, _mana_value(spell.get("mana_cost") or "{1}")), text, None))
            # A prepared sorcery cannot be cast in combat.
        raw = (card.get("oracle_text") or "").lower()
        is_mana_source = not card.get("is_tapped") and (
            "land" in _types(card) or bool(re.search(r"\badd\b[^.]*?(?:\{|\bmana\b)", raw))
        )
        for cost, effect in _activated_abilities(card):
            symbols = _mana_symbols(cost)
            if "t" in symbols and card.get("is_tapped"):
                continue
            tap_self_mana = 1 if ("t" in symbols and is_mana_source) else 0
            tricks.append(
                (
                    name,
                    _mana_value(cost) + tap_self_mana,
                    f"{cost}: {effect}".lower(),
                    card.get("instance_id"),
                )
            )
    return tricks


def _trick_changes_combat(text: str | None, attackers: list[dict], blockers: list[dict]) -> bool:
    """Whether a play could keep the planned attack from simply feeding a blocker.

    Unknown effects and anything that saves an attacker count; removing or
    tapping one blocker counts only when the rest can no longer answer every
    attacker; anything else (card draw, untap, surveil) does not.
    """
    if text is None or _SAVES_ATTACKER.search(text):
        return True
    if _REMOVES_BLOCKER.search(text):
        return any(
            _full_answer(attackers, [b for b in blockers if b is not removed]) is None for removed in blockers
        )
    return False


def _resolved_this_turn(state: dict) -> list[dict]:
    """Our spells that resolved this turn (their effects may not show on the board)."""
    turn = (state.get("turn") or {}).get("turn_number")
    known = {
        card.get("instance_id"): card
        for zone in ("graveyard", "exile", "battlefield")
        for card in state.get(zone) or []
    }
    resolved = []
    for event in state.get("recent_events") or []:
        if (
            isinstance(event, dict)
            and event.get("turn") == turn
            and (event.get("category") == "Resolve" or event.get("type") == "resolution_complete")
            and event.get("instance_id") in known
        ):
            resolved.append(known[event["instance_id"]])
    return resolved


def _is_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _eligible_blockers(state: dict, opponent_seat: int) -> list[dict]:
    blockers = []
    limits = attached_combat_limits(state.get("battlefield") or [])
    for card in state.get("battlefield") or []:
        if (
            limits.get(card.get("instance_id"), (False, False))[1]
            or _controller(card) != opponent_seat
            or not is_creature_now(card)
            or card.get("is_tapped")
            or card.get("is_attacking")
            or card.get("is_phased_out")
            or not _is_int(card.get("power"))
            or not _is_int(card.get("toughness"))
            or _CANT_BLOCK.search(_rules_text(card))
        ):
            continue
        damage = card.get("damage")
        if _is_int(damage) and damage > 0:
            # Marked damage makes the blocker easier to kill: never overrate it.
            card = {**card, "toughness": card["toughness"] - damage}
        blockers.append(card)
    return blockers


_CREW_COST_RE = re.compile(r"\bcrew\s+(\d+)\b", re.I)


def _parse_int_pt(card_like: Any) -> tuple[int, int] | None:
    """Parse integer (power, toughness) from a card dict or CardInfo/MTGACard object."""
    if card_like is None:
        return None
    if isinstance(card_like, dict):
        power, toughness = card_like.get("power"), card_like.get("toughness")
    else:
        power, toughness = getattr(card_like, "power", None), getattr(card_like, "toughness", None)
    if _is_int(power) and _is_int(toughness):
        return int(power), int(toughness)
    try:
        p_str = "" if power is None else str(power).strip()
        t_str = "" if toughness is None else str(toughness).strip()
        if not p_str or not t_str:
            return None
        return int(p_str), int(t_str)
    except (TypeError, ValueError):
        return None


def _vehicle_printed_stats(card: dict) -> tuple[int, int] | None:
    """Return printed (power, toughness) for an uncrewed Vehicle, or None if unknown/variable."""
    direct = _parse_int_pt(card)
    if direct is not None:
        return direct
    name = str(card.get("name") or "").strip()
    grp_id = card.get("grp_id") or card.get("grpId")
    if not name and not grp_id:
        return None
    try:
        from arenamcp.card_db import get_card_database

        db = get_card_database()
    except Exception:
        return None
    raw = getattr(db, "get_raw_mtgadb", lambda: None)()
    if raw is not None:
        try:
            if _is_int(grp_id) and int(grp_id) > 0:
                parsed = _parse_int_pt(raw.get_card(int(grp_id)))
                if parsed is not None:
                    return parsed
            if name and hasattr(raw, "grp_ids_by_name"):
                for gid in raw.grp_ids_by_name(name) or ():
                    parsed = _parse_int_pt(raw.get_card(gid))
                    if parsed is not None:
                        return parsed
        except Exception:
            pass
    if not name:
        return None
    try:
        parsed = _parse_int_pt(db.get_card_by_name(name))
        if parsed is not None:
            return parsed
        # MTGJSONAdapter returns empty power/toughness on name lookups; fall through to other sources.
        for source in getattr(db, "_sources", ()) or ():
            parsed = _parse_int_pt(source.get_card_by_name(name))
            if parsed is not None:
                return parsed
    except Exception:
        return None
    return None


def _untapped_crewers(battlefield: list[dict], opponent_seat: int) -> list[dict]:
    """Opponent's untapped creatures with positive power (summoning sickness does not stop crewing)."""
    return [
        card
        for card in battlefield
        if isinstance(card, dict)
        and _controller(card) == opponent_seat
        and is_creature_now(card)
        and not card.get("is_tapped")
        and not card.get("is_attacking")
        and not card.get("is_phased_out")
        and _is_int(card.get("power"))
        and int(card["power"]) > 0
    ]


def _crew_subset(crewers: list[dict], crew_cost: int, blocker_ids: set) -> list[dict] | None:
    """Pick a minimal-power subset of untapped creatures able to pay ``crew_cost``."""
    singletons = [c for c in crewers if int(c["power"]) >= crew_cost]
    if singletons:
        best = min(
            singletons,
            key=lambda c: (
                1 if c.get("instance_id") in blocker_ids else 0,
                int(c["power"]),
                int(c.get("toughness") or 0),
            ),
        )
        return [best]
    ordered = sorted(
        crewers,
        key=lambda c: (
            1 if c.get("instance_id") in blocker_ids else 0,
            int(c["power"]),
            int(c.get("toughness") or 0),
        ),
    )
    picked: list[dict] = []
    total = 0
    for c in ordered:
        picked.append(c)
        total += int(c["power"])
        if total >= crew_cost:
            return picked
    return None


def crewable_vehicle_blockers(state: dict, opponent_seat: int | None) -> list[dict]:
    """Untapped opponent Vehicles that untapped creatures (even summoning-sick) can crew to block."""
    if opponent_seat is None:
        return []
    battlefield = state.get("battlefield") or []
    limits = attached_combat_limits(battlefield)
    crewers = _untapped_crewers(battlefield, opponent_seat)
    if not crewers:
        return []
    crew_pool_power = sum(int(c["power"]) for c in crewers)
    vehicles: list[dict] = []
    for card in battlefield:
        if not isinstance(card, dict):
            continue
        if (
            limits.get(card.get("instance_id"), (False, False))[1]
            or _controller(card) != opponent_seat
            or is_creature_now(card)
            or card.get("is_tapped")
            or card.get("is_phased_out")
            or _CANT_BLOCK.search(_rules_text(card))
        ):
            continue
        oracle = str(card.get("oracle_text") or "")
        match = _CREW_COST_RE.search(oracle)
        if not match:
            continue
        crew_cost = int(match.group(1))
        if crew_cost <= 0 or crew_pool_power < crew_cost:
            continue
        stats = _vehicle_printed_stats(card)
        if stats is None:
            continue
        power, toughness = stats
        damage = card.get("damage")
        if _is_int(damage) and damage > 0:
            toughness -= damage
        card_types = list(card.get("card_types") or ())
        if not any(str(t).lower() == "creature" for t in card_types):
            card_types.append("Creature")
        vehicles.append(
            {
                **card,
                "card_types": card_types,
                "power": power,
                "toughness": toughness,
                "_crew_cost": crew_cost,
                "_crew_pool_power": crew_pool_power,
                "_crewable_vehicle": True,
            }
        )
    return vehicles


def _crewed_blocker_variants(
    state: dict, opponent_seat: int | None, base_blockers: list[dict]
) -> list[tuple[dict, list[dict]]]:
    """Return (vehicle_card, blocker_list_after_crewing) variants for up to 4 crewable Vehicles."""
    vehicles = crewable_vehicle_blockers(state, opponent_seat)
    if not vehicles:
        return []
    battlefield = state.get("battlefield") or []
    crewers = _untapped_crewers(battlefield, opponent_seat)
    blocker_ids = {c.get("instance_id") for c in base_blockers}
    variants: list[tuple[dict, list[dict]]] = []
    for vehicle in vehicles[:4]:
        picked = _crew_subset(crewers, int(vehicle["_crew_cost"]), blocker_ids)
        if not picked:
            continue
        tapped_ids = {c.get("instance_id") for c in picked}
        remaining_base = [c for c in base_blockers if c.get("instance_id") not in tapped_ids]
        enriched_vehicle = with_attached_keywords([vehicle], battlefield)[0]
        variants.append((vehicle, [*remaining_base, enriched_vehicle]))
    return variants


_EVASION_CLAIM_RE = re.compile(
    r"\b(?:evasive|flying|flyer|flier|unblockable|uncontested|free attack|in the air"
    r"|can(?:'|no)t be blocked|can(?:'|no)t block|swings? uncontested)\b",
    re.I,
)
_TRADE_INTENT_RE = re.compile(r"\btrad(?:e|es|ing)\b", re.I)


def _group_can_block(attacker: dict, group: list[dict]) -> bool:
    if not group or (_has(attacker, "menace") and len(group) < 2):
        return False
    return all(_can_block(attacker, blocker) for blocker in group)


def _modified_would_change_block(attacker: dict, group: list[dict], battlefield: list[dict] | None) -> bool:
    """True when an unmodified creature's conditional keywords would stop or survive this block."""
    oracle = str(attacker.get("oracle_text") or "")
    cond_kws = modified_conditional_keywords(oracle)
    if not cond_kws:
        return False
    if is_creature_modified(attacker, battlefield=battlefield):
        return False
    hypothetical = {
        **attacker,
        "keywords": list({*(attacker.get("keywords") or ()), *cond_kws}),
    }
    if not _group_can_block(hypothetical, group):
        return True
    hyp_outcome = _resolve_attacker(hypothetical, group)
    return not hyp_outcome.attacker_died or hyp_outcome.damage_through > 0


def _names_any(sentence: str, cards: list[dict]) -> bool:
    """The sentence names one of the cards (full name, or a distinctive word of it)."""
    lowered = sentence.lower()
    for card in cards:
        name = str(card.get("name") or "").lower()
        if not name:
            continue
        if name in lowered or name.split(",")[0] in lowered:
            return True
        if any(
            len(word) >= 4 and re.search(rf"\b{re.escape(word)}\b", lowered)
            for word in re.findall(r"[a-z']+", name)
        ):
            return True
    return False


def _false_evasion_trade(attacker: dict, group: list[dict], outcome, strategy_text: str) -> bool:
    """A trade the plan did not price: its evasion claim is wrong against these blockers, and we lose more.

    2026-10-19 08:09:19 (match a74bbc90): the plan said "flying" and the guard
    held Slickshot Show-Off 1/2 back from Moseo, Vein's New Dean 2/1, a flier
    that trades with it, as if Slickshot died for nothing. A claim counts only
    when its sentence names the attacker or one of these blockers and these
    blockers actually defeat it (a flying claim needs a flier or reach among
    them, or an attacker that doesn't fly); and a trade that takes as much
    material as it costs (blocker lifelink counted against us) is a trade,
    whatever the plan said.
    """
    defeated = False
    for sentence in re.split(r"(?<=[.!?;])\s+|\n", strategy_text or ""):
        claim = _EVASION_CLAIM_RE.search(sentence)
        if claim is None or not _names_any(sentence, [attacker, *group]):
            continue
        if re.match(r"(?i)fly|flyer|flier|in the air", claim.group(0)):
            defeated = not _has(attacker, "flying") or any(
                _has(blocker, "flying") or _has(blocker, "reach") for blocker in group
            )
        else:
            defeated = True  # unblockable / can't block / uncontested: the block itself refutes it
        if defeated:
            break
    if not defeated:
        return False
    gained = sum(_lifelink_gain(blocker) for blocker in group)
    return _material(attacker) + gained > sum(_material(card) for card in outcome.blockers_died)


def _lifelink_gain(blocker: dict) -> int:
    """Life a blocker's lifelink gains its controller when it deals combat damage."""
    return max(0, int(blocker.get("power") or 0)) if _has(blocker, "lifelink") else 0


def _answers(
    attacker: dict,
    group: list[dict],
    *,
    battlefield: list[dict] | None = None,
    strategy_text: str = "",
) -> bool:
    """The group can block the attacker, kill it, lose nothing (or foil false evasion), and let nothing through."""
    if not _group_can_block(attacker, group):
        return False
    outcome = _resolve_attacker(attacker, group)
    if not outcome.attacker_died or outcome.damage_through != 0:
        return False
    if not outcome.blockers_died:
        if len(group) == 1 and combat_damage_trigger_kill(attacker, group[0], battlefield) is not None:
            return False
        return True
    if _TRADE_INTENT_RE.search(strategy_text or ""):
        return False
    if _modified_would_change_block(attacker, group, battlefield):
        return True
    return bool(strategy_text) and _false_evasion_trade(attacker, group, outcome, strategy_text)


def _full_answer(
    attackers: list[dict],
    blockers: list[dict],
    *,
    battlefield: list[dict] | None = None,
    strategy_text: str = "",
) -> dict[int, list[dict]] | None:
    """Blocks answering EVERY planned attacker at once, or None.

    One blocker blocks one attacker. When some attacker cannot be answered
    while the rest are (too few blockers, an evasive or large attacker), the
    attack applies pressure the opponent cannot absorb for free.
    """
    options = [
        [None, *(index for index, attacker in enumerate(attackers) if _can_block(attacker, blocker))]
        for blocker in blockers
    ]
    combinations_count = 1
    for choice in options:
        combinations_count *= len(choice)
    if combinations_count > _ANSWER_SEARCH_LIMIT:
        return None
    for selection in product(*options):
        groups: dict[int, list[dict]] = {}
        for blocker, index in zip(blockers, selection, strict=True):
            if index is not None:
                groups.setdefault(index, []).append(blocker)
        if len(groups) == len(attackers) and all(
            _answers(
                attacker,
                groups.get(index, []),
                battlefield=battlefield,
                strategy_text=strategy_text,
            )
            for index, attacker in enumerate(attackers)
        ):
            return groups
    return None


def _answer_groups(
    attacker: dict,
    blockers: list[dict],
    *,
    battlefield: list[dict] | None = None,
    strategy_text: str = "",
) -> list[list[dict]]:
    """The smallest blocker groups that answer the attacker (``_answers``), up to three creatures."""
    largest = 3 if len(blockers) <= 10 else 2
    for size in range(1, min(largest, len(blockers)) + 1):
        groups = [
            list(group)
            for group in combinations(blockers, size)
            if _answers(attacker, list(group), battlefield=battlefield, strategy_text=strategy_text)
        ]
        if groups:
            return groups
    return []


def _best_through(attackers: list[dict], blockers: list[dict], opp_life: int) -> int:
    """Damage our attackers get through the opponent's best blocks (combat solver, their view)."""
    if not attackers:
        return 0
    plan = combat_solver._search_blocks(attackers, blockers, opp_life)
    if plan is None:
        return sum(_resolve_attacker(card, []).damage_through for card in attackers)
    return plan.damage_through


def _chump_kill_material(
    attackers: list[dict], blockers: list[dict], plan: combat_solver.BlockPlan | None
) -> int:
    """Material of blockers that die in ``plan`` without killing the attacker they block."""
    if plan is None or not attackers or not blockers:
        return 0
    atk_by_id = {card["instance_id"]: card for card in attackers}
    blk_by_id = {card["instance_id"]: card for card in blockers}
    grouped: dict[int, list[dict]] = {}
    for blocker_id, attacker_id in plan.assignments.items():
        if attacker_id and blocker_id in blk_by_id and attacker_id in atk_by_id:
            grouped.setdefault(attacker_id, []).append(blk_by_id[blocker_id])
    total = 0
    for attacker_id, group in grouped.items():
        outcome = _resolve_attacker(atk_by_id[attacker_id], group)
        if not outcome.attacker_died and outcome.blockers_died:
            total += sum(combat_solver._death_material(dead) for dead in outcome.blockers_died)
    return total


def _through_and_chump(attackers: list[dict], blockers: list[dict], opp_life: int) -> tuple[int, int]:
    """(damage through, free chump-killed blocker material) under their best blocks."""
    if not attackers:
        return 0, 0
    plan = combat_solver._search_blocks(attackers, blockers, opp_life)
    if plan is None:
        return sum(_resolve_attacker(card, []).damage_through for card in attackers), 0
    return plan.damage_through, _chump_kill_material(attackers, blockers, plan)


def _spared_shield(rest: list[dict], blockers: list[dict], others: list[dict], opp_life: int) -> int:
    """Extra damage ``rest`` gets through ``others`` vs ``blockers``, less any chump kill spared."""
    free_dmg, free_chump = _through_and_chump(rest, blockers, opp_life)
    busy_dmg, busy_chump = _through_and_chump(rest, others, opp_life)
    return (busy_dmg - free_dmg) - max(0, free_chump - busy_chump)


class _TheirBlocks:
    """Their best blocks (combat solver, their view) against parts of one declaration, cached (#168).

    2026-10-19 match 639c5fe1 T11: the losing-attack guard charged Lathiel's
    2 lifelink to every Rabbit, though she blocks one, and re-judged the
    shrinking attack one creature at a time: 10 attackers getting 6 through
    their best blocks became Leonardo alone, for 0. What an attacker adds is
    read from the blocks they actually make: the damage through with it minus
    without it, less the lifelink of the blockers on it in that plan, so each
    blocker's lifelink counts once.
    """

    def __init__(self, blockers: list[dict], opp_life: int):
        self.blockers = blockers
        self.opp_life = opp_life
        self._by_id = {card.get("instance_id"): card for card in blockers}
        self._plans: dict[frozenset, tuple[int, dict[int, list[dict]]]] = {}
        self._chumps: dict[frozenset, int] = {}
        self._base_chump: int | None = None

    def blocks(self, attackers: list[dict]) -> tuple[int, dict[int, list[dict]]]:
        """(damage through, their blockers on each attacker id) under their best blocks."""
        key = frozenset(card["instance_id"] for card in attackers)
        found = self._plans.get(key)
        if found is None:
            plan = (
                combat_solver._search_blocks(attackers, self.blockers, self.opp_life) if attackers else None
            )
            on: dict[int, list[dict]] = {}
            if plan is None:
                found = (sum(_resolve_attacker(card, []).damage_through for card in attackers), on)
                self._chumps[key] = 0
            else:
                for blocker_id, attacker_id in plan.assignments.items():
                    if blocker_id in self._by_id:
                        on.setdefault(attacker_id, []).append(self._by_id[blocker_id])
                found = (plan.damage_through, on)
                self._chumps[key] = _chump_kill_material(attackers, self.blockers, plan)
            self._plans[key] = found
        return found

    def net(self, attackers: list[dict]) -> int:
        """Damage through their best blocks less what their lifelink blockers gain in them."""
        through, on = self.blocks(attackers)
        return through - sum(_lifelink_gain(blocker) for group in on.values() for blocker in group)

    def marginal(self, attacker: dict, attacking: list[dict]) -> tuple[int, int, list[dict]]:
        """(damage through with it minus without it, the lifelink its own blockers gain, those blockers)."""
        through, on = self.blocks(attacking)
        without, _on = self.blocks([card for card in attacking if card is not attacker])
        mine = on.get(attacker["instance_id"], [])
        return through - without, sum(_lifelink_gain(blocker) for blocker in mine), mine

    def chump_kill(self, attackers: list[dict]) -> int:
        """Material of blockers chump-killed for free under their best blocks against ``attackers``."""
        self.blocks(attackers)
        return self._chumps.get(frozenset(card["instance_id"] for card in attackers), 0)

    def effective_net(self, attackers: list[dict]) -> int:
        """Net damage through plus any new chump-kill material forced beyond the initial declaration."""
        if self._base_chump is None:
            self._base_chump = self.chump_kill(attackers)
        return self.net(attackers) + max(0, self.chump_kill(attackers) - self._base_chump)

    def effective_marginal(self, attacker: dict, attacking: list[dict]) -> tuple[int, int, list[dict]]:
        """Damage through added by ``attacker`` less any chump kill it spares, lifelink, and blockers."""
        through, on = self.blocks(attacking)
        rest = [card for card in attacking if card is not attacker]
        without, _on = self.blocks(rest)
        mine = on.get(attacker["instance_id"], [])
        spared = max(0, self.chump_kill(rest) - self.chump_kill(attacking))
        return (through - without) - spared, sum(_lifelink_gain(blocker) for blocker in mine), mine


def _copy_key(card: dict) -> tuple:
    """Identical copies for the guard's copy cap (#168): same name and power/toughness."""
    return (str(card.get("name") or ""), card.get("power"), card.get("toughness"))


def _copies_answered(
    attacker: dict, blockers: list[dict], *, battlefield: list[dict], strategy_text: str
) -> int:
    """How many copies of ``attacker`` their blockers stop at once: disjoint answering groups (#168).

    With no group that answers it (``_answers``), the single blockers that stop
    it with nothing through (``_wasted_attack``'s free blocks and trades).
    """
    groups = _answer_groups(attacker, blockers, battlefield=battlefield, strategy_text=strategy_text)
    if not groups:
        groups = [
            [blocker]
            for blocker in blockers
            if _group_can_block(attacker, [blocker])
            and not _resolve_attacker(attacker, [blocker]).damage_through
        ]
    used: set = set()
    count = 0
    for group in groups:
        ids = {card.get("instance_id") for card in group}
        if ids & used:
            continue
        used |= ids
        count += 1
    return count


def _line_search_attackers(state: dict) -> frozenset[int] | None:
    """The attackers the line search's best line sends this turn (#168), or None.

    None when there is no usable search before our attack, when its best line
    dies, or when its attackers can't be told from its names.
    """
    try:
        from arenamcp.board_assessment import assess
        from arenamcp.line_search import DEAD, is_our_turn, is_result_usable, line_attack_ids

        result = getattr(assess(state), "line_search", None)
        if not is_result_usable(result) or not is_our_turn(state):
            return None
        if not result.model.our_turn or not result.model.our_attack_pending or result.best.cls == DEAD:
            return None
        return line_attack_ids(result.best)
    except Exception:  # the strategic layer never decides a guard on its own failure
        logger.debug("line search attackers unavailable", exc_info=True)
        return None


@dataclass
class _Doomed:
    group: list[dict]
    shield: int  # extra damage the rest of the attack gets through while ``group`` eats it
    gained: int  # the opponent's lifelink gain from the block
    deficit: int  # its own damage minus what it buys (the larger, the worse the attack)
    kind: str = "fed"  # "fed": dies for nothing; "bounce" / "engine" / "keep_engine": see _wasted_attack
    note: str = ""  # bounce: their trick exposure; engine: the burn spell that kills the blocker


# A creature our noncreature casts grow (decision_memory._CAST_PAYOFF_RE): the burn deck's engine.
_CAST_ENGINE = re.compile(
    r"\bprowess\b|\bmagecraft\b|\bwhenever you cast (?:a|an|your first|your second) "
    r"(?:noncreature|instant|sorcery|instant or sorcery)\b|\bwhenever you cast a spell\b"
)


# Badgermole Cub still grants extra mana while tapped. Keeping it untapped
# preserves the option to block on the next turn.
_TAP_ENGINE = re.compile(r"\bwhenever you tap a creature for mana,?\s*add\b")


def _lone_mana_engine(attacker: dict, rest: list[dict]) -> bool:
    """recorded game: whether a free bounce should hold a lone mana engine attacker.

    True only for a non-vigilant engine ("whenever you tap a creature for mana,
    add ...") attacking alone (``rest`` empty) that gains no life from the
    block. An empty attack would tap a potential blocker. Called only
    with known trick exposure. A live exposure whose modeled trick kills
    is already a "bounce" hold.
    """
    if rest or _has(attacker, "vigilance"):
        return False
    if not _TAP_ENGINE.search(_rules_text(attacker)):
        return False
    return not _lifelink_gain(attacker)


def _hand_burn(state: dict) -> list[tuple[str, int]]:
    """(name, damage) of the fixed-damage spells in our hand that hit a creature, unkicked."""
    from arenamcp.play_safety import damage_effect

    found = []
    for card in state.get("hand") or []:
        if not isinstance(card, dict):
            continue
        try:
            effect = damage_effect(card, kicked=False)
        except Exception:  # an unreadable card is no burn
            effect = None
        if effect is not None:
            found.append((str(card.get("name") or "a burn spell"), effect[0]))
    return found


def _wasted_attack(
    attacker: dict,
    attacking: list[dict],
    blockers: list[dict],
    *,
    opp_life: int,
    removal_tricks: list[str],
    payoff: int,
    pumps: list[tuple[int | None, int, int]],
    exposure: combat_solver.TrickExposure | None,
    burn: list[tuple[str, int]],
) -> _Doomed | None:
    """An attack one blocker answers for free although it does not kill it (``_doomed``'s other case).

    - "bounce" (ledger #120, 2026-10-19 T10, match 2c67eed8): Emberheart
      Challenger 2/2 attacked into an untapped Youthful Valkyrie 1/3 with the
      opponent holding Shock and mana open. The blocker and the attacker both
      survive and nothing gets through, so the attack buys nothing when
      blocked; with their open mana and cards in hand (``exposure``) a pump on
      the blocker (+``combat_solver.TRICK_PUMP``/+``TRICK_PUMP``) makes that
      block a kill.
    - "engine" (ledger #113, 2026-10-19 T4, match ba060a28): Emberheart traded
      with an untapped Vampire Gourmand 2/2 while two Shocks in hand killed the
      Gourmand on their own next turn. A creature our spells grow (prowess,
      magecraft, "whenever you cast...") is not traded for a blocker with no
      bigger a body (power + toughness) that burn in hand (``burn``,
      unkicked) kills.
    - "keep_engine" (recorded game, 2026-12-23 T6): a lone Badgermole Cub 2/2
      bounced for free by an untapped Strict Proctor 1/3 with the opponent
      tapped out. A non-vigilant mana engine ("whenever you tap a creature for
      mana, add ...") attacking alone gains no life from the block. Keep
      it untapped when the attack has no visible payoff.

    Only without an attack trigger (``payoff``), a pump of ours for it, or an
    affordable removal trick that changes the combat, and only when the rest of
    the attack gets nothing more through (net of lifelink) while that blocker
    is busy.
    """
    if payoff or any(source in (None, attacker.get("instance_id")) for source, _p, _t in pumps):
        return None
    if any(_trick_changes_combat(text, [attacker], blockers) for text in removal_tricks):
        return None
    keywords = " ".join(str(keyword) for keyword in attacker.get("keywords") or [])
    engine = bool(_CAST_ENGINE.search(f"{_rules_text(attacker)} {keywords.lower()}"))
    rest = [card for card in attacking if card is not attacker]
    for blocker in blockers:
        if not _group_can_block(attacker, [blocker]):
            continue
        outcome = _resolve_attacker(attacker, [blocker])
        if outcome.damage_through:
            continue
        if not outcome.attacker_died and not outcome.blockers_died:
            if exposure is None:
                continue  # unknown exposure: a trick might still turn the bounce into a kill
            tricked = _pumped(blocker, combat_solver.TRICK_PUMP, combat_solver.TRICK_PUMP)
            if exposure.live and _resolve_attacker(attacker, [tricked]).attacker_died:
                kind, note = "bounce", exposure.describe()
            elif _lone_mana_engine(attacker, rest):
                # Preserve a potential blocker when a free block absorbs the entire attack.
                kind, note = "keep_engine", ""
            else:
                continue
        elif outcome.attacker_died and len(outcome.blockers_died) == 1 and engine:
            # Bodies, not _material: that prices the Gourmand's card draw and not our prowess.
            if int(blocker["power"]) + int(blocker["toughness"]) > int(attacker["power"]) + int(
                attacker["toughness"]
            ):
                continue  # trading into a bigger body is still worth it
            from arenamcp.play_safety import damage_would_kill

            note = next((name for name, damage in burn if damage_would_kill(blocker, damage) is True), "")
            if not note:
                continue
            kind = "engine"
        else:
            continue
        others = [card for card in blockers if card is not blocker]
        shield = _spared_shield(rest, blockers, others, opp_life)
        gained = _lifelink_gain(blocker)
        if shield - gained > 0:
            continue
        return _Doomed([blocker], shield, gained, 1, kind=kind, note=note)
    return None


def _doomed(
    attacker: dict,
    attacking: list[dict],
    blockers: list[dict],
    *,
    opp_life: int,
    battlefield: list[dict],
    strategy_text: str,
    removal_tricks: list[str],
    payoff: int = 0,
    pumps: list[tuple[int | None, int, int]] = (),
    exposure: combat_solver.TrickExposure | None = None,
    burn: list[tuple[str, int]] = (),
    fed: bool = True,
) -> _Doomed | None:
    """Whether this attacker only feeds a blocker, judged on its own (``losing_attackers``).

    ``fed=False`` judges only the blocks with no answering group
    (``_wasted_attack``): an attacker some group answers is then None.

    The opponent can eat it with some group that answers it (``_answers``),
    also after any affordable pump of ours (``pumps``: (only this creature's id
    or None, power, toughness)). While that group is busy, the rest of the
    attack gets ``shield`` more damage through their best blocks than it would
    with every blocker free; the group's lifelink gain counts against that, and
    its own attack ping (``payoff``, ``_attack_payoff``) for it: the trigger
    fires on attack whether or not it is blocked. The attacker is doomed when
    what it buys is less than the creature it loses, priced at what it deals
    each attack: its damage plus that same ping, which every later attack
    fires again. (#78, 2026-10-19 T10 match abde2a07: Hired Claw 1/2 pinging
    1 into an untapped 4/4 was "1 damage for 1 damage" and attacked; it bought
    the ping once and lost the creature that pings every turn.) With no such
    group, an attack a blocker absorbs for free under their trick exposure, or
    an engine creature's even trade into a blocker our burn kills, is held too
    (``_wasted_attack``).
    """
    groups = _answer_groups(attacker, blockers, battlefield=battlefield, strategy_text=strategy_text)
    if not groups:
        return _wasted_attack(
            attacker,
            attacking,
            blockers,
            opp_life=opp_life,
            removal_tricks=removal_tricks,
            payoff=payoff,
            pumps=pumps,
            exposure=exposure,
            burn=burn,
        )
    if not fed or any(_trick_changes_combat(text, [attacker], blockers) for text in removal_tricks):
        return None
    mine = [pump for pump in pumps if pump[0] in (None, attacker.get("instance_id"))]
    variants = [(power, toughness) for _source, power, toughness in mine]
    if len(variants) > 1:
        variants.append((sum(p for p, _t in variants), sum(t for _p, t in variants)))
    for power, toughness in variants:
        bigger = _pumped(attacker, power, toughness)
        groups = [
            group
            for group in groups
            if _answers(bigger, group, battlefield=battlefield, strategy_text=strategy_text)
        ]
        if not groups:
            # The pumped attacker is answered by none of the smallest groups; a
            # larger one may still eat it, but this guard only holds clear losers.
            return None
    rest = [card for card in attacking if card is not attacker]
    best = None
    for group in groups:
        others = [card for card in blockers if all(card is not member for member in group)]
        shield = _spared_shield(rest, blockers, others, opp_life)
        gained = sum(_lifelink_gain(card) for card in group)
        verdict = _Doomed(group, shield, gained, 0)
        if best is None or verdict.shield - verdict.gained < best.shield - best.gained:
            best = verdict
    own = max(1, _resolve_attacker(attacker, []).damage_through)
    bought = best.shield + payoff - best.gained
    body = own + payoff
    best.deficit = body - bought
    return best if best.deficit > 0 else None


def _all_in(state: dict) -> bool:
    """The board assessment's all-in verdict; False when it cannot be computed."""
    try:
        from arenamcp.board_assessment import assess

        assessment = assess(state)
    except Exception:
        return False
    return bool(assessment is not None and getattr(assessment, "all_in", False))


def _sneak_lethal(state: dict) -> bool:
    """The Sneak line (attack with everything, Sneak after blocks) is lethal; False when unknown.

    #189 (2026-10-19 16:20-16:26, match 2149ea96): the model planned that swing ("attackers
    20 + Sneak Leonardo, Big Brother 14 against their 21 life") and this guard held every
    attacker back one by one, as each alone fed Thalia, the Survivor.
    """
    try:
        from arenamcp.sneak import sneak_main_hold

        return sneak_main_hold(state, declare_step=True, force_declaration=True) is not None
    except Exception:
        return False


def _walker_target_id(target, cards: dict, opponent_seat) -> int | None:
    """The opponent's planeswalker an attack recipient names, or None (the player, unknown, ambiguous).

    ``target`` is what the caller has: a GRE ``damageRecipient`` dict (the
    bridge), a planner label ("Ajani Resolute [341]", "Ajani Resolute",
    "Opponent") or an instance id.
    """
    identity = None
    if isinstance(target, dict):
        try:
            kind, identity = recipient_key(target)
        except (TypeError, ValueError):
            return None
        if kind != "planeswalker":
            return None
    elif _is_int(target):
        identity = target
    elif isinstance(target, str) and target.strip():
        tagged = re.search(r"\[(?:id:)?(\d+)\]\s*$", target.strip())
        if tagged:
            identity = int(tagged.group(1))
        else:
            wanted = target.strip().casefold()
            named = [
                iid
                for iid, card in cards.items()
                if str(card.get("name") or "").casefold() == wanted
                and _controller(card) == opponent_seat
                and "planeswalker" in _types(card)
            ]
            identity = named[0] if len(named) == 1 else None
    walker = cards.get(identity) if identity is not None else None
    if walker is None or _controller(walker) != opponent_seat or "planeswalker" not in _types(walker):
        return None
    return identity


def _walker_kills(
    attackers: list[dict], blockers: list[dict], cards: dict, attacker_targets: dict, opponent_seat
) -> dict[int, str]:
    """Attackers aimed at a planeswalker of theirs that dies whatever they block, with the reason.

    #127 (2026-10-19 T15, match 3e545401): Slickshot Show-Off 3/2 flier and
    Giant Cindermaw 4/3 trampler were both sent at Ajani Resolute (loyalty 1)
    past one untapped blocker, Unflinching Hortimancer 7/6 flying first
    strike. Whichever it blocked, the other killed Ajani; the guard priced
    face damage only ("only 3 more damage through") and held both. Their best
    blocks against the attackers aimed at the walker, every blocker on it, are
    judged with its loyalty as the life they protect: when that still leaves
    damage >= loyalty, the walker dies whatever they do, and killing a
    planeswalker is worth the creature they eat. Unknown loyalty keeps nothing.
    """
    aimed: dict[int, list[dict]] = {}
    for card in attackers:
        walker = _walker_target_id(attacker_targets.get(card["instance_id"]), cards, opponent_seat)
        if walker is not None:
            aimed.setdefault(walker, []).append(card)
    kept: dict[int, str] = {}
    for walker, group in aimed.items():
        remaining = loyalty(cards[walker])
        if remaining is None or remaining <= 0:
            continue
        if _best_through(group, blockers, remaining) < remaining:
            continue
        names = " and ".join(str(card.get("name") or card["instance_id"]) for card in group)
        verb = "attack" if len(group) > 1 else "attacks"
        walker_name = cards[walker].get("name") or "their planeswalker"
        reason = (
            f"{names} {verb} {walker_name} (loyalty {remaining}), "
            f"and their best blocks still leave at least {remaining} damage on it: "
            "it dies whatever they block, worth the creature they eat"
        )
        for card in group:
            kept[card["instance_id"]] = reason
    return kept


_SURVIVAL_RE = re.compile(
    r"(?:^|\n)\s*survival\b|\bsurvival\b\s*[—–\-:]"
    r"|at the beginning of your second main phase,\s*if\s+(?:this creature|it|~|cardname)\s+is\s+tapped\b",
    re.IGNORECASE,
)


def _has_survival(card: dict) -> bool:
    """Whether ``card`` has a Survival trigger requiring it to be tapped in Main 2."""
    raw = re.sub(r"<[^>]*>", "", str(card.get("oracle_text") or ""))
    return bool(_SURVIVAL_RE.search(raw))


def _attacker_rules_notes(state: dict, identities: list[int]) -> str:
    """Explicit Vigilance and Survival rules grounding for legal attackers."""
    battlefield = [c for c in (state.get("battlefield") or []) if isinstance(c, dict)]
    if not battlefield or not identities:
        return ""
    enriched = with_attached_keywords(battlefield, battlefield)
    by_id = {c.get("instance_id"): c for c in enriched if c.get("instance_id") is not None}
    vigilant_names: list[str] = []
    survival_names: list[str] = []
    for iid in identities:
        card = by_id.get(iid)
        if not card:
            continue
        name = str(card.get("name") or f"[{iid}]")
        has_vig = _has(card, "vigilance") or has_combat_keyword(card, "vigilance")
        if has_vig:
            vigilant_names.append(name)
        if not card.get("is_tapped") and _has_survival(card):
            if has_vig:
                continue  # Vigilance prevents tapping via attack
            survival_names.append(name)
    notes: list[str] = []
    if vigilant_names:
        names = ", ".join(dict.fromkeys(vigilant_names))
        notes.append(
            f"- VIGILANCE ({names}): Vigilance creatures do NOT tap when attacking and remain untapped to block "
            'on the opponent\'s turn. Never hold back a Vigilance attacker merely to "stay untapped to block" '
            "(only hold back if opposing blockers kill it unfavorably)."
        )
    if survival_names:
        names = ", ".join(dict.fromkeys(survival_names))
        notes.append(
            f"- SURVIVAL ({names}): Survival ONLY triggers in Main 2 if this creature is TAPPED. "
            "Passing without attacking will NOT trigger Survival; attacking (when it survives) is how you "
            "tap it to trigger Survival (do not force suicide into lethal blockers)."
        )
    for advisory in combat_damage_trigger_advisories(state, identities):
        notes.append(f"- COMBAT-DAMAGE TRIGGER FINISHER: {advisory}")
    for kill in evasive_planeswalker_kills(state):
        if kill.attacker_id in identities:
            notes.append(f"- ON-BOARD EVASIVE WALKER KILL: {kill.advisory}")
    if not notes:
        return ""
    return "\nATTACKER KEYWORD / TRIGGER RULES:\n" + "\n".join(notes)


def losing_attack_prompt(state: dict, context: dict) -> str:
    """Surface conservative counter-blocks before the model chooses attackers.

    Judge the offered group, not isolated attackers: a sacrifice can buy
    damage for teammates. These are advice, never a change to the legal menu;
    the final recipient-aware guard still evaluates the actual declaration.
    """
    if str(context.get("type") or "").lower() != "declare_attackers":
        return ""
    identities = [int(i) for i in context.get("legal_attacker_ids") or [] if str(i).isdigit()]
    if not identities:
        identities = [
            int(entry["attackerInstanceId"])
            for entry in context.get("raw_attackers") or []
            if str(entry.get("attackerInstanceId", "")).isdigit()
        ]
    if not identities:
        return ""
    losing = losing_attackers(state, identities)
    blocks: list[str] = []
    if losing:
        # Token swarms often have identical counter-blocks. Keep every ID and
        # group only exact explanations, including the effect on other attackers.
        by_reason: dict[str, list[str]] = {}
        for iid, reason in losing.items():
            by_reason.setdefault(reason, []).append(f"Attacker [{iid}]")
        blocks.append(
            "\nCOMPUTED COUNTER-BLOCKS (attacks at the opponent):\n"
            + "\n".join(
                [
                    "The defending player chooses blockers. Do not assume they accept your preferred trade.",
                    *(f"- {', '.join(labels)}: {reason}" for reason, labels in by_reason.items()),
                    "Reassess for a different attacker group or planeswalker recipient; these are not legality restrictions. "
                    "Verified strictly dominated attacks (0 damage through, attacker dies, blocker survives, no trigger/trick/lethal) "
                    "are enforced by the combat verifier.",
                ]
            )
        )
        consequences = evaluate_attack_candidates(state, identities)
        contract_text = format_combat_consequence_contract(consequences)
        if contract_text:
            blocks.append(contract_text)
    rules = _attacker_rules_notes(state, identities)
    if rules:
        blocks.append(rules)
    from arenamcp.combat_protection import protected_player_combat_warning

    ring_warning = protected_player_combat_warning(state)
    if ring_warning:
        blocks.append("\nPLAYER PROTECTION:\n" + ring_warning)
    return "\n".join(blocks)


def _last_blocker_at_risk(state, attackers, local, opponent, targets) -> bool:
    """Allow an all-in attack to be reviewed when our only blocker is attacking the player."""
    if len(attackers) != 1 or state.get("hand_complete") is not True:
        return False
    if type(state.get("hand_count")) is not int or state["hand_count"] != 0 or state.get("hand") != []:
        return False
    seat = local.get("seat_id")
    if state.get("stack") or any(
        _controller(card) == seat for zone in ("exile", "command") for card in state.get(zone) or []
    ):
        return False
    for target in (targets or {}).values():
        if isinstance(target, dict):
            if target.get("playerSystemSeatId") != opponent.get("seat_id"):
                return False
        elif target and str(target).strip().casefold() != "opponent":
            return False
    battlefield = state.get("battlefield") or []
    body = attackers[0]
    if [card for card in battlefield if _controller(card) == seat and is_creature_now(card)] != [body]:
        return False
    if (
        body.get("is_tapped")
        or body.get("is_phased_out")
        or not _has(body, "vigilance")
        or _has(body, "lifelink")
        or _attack_payoff(body) != 0
        or _TOP_CARD_USE.search(_rules_text(body))
        or _CANT_BLOCK.search(_rules_text(body))
        or attached_combat_limits(battlefield).get(body["instance_id"], (False, False))[1]
    ):
        return False
    return any(
        _controller(enemy) == opponent.get("seat_id")
        and is_creature_now(enemy)
        and _is_int(enemy.get("power"))
        and enemy["power"] > 0
        and can_attack_next_turn(enemy)
        and _group_can_block(enemy, [body])
        for enemy in battlefield
    )


_TOP_CARD_USE = re.compile(r"\bscry\b|\bdraw\b|\btop (?:card|of)\b")


def losing_attackers(
    state: dict,
    attacker_ids: list[int],
    pending: dict | None = None,
    *,
    strategy_text: str = "",
    attacker_targets: dict | None = None,
) -> dict[int, str]:
    """Planned attackers that only feed an untapped blocker, with the reason.

    ``attacker_targets`` maps an attacker's instance id to its recipient (a
    GRE ``damageRecipient``, a planner label such as "Ajani Resolute [341]",
    or a planeswalker instance id); attackers without one attack the player.

    Each attacker is judged on its own (2026-10-19 T10, match f9e0ec3b: a 1/2
    Hired Claw added to the attack kept Emberheart Challenger 3/3 in against
    an untapped Lyra Dawnbringer 5/5 first strike lifelink, because Lyra could
    not block both; she ate the Challenger and gained 5). An attacker is
    dropped only when ALL of these hold:
      - some group of the opponent's untapped creatures can block it so that
        it dies, no blocker dies (or the attack relies on unmet 'modified'
        evasion, or trades at a loss on a false evasion claim) and nothing
        gets through, with flying/reach, menace, first strike, deathtouch,
        trample and indestructible modelled by the combat solver; or one
        blocker absorbs it with nothing dying while their open mana and hand
        make a trick the kill, a lone non-vigilant mana engine bounces for
        free without a visible payoff, or it is a creature our spells
        grow trading evenly with a blocker our burn in hand kills
        (``_wasted_attack``);
      - what it buys is less than its own damage: the rest of the attack
        gets fewer extra points through their best blocks while that group
        is busy, minus the group's lifelink gain (``_doomed``);
      - (#168, match 639c5fe1 T11) their best blocks against the attack
        block it, and it adds nothing through them: the damage through
        with it minus without it, less the lifelink of its own blockers in
        those blocks (each blocker's lifelink counted once), is 0 or less;
        or it adds less than its own damage and the line search's best line
        keeps it, and every attacker the guard leaves in, at home. The
        attack is re-judged after each hold, and the holds stand only if
        the thinned attack gets at least as much through their best blocks
        (net of lifelink) as the declaration, or matches that best line;
        never more identical copies than their blockers answer at once,
        unless every copy is held (``_thinned_declaration``);
      - the whole attack is not lethal through their best blocks, nor with a Sneak after them
        (#189, ``_sneak_lethal``);
      - it is not required to attack (GRE ``mustAttack`` in the state or the
        live ``pending`` bridge request);
      - it is not aimed at a planeswalker of theirs that the attackers aimed
        at it kill whatever they block (``_walker_kills``, #127);
      - its rules text names no attack/block/death payoff, evasion, or
        damage-to-creature value, except an attack trigger that only deals
        damage or changes life (Hired Claw's ping), which counts toward what
        it buys;
      - none of our other permanents rewards attacking with it (a payoff
        limited to a creature type covers only that type), restricts
        blocking or pays off creatures dying, and no raid/morbid card waits
        in hand;
      - no spell we resolved this turn mentions blocking;
      - no instant, flash card, instant flashback, prepared spell or
        activated ability we control is affordable with our untapped mana
        and could save it (free ones always count; ordinary hand tricks
        with a provably unavailable required color do not count).
    Unknown power/toughness or anything ambiguous keeps the attack.
    """
    players = state.get("players") or []
    local = next((player for player in players if player.get("is_local")), None)
    opponent = next((player for player in players if not player.get("is_local")), None)
    if local is None or opponent is None or not attacker_ids:
        return {}
    if _sneak_lethal(state):
        return {}  # #189: every attacker counts toward the lethal Sneak after blocks
    battlefield = state.get("battlefield") or []
    # recorded game: "Cadet 2/2 can block Yuriko" held back a creature
    # that Tetsuko Umezawa made unblockable. Mark board grants for _can_block.
    annotate_cant_be_blocked(battlefield)
    cards = {card.get("instance_id"): card for card in battlefield}
    attackers = [cards.get(identity) for identity in attacker_ids]
    if any(
        card is None
        or _controller(card) != local.get("seat_id")
        or not _is_int(card.get("power"))
        or not _is_int(card.get("toughness"))
        for card in attackers
    ):
        return {}
    blockers = _eligible_blockers(state, opponent.get("seat_id"))
    opp_life = opponent.get("life_total")
    opp_life = opp_life if _is_int(opp_life) else 20
    pings = sum(_attack_ping_damage(card) for card in attackers)
    if _best_through(attackers, blockers, opp_life) + pings >= opp_life:
        return {}  # lethal through their best blocks (attack pings included): every attacker counts
    forced = {
        int(entry.get("attackerInstanceId") or 0)
        for entry in [
            *(attack_candidates(state) or []),
            *(attack_candidates(state, pending) or [] if pending else []),
        ]
        if entry.get("mustAttack")
    }
    from arenamcp.caldera_breaker_strategy import crucias_combo_hold_attackers

    crucias_holds = crucias_combo_hold_attackers(state, attackers, blockers, opp_life=opp_life, forced=forced)
    all_in = _all_in(state)
    if all_in and not _last_blocker_at_risk(state, attackers, local, opponent, attacker_targets):
        return crucias_holds
    scry_only = False
    rewarded: set[str] = set()  # creature types a typed attack payoff rewards
    for card in battlefield:
        if _controller(card) != local.get("seat_id") or card.get("instance_id") in attacker_ids:
            continue
        rules = _rules_text(card).replace("“", '"').replace("”", '"')
        if (
            all_in
            and card.get("attached_to_id") == attacker_ids[0]
            and rules
            == (
                'enchant creature\nenchanted creature gets +1/+1 and has "whenever this creature attacks, scry 1."'
            )
        ):
            # Looking one card deeper is real value. Only discount it when
            # nothing else visible can use the top card or reward that scry.
            scry_only = True
            continue
        if all_in and _TOP_CARD_USE.search(rules):
            return crucias_holds
        payoff = _typed_attack_payoff(rules)
        if payoff is None:
            return crucias_holds
        rewarded |= payoff
    if any(_HAND_PAYOFF.search(_rules_text(card)) for card in state.get("hand") or []):
        return crucias_holds
    if any("block" in _rules_text(card) for card in _resolved_this_turn(state)):
        return crucias_holds
    mana = _untapped_mana(state, local)
    crewed_variants = _crewed_blocker_variants(state, opponent.get("seat_id"), blockers)
    if not blockers and not crewed_variants:
        return crucias_holds
    affordable = [
        (text, cost, identity)
        for _source, cost, text, identity in _possible_tricks(state, local, set(attacker_ids))
        if cost <= mana
    ]
    # A plain pump is judged per attacker (_doomed): it saves one only if the
    # bigger creature (every affordable activation of it) is no longer
    # answered. Anything else that could save it keeps the whole attack.
    pumps: list[tuple[int | None, int, int]] = []
    for text, cost, identity in affordable:
        pump = _pump_only(text)
        times = _pump_activations(text, cost, mana, ability=identity is not None) if pump else None
        if pump is not None and times is not None:
            power, toughness, self_only = pump
            pumps.append((identity if self_only else None, power * times, toughness * times))
        elif text is None or _SAVES_ATTACKER.search(text):
            return crucias_holds
    removal_tricks = [text for text, _cost, _identity in affordable if text and _REMOVES_BLOCKER.search(text)]
    if all_in and any(text is None or _TOP_CARD_USE.search(text) for text, _, _ in affordable):
        return crucias_holds
    walker_kills = _walker_kills(attackers, blockers, cards, attacker_targets or {}, opponent.get("seat_id"))
    for identity, reason in walker_kills.items():
        logger.info("Losing-attack guard: keeping %s: %s", cards[identity].get("name") or identity, reason)
    payoffs = {card["instance_id"]: _attack_payoff(card) for card in attackers}
    # What a blocker that survives can do with their tricks (#120), and what our burn kills (#113).
    exposure = combat_solver.attacking_trick_exposure(state, opponent.get("seat_id"))
    burn = _hand_burn(state)
    judged = [
        card
        for card in attackers
        if card["instance_id"] not in forced
        and card["instance_id"] not in walker_kills
        and card["instance_id"] not in crucias_holds
        and payoffs[card["instance_id"]] is not None
        and not any(_has_type(card, kind) for kind in rewarded)
    ]
    common = {
        "opp_life": opp_life,
        "battlefield": battlefield,
        "strategy_text": strategy_text,
        "removal_tricks": removal_tricks,
        "pumps": pumps,
        "exposure": exposure,
        "burn": burn,
    }
    # Blocks that cost us nothing to refuse (#120's free bounce under their tricks, #113's
    # engine trade into a blocker our burn kills) are judged as before: what they risk if
    # they block, whatever their best blocks are.
    remaining = [card for card in attackers if card["instance_id"] not in crucias_holds]
    losing: dict[int, str] = dict(crucias_holds)
    while not all_in:
        worst = None
        for attacker in judged:
            if attacker not in remaining:
                continue
            verdict = _doomed(
                attacker,
                remaining,
                blockers,
                payoff=payoffs[attacker["instance_id"]] or 0,
                fed=False,
                **common,
            )
            if verdict is not None and (worst is None or verdict.deficit > worst[1].deficit):
                worst = (attacker, verdict)
        if worst is None:
            break
        attacker, verdict = worst
        losing[attacker["instance_id"]] = _losing_reason(
            attacker,
            verdict,
            battlefield,
            several=len(remaining) > 1,
            payoff=payoffs[attacker["instance_id"]] or 0,
        )
        remaining = [card for card in remaining if card is not attacker]
    # #168 (match 639c5fe1 T11): an attacker their blockers eat is held only for what it adds
    # through the blocks they actually make, net of the lifelink of its own blockers there
    # (each blocker counted once): nothing at all ("useless"), or less than its own damage
    # when the line search's best line keeps it home ("costly"). The shrinking attack is
    # re-judged after each hold, then the holds must beat the declaration (_thinned_declaration).
    theirs = _TheirBlocks(blockers, opp_life)
    line_attack = _line_search_attackers(state)
    if line_attack is not None and any(
        card not in judged
        or not _answer_groups(card, blockers, battlefield=battlefield, strategy_text=strategy_text)
        for card in remaining
        if card["instance_id"] not in line_attack
    ):
        line_attack = None  # it keeps home a creature this guard never holds: no costly hold can match it
    removed: list[tuple[dict, str, bool]] = []  # (attacker, reason, costly)
    can_unmask = any(
        _resolve_attacker(attacker, [blocker]).blockers_died
        for attacker in remaining
        for blocker in blockers
        if _group_can_block(attacker, [blocker])
    )
    nets = [theirs.net(remaining)]
    effective_nets = [theirs.effective_net(remaining)]
    thinning = list(remaining)
    while True:
        _through, on = theirs.blocks(thinning)
        worst = None
        for attacker in judged:
            identity = attacker["instance_id"]
            if attacker not in thinning or identity not in on:
                continue  # unblocked in their best blocks: it deals its damage
            marginal, taken, mine = theirs.effective_marginal(attacker, thinning)
            added = marginal - taken
            costly = added > 0
            if costly and not can_unmask and (line_attack is None or identity in line_attack):
                continue  # it adds damage, and no line search says to keep it home
            verdict = _doomed(attacker, thinning, blockers, payoff=payoffs[identity] or 0, **common)
            if verdict is None or verdict.kind != "fed":
                continue
            if all_in:
                outcome = _resolve_attacker(attacker, mine)
                if not outcome.attacker_died or outcome.blockers_died or outcome.damage_through or added > 0:
                    continue
            if {card.get("instance_id") for card in mine} == {
                card.get("instance_id") for card in verdict.group
            }:
                verdict.shield, verdict.gained = marginal, taken  # the blocks they make
            rank = (added, -verdict.deficit)
            if worst is None or rank < worst[0]:
                worst = (rank, attacker, verdict, costly)
        if worst is None:
            break
        _rank, attacker, verdict, costly = worst
        reason = _losing_reason(
            attacker,
            verdict,
            battlefield,
            several=len(thinning) > 1,
            payoff=payoffs[attacker["instance_id"]] or 0,
            scry_only=scry_only,
        )
        removed.append((attacker, reason, costly))
        thinning = [card for card in thinning if card is not attacker]
        nets.append(theirs.net(thinning))
        effective_nets.append(theirs.effective_net(thinning))
    keep = _thinned_declaration(
        remaining,
        removed,
        nets,
        blockers,
        line_attack=line_attack,
        battlefield=battlefield,
        strategy_text=strategy_text,
        effective_nets=effective_nets,
        theirs=theirs,
    )
    for attacker, reason, _costly in removed[:keep]:
        losing[attacker["instance_id"]] = reason
    remaining = [card for card in remaining if card["instance_id"] not in losing]
    if not all_in and crewed_variants and remaining:
        surviving = list(remaining)
        for vehicle, variant in crewed_variants:
            if _best_through(surviving, variant, opp_life) > _best_through(surviving, blockers, opp_life):
                continue
            v_id = vehicle.get("instance_id")
            v_name = str(vehicle.get("name") or "Vehicle")
            v_blocks = _TheirBlocks(variant, opp_life)
            _v_through, v_on = v_blocks.blocks(surviving)
            for attacker in list(surviving):
                if attacker not in judged:
                    continue
                identity = attacker["instance_id"]
                assigned = v_on.get(identity, [])
                if not any(b.get("instance_id") == v_id for b in assigned):
                    continue
                verdict = _doomed(
                    attacker,
                    surviving,
                    variant,
                    payoff=payoffs[identity] or 0,
                    **common,
                )
                if verdict is None or not any(b.get("instance_id") == v_id for b in verdict.group):
                    continue
                outcome = _resolve_attacker(attacker, verdict.group)
                if not outcome.attacker_died or outcome.blockers_died:
                    continue
                reason = _losing_reason(
                    attacker,
                    verdict,
                    battlefield,
                    several=len(surviving) > 1,
                    payoff=payoffs[identity] or 0,
                    scry_only=scry_only,
                )
                losing[identity] = f"{reason} (opponent can crew {v_name} at instant speed)"
                surviving = [card for card in surviving if card is not attacker]
        remaining = surviving
    if strategy_text and _EVASION_CLAIM_RE.search(strategy_text):
        for attacker in remaining:
            trade = _trade_note(attacker, blockers)
            if trade:
                logger.info("Losing-attack guard: keeping %s: %s", attacker.get("name") or "attacker", trade)
    if not all_in and blockers and remaining:
        evasive_present = any(
            _is_int(card.get("power"))
            and int(card["power"]) > 0
            and not any(_can_block(card, blk) for blk in blockers)
            for card in remaining
        )
        if evasive_present:
            for attacker in list(remaining):
                identity = attacker["instance_id"]
                if identity in forced or identity in walker_kills or identity in losing:
                    continue
                roles = set(live_engine_roles(attacker, battlefield))
                if not (roles & {"hatebear", "target_engine"}):
                    continue
                if not any(_can_block(attacker, blk) for blk in blockers):
                    continue
                reason = _hatebear_unfavorable_trade_reason(attacker, blockers, battlefield)
                if reason:
                    losing[identity] = reason
    return losing


def _thinned_declaration(
    attackers: list[dict],
    removed: list[tuple[dict, str, bool]],
    nets: list[int],
    blockers: list[dict],
    *,
    line_attack: frozenset[int] | None,
    battlefield: list[dict],
    strategy_text: str,
    effective_nets: list[int] | None = None,
    theirs: _TheirBlocks | None = None,
) -> int:
    """How many of the guard's removals (in order) to apply: the thinned attack must beat the declaration (#168).

    ``removed`` holds (attacker, reason, costly) in removal order and
    ``nets[i]`` the damage the attack less its first ``i`` removals gets
    through their best blocks, net of their lifelink. Never chosen:
      - a count that holds more identical copies (same name and
        power/toughness) than their blockers can answer at once, unless every
        copy in the declaration is held: the copies past that number get
        through whatever they block (match 639c5fe1 T11: 7 Rabbits held
        against 4 blockers);
      - a count with a "costly" hold (one that adds damage, less than its
        own) unless what still attacks is no more than the line search's
        best line sends: that line is what says the damage is not worth the
        creature (#127's face attack into Hortimancer: hold both, as the
        search does), never a half-thinned attack (T13: Leonardo alone), or
        each earlier costly hold is itself non-positive against the thinned
        survivors (a multi-fodder mask hiding a free blocker kill).
    The count with the most net damage wins; on a tie, the one that holds
    more (holding loses no creature). A count whose costly holds the line
    search backs wins outright: the damage it gives up is the line's choice.
    """
    scores = effective_nets if effective_nets is not None else nets
    declared = Counter(_copy_key(card) for card in attackers)
    caps: dict[tuple, int] = {}
    held: Counter = Counter()
    left = {card["instance_id"] for card in attackers}
    admissible, backed = [0], []
    any_costly = False
    for count, (attacker, _reason, costly) in enumerate(removed, start=1):
        key = _copy_key(attacker)
        held[key] += 1
        left.discard(attacker["instance_id"])
        any_costly = any_costly or costly
        if key not in caps:
            caps[key] = _copies_answered(
                attacker, blockers, battlefield=battlefield, strategy_text=strategy_text
            )
        if not all(held[k] <= caps[k] or held[k] == declared[k] for k in held):
            continue
        if not any_costly:
            admissible.append(count)
        elif (
            line_attack is not None
            and left <= line_attack
            and all(
                rem["instance_id"] not in line_attack for rem, _r, rem_costly in removed[:count] if rem_costly
            )
        ):
            backed.append(count)
        elif theirs is not None and scores[count] >= scores[0]:
            survivors = [card for card in attackers if card["instance_id"] in left]
            unmasked = True
            for rem, _r, rem_costly in removed[:count]:
                if rem_costly:
                    eff_m, eff_t, _ = theirs.effective_marginal(rem, [*survivors, rem])
                    if eff_m - eff_t > 0:
                        unmasked = False
                        break
            if unmasked:
                admissible.append(count)
    if backed:
        best = max(backed)
        logger.info(
            "Losing-attack guard: holding %s as the line search's best line does: %d through their best "
            "blocks net of lifelink with them, %d without",
            ", ".join(
                str(attacker.get("name") or attacker["instance_id"]) for attacker, *_ in removed[:best]
            ),
            nets[0],
            nets[best],
        )
        return best
    best = max(admissible, key=lambda count: (scores[count], count))
    if best < len(removed):
        logger.info(
            "Losing-attack guard: keeping %s: with them the attack gets %d through their best blocks net of "
            "lifelink, holding them %d",
            ", ".join(
                str(attacker.get("name") or attacker["instance_id"]) for attacker, *_ in removed[best:]
            ),
            nets[best],
            nets[len(removed)],
        )
    return best


def _losing_reason(
    attacker: dict,
    verdict: _Doomed,
    battlefield: list[dict],
    *,
    several: bool,
    payoff: int = 0,
    scry_only: bool = False,
) -> str:
    group = verdict.group
    name = attacker.get("name") or attacker.get("instance_id")
    body = f"{attacker['power']}/{attacker['toughness']}"
    blocked_by = " and ".join(
        f"{card.get('name') or 'a creature'} {card['power']}/{card['toughness']}" for card in group
    )
    outcome = _resolve_attacker(attacker, group)
    unmet_mod = unmet_modified_flag(attacker, battlefield=battlefield)
    if verdict.kind == "bounce":
        reason = (
            f"{blocked_by} can block {name} {body} for free: neither dies and nothing gets through, "
            f"while their {verdict.note} make a trick on that block a kill"
        )
    elif verdict.kind == "keep_engine":
        reason = (
            f"{blocked_by} can block {name} {body} for free: neither dies and nothing gets through, "
            "so keep the mana engine untapped"
        )
    elif verdict.kind == "engine":
        reason = (
            f"{blocked_by} would trade with {name} {body}, which our spells grow, while {verdict.note} "
            f"in hand kills {group[0].get('name') or 'that blocker'} on its own: keep the engine"
        )
    elif outcome.blockers_died and unmet_mod:
        reason = (
            f"{name} {body} is {unmet_mod}, so {blocked_by} can legally block and kill it "
            "with 0 damage through"
        )
    elif outcome.blockers_died:
        lost = sum(_material(card) for card in outcome.blockers_died)
        reason = (
            f"{blocked_by} can legally block {name} {body} and trade with it at a loss "
            f"({_material(attacker)} for {lost} in material, 0 damage through): the plan counts on "
            "evasion it does not have against that blocker"
        )
    else:
        payoff_note = (
            f"its attack trigger is worth only {payoff}" if payoff else "it has no attack or death payoff"
        )
        if scry_only:
            payoff_note = "the attack would scry 1 but cost our last blocker"
        reason = (
            f"{blocked_by} can block {name} {body}, kill it and survive; nothing gets through, "
            f"{payoff_note}, and no affordable trick could change that combat"
        )
    if verdict.gained:
        reason += f"; lifelink gains them {verdict.gained} life"
    if several:
        reason += (
            f"; while it is blocked the rest of the attack gets only {verdict.shield} more damage through"
            if verdict.shield > 0
            else "; the rest of the attack gets nothing more through for it"
        )
    return reason


def _trade_note(attacker: dict, blockers: list[dict]) -> str:
    """'trades with X' when a single blocker trades with the attacker (kept: a trade is not a loss)."""
    for blocker in blockers:
        if not _group_can_block(attacker, [blocker]):
            continue
        outcome = _resolve_attacker(attacker, [blocker])
        if outcome.attacker_died and outcome.blockers_died and outcome.damage_through == 0:
            return (
                f"{blocker.get('name') or 'a blocker'} {blocker['power']}/{blocker['toughness']} can block "
                f"and trade with it ({_material(attacker)} for {_material(blocker)} in material): "
                "a trade, not a loss"
            )
    return ""


def pump_before_blocks_wasted(state: dict, source: dict, effect: str, cost: str = "") -> str:
    """Why pumping our attacking ``source`` now, before blockers, buys nothing; '' otherwise (#78).

    2026-10-19 T10 (match abde2a07, 11:31:39): Hired Claw 1/2 attacked alone
    past an untapped Creakwood Safewright 4/4; after its ping the planner spent
    {1}{R} on its +1/+1 counter "to improve its odds against non-deathtouch
    blockers", and the 4/4 blocked the 2/3 and killed it. Before blocks, a
    self-pump the opponent can still answer (some untapped group of theirs
    blocks the bigger creature, kills it and loses nothing) changes nothing;
    the same mana still pumps it after blocks, when it is unblocked or the
    pump wins the fight it got. Only a pump of the source itself is judged,
    with every activation our open mana (``cost`` each) pays for.
    """
    effect = str(effect or "").lower()
    pump = _pump_only(effect)
    local = _local_player(state)
    if pump is None or not pump[2] or local is None or not source:
        return ""
    times = _pump_activations(effect, _mana_value(cost), _untapped_mana(state, local), ability=True)
    if times is None:
        return ""  # repeatable at no known cost: no clear verdict
    if _controller(source) != local.get("seat_id") or not source.get("is_attacking"):
        return ""
    if not _is_int(source.get("power")) or not _is_int(source.get("toughness")):
        return ""
    from arenamcp.board_model import canonical_phase_step

    turn = state.get("turn") or {}
    if turn.get("active_player") != local.get("seat_id"):
        return ""
    if canonical_phase_step(turn)[1] != "Step_DeclareAttack":
        return ""
    battlefield = state.get("battlefield") or []
    if any(card.get("is_blocking") for card in battlefield):
        return ""  # blocks are in: the pump decides a known fight
    opponent = next((player for player in state.get("players") or [] if not player.get("is_local")), None)
    if opponent is None:
        return ""
    annotate_cant_be_blocked(battlefield)
    blockers = _eligible_blockers(state, opponent.get("seat_id"))
    bigger = _pumped(source, pump[0] * times, pump[1] * times)
    groups = _answer_groups(bigger, blockers, battlefield=battlefield)
    if not groups:
        return ""
    group = groups[0]
    blocked_by = " and ".join(
        f"{card.get('name') or 'a creature'} {card['power']}/{card['toughness']}" for card in group
    )
    name = source.get("name") or "the attacker"
    return (
        f"pumping the attacking {name} to {bigger['power']}/{bigger['toughness']} before blocks saves "
        f"nothing: {blocked_by} can still block it, kill it and survive; after blocks the same mana "
        "pumps it if it is unblocked or the pump wins its fight"
    )


# --- Free-attack rule ----------------------------------------------------------
#
# 2026-10-08 FRA QuickDraft review (WP13): the legacy planner answered three
# declare-attackers windows with "develop / hold blockers" while the board
# facts said the attack was free, and in game 2 Arni looted before combat every
# turn instead of attacking into an empty board. An attack is FREE when the
# opponent's best blocks (worst case for us, tricks excluded) kill none of the
# attackers, at least one point reaches a recipient, and the creatures left
# home still stop every point of crackback that holding everything would stop.
# Crackback is ``combat_solver.evaluate_attack``'s: a creature that leaves at our
# end step (Fleeting Effigy) stops nothing at home, and a chump the chump guard
# would refuse stops nothing either (2026-10-19 T10, match c36db3a3: Slickshot
# Show-Off "held back to chump" Elenda at 18 life).
# the tactical coach attacks with that set whatever the model's plan says; the model
# may add attackers but never drop free ones (``ActionPlanner._ensure_free_attacks``),
# and a tap ability that would forfeit a free attack is withheld before combat
# (``play_safety.tap_forfeits_free_attack``).

_DEFENDER = re.compile(r"(?:^|\n)\s*defender\b", re.IGNORECASE)
_CANT_ATTACK_TEXT = re.compile(r"(?:^|\n)\s*(?:~|this creature)? ?can't attack\b", re.IGNORECASE)


@dataclass
class FreeAttack:
    attacker_ids: list[int]
    attacker_names: list[str]
    damage: int  # through their best blocks
    crackback: int  # worst case next turn with the rest home
    hold_crackback: int  # worst case next turn holding everything
    explanation: str = ""


def able_attackers(state: dict) -> list[dict]:
    """Our creatures that could be declared as attackers now (no live request needed).

    Untapped, not summoning sick (or haste), no defender/can't-attack text,
    with known power and toughness. Used before combat, where the GRE has not
    yet listed the legal attackers.
    """
    local = _local_player(state)
    if local is None:
        return []
    turn = int((state.get("turn") or {}).get("turn_number") or 0)
    from arenamcp.combat_keywords import attached_combat_limits

    limits = attached_combat_limits(state.get("battlefield") or [])
    result = []
    for card in state.get("battlefield") or []:
        if limits.get(card.get("instance_id"), (False, False))[0]:
            continue
        if _controller(card) != local.get("seat_id") or not is_creature_now(card):
            continue
        if card.get("is_tapped") or card.get("is_phased_out"):
            continue
        if not _is_int(card.get("power")) or not _is_int(card.get("toughness")):
            continue
        text = _rules_text(card)
        if _DEFENDER.search(text) or _CANT_ATTACK_TEXT.search(text) or _has(card, "defender"):
            continue
        entered = card.get("turn_entered_battlefield")
        sick = card.get("summoning_sickness")
        if not _has(card, "haste") and (sick or (_is_int(entered) and turn and entered >= turn)):
            continue
        result.append(card)
    return result


def free_attackers(
    state: dict, pending: dict | None = None, *, candidate_ids: list[int] | None = None
) -> FreeAttack | None:
    """The largest attack set that is free, or None.

    Candidates are the live request's legal attackers (``candidate_ids`` or
    ``attack_candidates``), else :func:`able_attackers`. Zero-power and
    mandatory-attack bookkeeping is left to the existing guards. Returns None
    with an all-in board (that rule attacks with everything anyway), when
    nothing survives their best blocks, when nothing gets through, or when
    the attack lets more crackback through than holding would.
    """
    from arenamcp.combat_solver import _search_blocks, evaluate_attack

    players = state.get("players") or []
    local = next((player for player in players if player.get("is_local")), None)
    opponent = next((player for player in players if not player.get("is_local")), None)
    if local is None or opponent is None:
        return None
    if _all_in(state):
        return None
    battlefield = state.get("battlefield") or []
    annotate_cant_be_blocked(battlefield)
    enriched_bf = with_attached_keywords([c for c in battlefield if isinstance(c, dict)], battlefield)
    cards = {card.get("instance_id"): card for card in enriched_bf}
    if candidate_ids is None:
        raw = attack_candidates(state, pending)
        if raw:
            candidate_ids = [int(entry.get("attackerInstanceId") or 0) for entry in raw]
        else:
            candidate_ids = [card["instance_id"] for card in able_attackers(state)]
    candidates = []
    for identity in candidate_ids:
        card = cards.get(identity)
        if (
            card is None
            or _controller(card) != local.get("seat_id")
            or not _is_int(card.get("power"))
            or not _is_int(card.get("toughness"))
            or int(card["power"]) <= 0
        ):
            continue
        candidates.append(card)
    if not candidates or len(candidates) > 8:
        return None  # a wide board is the solver's call, not a cheap rule's
    our_life = int(local.get("life_total", 20))
    opp_life = int(opponent.get("life_total", 20))
    theirs = [
        card for card in enriched_bf if _controller(card) == opponent.get("seat_id") and is_creature_now(card)
    ]
    blockers = with_attached_keywords(_eligible_blockers(state, opponent.get("seat_id")), battlefield)
    crewed_variants = _crewed_blocker_variants(state, opponent.get("seat_id"), blockers)
    ours_home = [
        card
        for card in enriched_bf
        if _controller(card) == local.get("seat_id")
        and "creature" in _types(card)
        and not card.get("is_tapped")
        and _is_int(card.get("power"))
        and _is_int(card.get("toughness"))
    ]
    hold = evaluate_attack([], ours_home, blockers, opp_life, our_life, theirs)
    attacking = list(candidates)
    damage = 0
    for _ in range(len(candidates) + 1):
        if not attacking:
            return None
        plan = _search_blocks(attacking, blockers, opp_life)
        if plan is None:
            damage = sum(int(card["power"]) for card in attacking)
            dead = []
        else:
            groups: dict[int, list[dict]] = {}
            by_id = {card["instance_id"]: card for card in blockers}
            for blocker_id, attacker_id in plan.assignments.items():
                if attacker_id and blocker_id in by_id:
                    groups.setdefault(attacker_id, []).append(by_id[blocker_id])
            dead = [
                card
                for card in attacking
                if _resolve_attacker(card, groups.get(card["instance_id"], [])).attacker_died
            ]
            damage = plan.damage_through
        if not dead and crewed_variants:
            for _vehicle, variant in crewed_variants:
                v_plan = _search_blocks(attacking, variant, opp_life)
                if v_plan is None or v_plan.damage_through > damage:
                    continue
                damage = min(damage, v_plan.damage_through)
                v_groups: dict[int, list[dict]] = {}
                v_by_id = {card["instance_id"]: card for card in variant}
                for blocker_id, attacker_id in v_plan.assignments.items():
                    if attacker_id and blocker_id in v_by_id:
                        v_groups.setdefault(attacker_id, []).append(v_by_id[blocker_id])
                v_dead = [
                    card
                    for card in attacking
                    if _resolve_attacker(card, v_groups.get(card["instance_id"], [])).attacker_died
                ]
                if v_dead:
                    dead = v_dead
                    break
        if not dead:
            break
        attacking = [card for card in attacking if card not in dead]
    if not attacking or damage <= 0:
        return None
    attacking_ids = {card["instance_id"] for card in attacking}
    home = [card for card in ours_home if card["instance_id"] not in attacking_ids or _has(card, "vigilance")]
    attack = evaluate_attack(attacking, home, blockers, opp_life, our_life, theirs)
    if attack.worst_case_crackback > hold.worst_case_crackback:
        return None
    names = [str(card.get("name") or card["instance_id"]) for card in attacking]
    return FreeAttack(
        attacker_ids=[card["instance_id"] for card in attacking],
        attacker_names=names,
        damage=damage,
        crackback=attack.worst_case_crackback,
        hold_crackback=hold.worst_case_crackback,
        explanation=(
            f"{', '.join(names)}: {damage} through their best blocks, none of them dies, "
            f"crackback {attack.worst_case_crackback} (holding everything: {hold.worst_case_crackback})"
        ),
    )


# --- Declare-blockers safety ----------------------------------------------------
#
# 2026-10-06 G2 T10 (match 3da54de9): at 20 life the model chump-blocked a
# trampling 4/4 Beast with Mindseeker Oculus (2/1). Three damage trampled
# over anyway; the block saved one point of life for a creature.
# 2026-10-06 15:23:16: a Declare Blockers request with a legal no-block and a
# legal block went MANUAL REQUIRED because the planner returned no actions and
# the safe default refused to declare anything. The helpers below give that
# safe default a validated declaration and drop chump blocks that buy little.

# At or below this life after combat, a chump that saves damage is kept.
CHUMP_DANGER_LIFE = 5
# The blocker's own text pays off dying or blocking: the chump has value.
_BLOCKER_PAYOFF = re.compile(
    r"\bwhen(?:ever)?\b[^.]*\b(?:dies|die|blocks?|is put into (?:a|your) graveyard|leaves the battlefield)\b"
    r"|\b(?:undying|persist|afterlife)\b"
    r"|:[^.\n]*\bgets? \+\d+/"
)
# Damage the attacker deals to a player is worth more than its number. "deal"
# too: 2026-10-19 07:34:34 the guard dropped a Rabbit's block on Dark Leo &
# Shredder ("Whenever Dark Leo & Shredder deal combat damage to a player,
# create a 1/1 black Ninja creature token...") as a one-damage chump.
_ATTACKER_HIT_PAYOFF = re.compile(
    r"deals? (?:combat )?damage to (?:a player|an opponent|that player|you)\b|\b(?:infect|toxic|poisonous)\b"
)
# An instant-speed trick that can turn a chump into a winning block.
_BLOCK_TRICK = re.compile(
    r"\bgets? \+(?:\d+|x)/\+(?:\d+|x)\b"
    r"|\bgains? (?:first strike|double strike|deathtouch|indestructible)\b"
    r"|\bprevent all combat damage\b"
)


def _local_player(state: dict) -> dict | None:
    return next((player for player in state.get("players") or [] if player.get("is_local")), None)


def _next_attack_damage(
    threats: list[dict], blockers: list[dict], factors: dict | None = None, used: set | None = None
) -> int:
    """Their next attack's damage through our ``blockers``, each chumping one of their biggest attackers (#171).

    ``used``: filled with the ``id()`` of each blocker that chumps (an extra
    combat has those dead, ``_attacks_damage``).

    2026-10-19 match 2b77f14d T9: the chump guard compared our life with their
    whole board's power (47 against our 19), so every chump looked worthless
    and all four were dropped (19 -> 6; the next attack was lethal). A blocker
    absorbs an attacker it can block (flying/reach, two for menace; a
    trampler's excess over the blockers' toughness still gets through), their
    biggest attackers first and our least flexible blocker first. No first
    strike, deathtouch or pump: a forecast. ``factors``: controller seat ->
    damage multiplier (``_damage_factors``).
    """
    factors = factors or {}

    def hits(card: dict) -> int:
        return max(0, int(card["power"])) * factors.get(_controller(card), 1)

    reach = {id(blocker): sum(1 for threat in threats if _can_block(threat, blocker)) for blocker in blockers}
    free = sorted(blockers, key=lambda blocker: reach[id(blocker)])
    total = 0
    for threat in sorted(threats, key=hits, reverse=True):
        need = 2 if _has(threat, "menace") else 1
        able = [blocker for blocker in free if _can_block(threat, blocker)][:need]
        if len(able) < need:
            total += hits(threat)
            continue
        chumps = {id(blocker) for blocker in able}
        free = [blocker for blocker in free if id(blocker) not in chumps]
        if used is not None:
            used |= chumps
        if _has(threat, "trample"):
            excess = max(0, int(threat["power"]) - sum(max(0, int(blocker["toughness"])) for blocker in able))
            total += excess * factors.get(_controller(threat), 1)
    return total


def _attacks_damage(threats: list[dict], blockers: list[dict], factors: dict | None, combats: int) -> int:
    """``_next_attack_damage`` over ``combats`` combats of the same threats (an extra combat phase,
    #191): each combat's chump blockers are gone for the next one."""
    total, free = 0, list(blockers)
    for _combat in range(max(1, combats)):
        used: set = set()
        total += _next_attack_damage(threats, free, factors, used)
        free = [blocker for blocker in free if id(blocker) not in used]
    return total


def _their_next_attack(state: dict, theirs: list[dict], local_seat) -> tuple[list[dict], int]:
    """(their creatures as their next attack sends them, its combats) for the chump guard's forecast.

    Each creature that can attack then carries its instant-speed pumps with
    their mana and Treasures of that turn, and the side's attack-trigger
    grants when those attackers meet them (Harbin's five Soldiers; ledger
    #193, #194); an attacker with an extra-combat trigger (Aurelia) makes it
    two combats (#191).
    """
    from arenamcp.attack_potential import (
        apply_grants,
        attack_tokens_of,
        extra_combat_of,
        grants_of,
        make_attack_tokens,
        pumped_attackers,
    )
    from arenamcp.board_model import _int, engines_of

    able = [card for card in theirs if can_attack_next_turn(card)]
    able = pumped_attackers(able, state, next_turn=True)
    opp_cards = [
        card
        for card in state.get("battlefield") or []
        if isinstance(card, dict) and _controller(card) not in (None, local_seat)
    ]
    opp_seats = {_controller(c) for c in theirs if _controller(c) not in (None, local_seat)}
    if opp_seats and local_seat is not None:
        engines = engines_of(state.get("battlefield") or [], local_seat, next(iter(opp_seats)))
        if engines is not None and engines.combat_counters:
            combat_grow = engines.combat_targets(able)
            if combat_grow:
                able = [
                    {
                        **c,
                        "power": (_int(c.get("power")) or 0) + n,
                        "toughness": (_int(c.get("toughness")) or 0) + n,
                    }
                    if (n := combat_grow.get(_int(c.get("instance_id")) or 0, 0))
                    else c
                    for c in able
                ]
    team_toks = tuple(tok for card in opp_cards for tok in attack_tokens_of(card) if not tok.self_attack)
    created_toks = make_attack_tokens(able, team_tokens=team_toks)
    if created_toks:
        able = [*able, *created_toks]
    grants = [grant for card in opp_cards for grant in grants_of(card)]
    if grants:
        able = apply_grants(able, grants)[0]
    combats = 2 if any(extra_combat_of(card) for card in able) else 1
    return able, combats


def _extra_combat_threats(state: dict, attackers: list[dict], local_seat) -> list[dict]:
    """Their creatures in the extra combat that follows this one (none when none follows, #191).

    The attackers again (their pumps kept), and their other untapped creatures
    that are not summoning sick.
    """
    from arenamcp.attack_potential import extra_combats_now

    if extra_combats_now(state, attackers) is None:
        return []
    attacking = {card.get("instance_id") for card in attackers}
    others = [
        card
        for card in state.get("battlefield") or []
        if isinstance(card, dict)
        and _controller(card) not in (None, local_seat)
        and card.get("instance_id") not in attacking
        and is_creature_now(card)
        and _known_body(card)
        and not card.get("is_tapped")
        and not card.get("summoning_sickness")
        and can_attack_next_turn(card)
    ]
    return [*attackers, *others]


def extra_combat_damage(state: dict, attackers: list[dict], assignments: dict[int, int]) -> int:
    """Damage the extra combat after this one deals us under these blocks (0 when none follows, #191).

    The attackers that survive this combat, and their other able creatures,
    into our untapped creatures the blocks leave alive, each of ours chumping
    one of their biggest (``_next_attack_damage``).
    """
    local = _local_player(state)
    if local is None:
        return 0
    local_seat = local.get("seat_id")
    threats = _extra_combat_threats(state, attackers, local_seat)
    if not threats:
        return 0
    cards = {card.get("instance_id"): card for card in state.get("battlefield") or []}
    ours = [
        card
        for card in cards.values()
        if _controller(card) == local_seat
        and is_creature_now(card)
        and _known_body(card)
        and not card.get("is_tapped")
        and not _CANT_BLOCK.search(_rules_text(card))
    ]
    left, coming = _after_combat(attackers, assignments, cards, ours, threats)
    return _next_attack_damage(coming, left, _damage_factors(state, threats, local_seat))


def _after_combat(
    attackers: list[dict], plan: dict[int, int], cards: dict, ours: list[dict], threats: list[dict]
) -> tuple[list[dict], list[dict]]:
    """(our creatures, their attackers) left for their next attack after this combat under ``plan`` (#171)."""
    died: set = set()
    killed: set = set()
    for attacker in attackers:
        identity = attacker.get("instance_id")
        group = [
            cards[blocker] for blocker, target in plan.items() if target == identity and blocker in cards
        ]
        if not group:
            continue
        outcome = _resolve_attacker(attacker, group)
        died |= {card.get("instance_id") for card in outcome.blockers_died}
        if outcome.attacker_died:
            killed.add(identity)
    return (
        [card for card in ours if card.get("instance_id") not in died],
        [card for card in threats if card.get("instance_id") not in killed],
    )


def _chump_for_next_attack(
    life_with: int,
    life_without: int,
    next_with: int,
    next_without: int,
    *,
    wider: bool,
    line_survives=None,
) -> bool:
    """Whether a chump stays for their next attack (#171).

    ``next_with`` / ``next_without``: that attack's damage through our blockers
    left with the chump (its blocker dead) and without it (``_next_attack_damage``).
    It stays when it is what keeps us out of lethal range then. When we are dead
    then either way, it stays if they have more creatures than we do (``wider``:
    each body we keep absorbs only one of many attackers, the life it saves now
    is the scarcer resource), else as the line search says: its best line
    living through that attack (``line_survives()``, None without a search)
    counts on the life.
    """
    dead_with, dead_without = life_with <= next_with, life_without <= next_without
    if not dead_without:
        return False
    if not dead_with:
        return True
    return wider or bool(line_survives is not None and line_survives())


def _line_search_survives_their_next_attack(state: dict) -> bool | None:
    """Whether the line search's best line lives through their next attack (#171); None without a search."""
    try:
        from arenamcp.board_assessment import assess
        from arenamcp.line_search import DEAD, is_result_usable

        result = getattr(assess(state), "line_search", None)
        if not is_result_usable(result):
            return None
        best = result.best
        if best.cls != DEAD or best.dead_turn is None:
            return True
        turn = state.get("turn") or {}
        number = turn.get("turn_number")
        local = _local_player(state)
        if not _is_int(number) or local is None:
            return None
        ours_now = turn.get("active_player") == local.get("seat_id")
        return best.dead_turn > number + (1 if ours_now else 2)
    except Exception:  # the strategic layer never decides a guard on its own failure
        logger.debug("line search death turn unavailable", exc_info=True)
        return None


def _refused_chumps(
    plan, attackers: list[dict], defenders: dict[int, dict], life: int
) -> list[tuple[list[int], int]]:
    """The chumps in ``plan`` that ``wasteful_chump_blocks`` would drop, as (blocker ids, attacker id).

    Mirrors the guard without the board context a crackback forecast lacks
    (planeswalkers, tricks in hand, the rest of their board, a line search):
    their next attack is these attackers again. Each is judged against the
    whole plan.
    """
    groups: dict[int, list[int]] = {}
    for blocker, attacker in plan.assignments.items():
        groups.setdefault(attacker, []).append(blocker)
    refused = []
    life_with = life - plan.net_life_lost
    ours = list(defenders.values())
    threats = [card for card in attackers if can_attack_next_turn(card)]
    wider = len(attackers) > len(ours)
    for attacker in attackers:
        identity = int(attacker.get("instance_id") or 0)
        blockers = groups.get(identity, [])
        unit = 2 if _has(attacker, "menace") and len(blockers) == 2 else 1
        if len(blockers) != unit:
            continue
        bodies = [defenders[blocker] for blocker in blockers]
        outcome = _resolve_attacker(attacker, bodies)
        if outcome.attacker_died or any(body not in outcome.blockers_died for body in bodies):
            continue
        if any(_BLOCKER_PAYOFF.search(_rules_text(body)) for body in bodies):
            continue
        if outcome.damage_through == 0 and (
            loses_on_combat_hit(attacker) or _ATTACKER_HIT_PAYOFF.search(_rules_text(attacker))
        ):
            continue
        death_gain, _ = combat_solver._death_life(attacker, outcome)
        life_without = life_with - (
            _resolve_attacker(attacker, []).damage_through
            - outcome.damage_through
            + outcome.blocker_life_gained
            + death_gain
        )
        if life_without <= CHUMP_DANGER_LIFE:
            continue
        without = {b: a for b, a in plan.assignments.items() if b not in blockers}
        left_with, coming_with = _after_combat(attackers, plan.assignments, defenders, ours, threats)
        left_without, coming_without = _after_combat(attackers, without, defenders, ours, threats)
        if _chump_for_next_attack(
            life_with,
            life_without,
            _next_attack_damage(coming_with, left_with),
            _next_attack_damage(coming_without, left_without),
            wider=wider,
        ):
            continue
        refused.append((blockers, identity))
    return refused


def guarded_block_plan(
    attackers: list[dict],
    defenders: list[dict],
    life: int,
    *,
    max_options: int = 50_000,
    defender: LossState = LossState(),
):
    """Our best blocks against ``attackers`` (a crackback forecast) without chumps the chump guard refuses.

    2026-10-19 T10 (match c36db3a3): the free-attack rule held Slickshot
    Show-Off back because, kept home, it would chump Elenda, Saint of Dusk
    4/4 at 18 life and stop the whole crackback. ``wasteful_chump_blocks``
    drops exactly that chump above CHUMP_DANGER_LIFE (on T11 we did not block
    and took 4), so holding stopped nothing. The refused chumps are forbidden
    and the search re-run once (at most two searches, as the attack budget
    assumes); if dropping them all together leaves us at CHUMP_DANGER_LIFE or
    less, the chumps stay.
    """
    if not attackers:
        return None
    key = ("guarded_blocks", _cards_key(attackers), _cards_key(defenders), life, max_options, defender)
    return _memoized(key, lambda: _guarded_block_plan(attackers, defenders, life, max_options, defender))


def _guarded_block_plan(
    attackers: list[dict], defenders: list[dict], life: int, max_options, defender=LossState()
):
    plan = combat_solver._search_blocks(
        attackers, defenders, life, max_options=max_options, defender=defender
    )
    if any(_resolve_attacker(a, []).poison_given or _resolve_attacker(a, []).cards_milled for a in attackers):
        # Life-only chump pruning cannot disprove a poison/mill-saving block.
        return plan
    by_id = {int(card.get("instance_id") or 0): card for card in defenders}
    attacker_ids = {int(card.get("instance_id") or 0) for card in attackers}
    if (
        plan is None
        or not _is_int(life)
        or 0 in by_id
        or len(by_id) != len(defenders)
        or 0 in attacker_ids
        or len(attacker_ids) != len(attackers)
        or not all(_known_body(card) for card in [*attackers, *defenders])
    ):
        return plan
    refused = _refused_chumps(plan, attackers, by_id, life)
    if not refused:
        return plan
    forbidden: dict[int, set[int]] = {}
    for blockers, attacker in refused:
        for blocker in blockers:
            forbidden.setdefault(blocker, set()).add(attacker)
    allowed = {blocker: attacker_ids - ids for blocker, ids in forbidden.items()}
    guarded = combat_solver._search_blocks(
        attackers, defenders, life, blocker_allowed_attackers=allowed, max_options=max_options
    )
    if guarded is None or life - guarded.net_life_lost <= CHUMP_DANGER_LIFE:
        return plan
    return guarded


# --- Combat-damage triggers that add damage this combat ----------------------
#
# 2026-10-19 T21 (match cd41ad5a, Brawl): "Whenever Shark Shredder deals combat
# damage to a player, put up to one target creature card from that player's
# graveyard onto the battlefield under your control. It enters tapped and
# attacking that player." Shark has first strike, so the Hare Apparent it took
# from our graveyard dealt 2 more in the regular damage step. The block guard
# counted 12 into 14 life ("survival at 2"), Leonardo blocked the Hare, and the
# real 14 was exactly lethal; Leonardo on Shark kept us at 4.

_HIT_TRIGGER = re.compile(
    r"\bwhenever (?P<who>[^,.\n]+?) deals? combat damage to (?:a player|an opponent|a player or planeswalker)"
    r"\b,? (?P<effect>[^\n]*)"
)
_GROUP_SUBJECT = re.compile(r"^(?:a|an|one or more|another|each|equipped|enchanted|other)\b")
_REANIMATE_ATTACKING = re.compile(
    r"\b(?:put|return)s? (?:up to )?(?P<n>a|an|one|two|three|\d+)? ?(?:target )?creature cards? from "
    r"(?P<whose>that player's|your|a|an opponent's|their) graveyards? (?:onto|to) the battlefield"
    r"[^\n]*?\battacking\b"
)
_TOKEN_ATTACKING = re.compile(
    r"\bcreate (?P<n>a|an|one|two|three|\d+) (?:tapped )?(?P<p>\d+)/\d+ [^.\n]*?tokens?[^.\n]*?\battacking\b"
)
_HIT_LOSS = re.compile(
    r"\b(?:that player|defending player|each opponent|target (?:player|opponent)) loses (?P<n>\d+) life"
    r"|\bdeals? (?P<d>\d+) damage to (?:that player|defending player|each opponent|target (?:player|opponent)"
    r"|any target)"
)
_COUNT_WORDS = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3, None: 1}


def _count(word: str | None) -> int:
    return int(word) if word and word.isdigit() else _COUNT_WORDS.get(word, 1)


def hit_bonus(attacker: dict, state: dict, defender_seat) -> int:
    """Extra damage this combat when ``attacker`` deals combat damage to the defending player.

    Its own trigger only: "that player loses N life" / "deals N damage to that
    player" (twice with double strike); and, for a first or double striker
    whose trigger resolves before the regular damage step, a creature card
    returned from a graveyard (the biggest ones there) or tokens that enter
    attacking. 0 when nothing applies.
    """
    total = 0
    striker = _has(attacker, "first strike") or _has(attacker, "double strike")
    for trigger in _HIT_TRIGGER.finditer(_rules_text(attacker)):
        if _GROUP_SUBJECT.match(trigger.group("who").strip()):
            continue
        effect = trigger.group("effect")
        for loss in _HIT_LOSS.finditer(effect):
            total += int(loss.group("n") or loss.group("d")) * (2 if _has(attacker, "double strike") else 1)
        if not striker:
            continue
        reanimate = _REANIMATE_ATTACKING.search(effect)
        if reanimate:
            whose = reanimate.group("whose")
            seats = (
                {defender_seat}
                if whose in ("that player's", "an opponent's", "their")
                else {_controller(attacker)}
                if whose == "your"
                else None
            )
            powers = sorted(
                (
                    int(card["power"])
                    for card in state.get("graveyard") or []
                    if "creature" in _types(card)
                    and _is_int(card.get("power"))
                    and (seats is None or card.get("owner_seat_id") in seats)
                ),
                reverse=True,
            )
            total += sum(max(0, power) for power in powers[: _count(reanimate.group("n"))])
        token = _TOKEN_ATTACKING.search(effect)
        if token:
            total += _count(token.group("n")) * int(token.group("p"))
    return total


def with_hit_bonus(attackers: list[dict], state: dict, defender_seat) -> list[dict]:
    """``attackers`` with ``combat_hit_bonus`` set where ``hit_bonus`` applies (copies; others unchanged)."""
    marked = []
    for card in attackers:
        bonus = hit_bonus(card, state, defender_seat) if _known_body(card) else 0
        marked.append({**card, "combat_hit_bonus": bonus} if bonus > 0 else card)
    return marked


def _legal_block_map(state: dict, pending: dict | None) -> dict[int, set[int]] | None:
    """Blocker id -> attacker ids it may block, from the live request or the logged one.

    A blocker the request shows selected counts with its options from this
    combat (``combat_solver.blocker_options``), not as unable to block.
    """
    from arenamcp.combat_solver import blocker_options

    context = state.get("decision_context") or {}
    raw = pending.get("blockers") if isinstance(pending, dict) else None
    if not isinstance(raw, list):
        raw = context.get("raw_blockers")
    if not isinstance(raw, list):
        return None
    return blocker_options(raw, context.get("blocker_options"))


def _incoming_attackers(
    state: dict, local_seat: int | None, legal: dict[int, set[int]] | None
) -> list[dict] | None:
    """Opposing attackers this combat; None when one is named but not on the board.

    Attackers whose combat-damage trigger adds damage this combat carry
    ``combat_hit_bonus`` (``with_hit_bonus``), and each carries the
    instant-speed pumps their open mana and Treasures pay for after blocks
    (``attack_potential.pumped_attackers``, ledger #193: three Captain Lannery
    Storms +4 each from four Treasures turned "9 incoming" into 21).
    """
    from arenamcp.attack_potential import pumped_attackers

    cards = {card.get("instance_id"): card for card in state.get("battlefield") or []}
    ids: set[int] = set()
    for identity in (state.get("decision_context") or {}).get("attacker_ids") or []:
        if str(identity).isdigit():
            ids.add(int(identity))
    for allowed in (legal or {}).values():
        ids.update(allowed)
    for card in cards.values():
        if card.get("is_attacking") and _controller(card) != local_seat:
            ids.add(card.get("instance_id"))
    if any(identity not in cards for identity in ids):
        return None
    ids -= phantom_attackers(state, ids)
    return with_hit_bonus(
        pumped_attackers([cards[identity] for identity in sorted(ids)], state), state, local_seat
    )


def phantom_attackers(state: dict, attacker_ids, raw_blockers: list | None = None) -> set[int]:
    """Attacker ids Arena's DeclareBlockers request shows are not attacking.

    2026-10-19 T9 (match 6175f002, Player.log gsid 268-270): the opponent
    declared Momo, Playful Pet and Guiding Hydra, then withdrew the Hydra
    before submitting; our log state kept Hydra attacking and the block
    guard counted its 4 damage. The request's blockers list every attacker
    each may block. An attacker missing from the list of a blocker that could
    legally block it by keywords and text is not attacking. Menace attackers
    and blockers with blocking restrictions prove nothing; an unblockable
    attacker (a flyer against ground blockers) is never in the list and stays,
    and so does any attacker while a "can't be blocked" effect may apply to it.
    """
    if raw_blockers is None:
        raw_blockers = (state.get("decision_context") or {}).get("raw_blockers")
    if not isinstance(raw_blockers, list):
        return set()
    battlefield = state.get("battlefield") or []
    annotate_cant_be_blocked(battlefield)
    if any(_UNBLOCKABLE_TEXT.search(_rules_text(card)) for card in _resolved_this_turn(state)):
        return set()
    cards = {card.get("instance_id"): card for card in battlefield}
    phantoms: set[int] = set()
    confirmed: set[int] = set()
    for entry in raw_blockers:
        if not isinstance(entry, dict):
            continue
        try:
            blocker = cards.get(int(entry.get("blockerInstanceId") or entry.get("instanceId") or 0))
            listed = {int(identity) for identity in entry.get("attackerInstanceIds") or []}
            confirmed.update(listed)
            confirmed.update(int(identity) for identity in entry.get("selectedAttackerInstanceIds") or [])
        except (TypeError, ValueError):
            continue
        if blocker is None or not listed or _CANT_BLOCK.search(_rules_text(blocker)):
            continue
        for identity in attacker_ids:
            attacker = cards.get(identity)
            if (
                attacker is not None
                and identity not in listed
                and not _has(attacker, "menace")
                and not _UNBLOCKABLE_TEXT.search(_rules_text(attacker))
                and _can_block(attacker, blocker)
            ):
                phantoms.add(identity)
    # A current legal or selected block proves the attacker is still in combat,
    # even if a different blocker cannot be assigned to it.
    return phantoms - confirmed


_UNBLOCKABLE_TEXT = re.compile(r"can(?:'|no)t be blocked|\bunblockable\b")


def _known_body(card: dict | None) -> bool:
    return card is not None and _is_int(card.get("power")) and _is_int(card.get("toughness"))


# Replacement effects that multiply a source's damage to us. 2026-10-12 T9
# (recorded game): Absorbing Man and Titania ("Double all damage that
# creature sources you control would deal") was out; the chump guard counted
# Railway Brawler's 11 at face value, dropped the Arboreal Grazer block ("at 21
# life we stay at 10") and the doubled 22 killed us — the block left us at 5.
_DAMAGE_MULTIPLIER = re.compile(
    r"\b(?P<all>double|triple) all damage that [^.]*?sources? (?P<all_whose>you control )?would deal"
    r"|\bif an? (?:[a-z]+ )?(?:source|creature)s? (?P<whose>you control )?would deal (?:combat )?damage "
    r"to (?P<to>[^,.]*), (?:it|that source|that creature) deals (?P<mult>double|triple) that damage"
)
_FACTORS = {"double": 2, "triple": 3}


def damage_to_us_factor(state: dict, attacker_seat, local_seat) -> int:
    """How many times over ``attacker_seat``'s creatures' damage reaches us (1 = printed power).

    Each doubler on the battlefield counts once per permanent (Arena's text
    sometimes repeats a clause), and several stack. A colour-restricted
    clause ("a red source") is counted anyway: overstating their damage only
    keeps a block.
    """
    factor = 1
    for card in state.get("battlefield") or []:
        controller = _controller(card)
        clauses = set()
        for match in _DAMAGE_MULTIPLIER.finditer(_rules_text(card)):
            whose = match.group("all_whose") or match.group("whose")
            if whose and controller != attacker_seat:
                continue  # their sources only when they control the doubler
            to = match.group("to")
            if to is not None and not (
                "player" in to
                or ("opponent" in to and controller != local_seat)
                or (re.search(r"\byou\b", to) and controller == local_seat)
            ):
                continue
            clauses.add(match.group("all") or match.group("mult"))
        for word in clauses:
            factor *= _FACTORS[word]
    return factor


def _damage_through(
    attackers: list[dict], assignments: dict[int, int], cards: dict, factors: dict | None = None
) -> int:
    """Damage reaching us, with ``factors`` (controller seat -> multiplier) applied per attacker."""
    total = 0
    for attacker in attackers:
        group = [
            cards[blocker]
            for blocker, target in assignments.items()
            if target == attacker.get("instance_id") and blocker in cards
        ]
        total += _resolve_attacker(attacker, group).damage_through * (factors or {}).get(
            _controller(attacker), 1
        )
    return total


def _damage_factors(state: dict, creatures: list[dict], local_seat) -> dict:
    """Controller seat -> damage multiplier for the controllers of ``creatures``."""
    seats = {_controller(card) for card in creatures}
    return {seat: damage_to_us_factor(state, seat, local_seat) for seat in seats}


def _affordable_block_trick(state: dict, local: dict) -> str:
    """Name of an instant/flash pump or protection trick our untapped mana pays for."""
    mana = _untapped_mana(state, local)
    for card in state.get("hand") or []:
        text = _rules_text(card)
        flash = "flash" in (card.get("keywords") or ()) or re.search(r"(?m)^\s*flash\b", text)
        if ("instant" in _types(card) or flash) and _BLOCK_TRICK.search(text):
            if _mana_value(card.get("mana_cost") or "") <= mana:
                return card.get("name") or "an instant"
    return ""


def _may_guard_planeswalker(attacker: dict, damage_with_block: int, cards: dict, local_seat) -> bool:
    """The block may be protecting one of our planeswalkers rather than our life.

    The log path does not record whom an attacker attacks, so an unknown
    target is checked against every planeswalker we control.
    """
    target = attacker.get("attack_target_id")
    if _is_int(target) and target in cards:
        return True  # attacking a permanent of ours
    if _is_int(target) and target > 0:
        return False  # attacking a player
    unblocked = _resolve_attacker(attacker, []).damage_through
    for card in cards.values():
        if _controller(card) != local_seat or "planeswalker" not in _types(card):
            continue
        remaining = loyalty(card)
        if remaining is None or damage_with_block < remaining <= unblocked:
            return True
    return False


def walker_saving_blocks(
    attackers: list[dict],
    blockers: list[dict],
    assignments: dict[int, int],
    legal: dict[int, set[int]],
    cards: dict,
    local_seat,
    *,
    own_commanders: set[int] | frozenset[int] = frozenset(),
) -> dict[int, int]:
    """Extra blocks that keep one of our attacked planeswalkers alive, as blocker id -> attacker id.

    The block solver only weighs our life, so an attack on our walker was
    never blocked unless the planner proposed it (2026-10-18 pro game, match 1
    turn 10: Teyo chump-blocked a 5/5 Saheeli to keep Garruk, Curse Breaker
    alive). For each walker the attackers aimed at it would finish, the
    unassigned blocker that brings that damage below its loyalty is added,
    the cheapest body first, and only when the body is worth less than the
    walker (``walker_value``). Attackers whose target is unknown are left alone.
    """
    from arenamcp.combat_solver import walker_value

    added: dict[int, int] = {}
    used = set(assignments)
    by_id = {card.get("instance_id"): card for card in blockers}
    for walker in cards.values():
        if _controller(walker) != local_seat or "planeswalker" not in _types(walker):
            continue
        remaining = loyalty(walker)
        if remaining is None or remaining <= 0:
            continue
        aimed = [a for a in attackers if a.get("attack_target_id") == walker.get("instance_id")]
        if not aimed or not all(_known_body(a) for a in aimed):
            continue

        def damage(plan: dict[int, int], aimed=aimed) -> int:
            return sum(
                _resolve_attacker(
                    {**a, "combat_hit_bonus": 0} if a.get("combat_hit_bonus") else a,
                    [by_id[b] for b, t in plan.items() if t == a["instance_id"] and b in by_id],
                ).damage_through
                for a in aimed
            )

        plan = {**assignments, **added}
        if damage(plan) < remaining:
            continue
        options = []
        for blocker_id, allowed in legal.items():
            blocker = by_id.get(blocker_id)
            if (
                blocker is None
                or not _known_body(blocker)
                or blocker_id in used
                or _material(blocker) >= walker_value(remaining)
            ):
                continue
            is_cmd = 1 if blocker_id in own_commanders else 0
            is_non_token = (
                0
                if blocker.get("is_token") or "token" in str(blocker.get("object_kind") or "").lower()
                else 1
            )
            for attacker in aimed:
                if attacker["instance_id"] not in allowed:
                    continue
                assigned_count = sum(1 for t in plan.values() if t == attacker["instance_id"])
                # Adding a single blocker to an unblocked menace attacker is illegal.
                if _has(attacker, "menace") and assigned_count == 0:
                    continue
                cap = max_blockers(attacker, cards)
                if cap is not None and assigned_count >= cap:
                    continue
                trial = {**plan, blocker_id: attacker["instance_id"]}
                if damage(trial) < remaining:
                    options.append(
                        (_material(blocker), is_cmd, is_non_token, blocker_id, attacker["instance_id"])
                    )
        if options:
            _cost, _cmd, _tok, blocker_id, attacker_id = min(options)
            added[blocker_id] = attacker_id
            used.add(blocker_id)
    return added


def wasteful_chump_blocks(
    state: dict, assignments: dict[int, int], pending: dict | None = None
) -> dict[int, str]:
    """Planned chump blocks that buy too little, as blocker id -> reason.

    A chump block here is a single blocker that dies while its attacker
    survives. Against menace two blockers are the smallest legal block, so a
    pair whose creatures both die without killing the attacker is one chump:
    both go or both stay, never one (a lone blocker on a menace attacker is
    illegal; Arena rejects the declaration). A chump is dropped only when
    everything below holds:
      - without it we are still above CHUMP_DANGER_LIFE after this combat
        (not lethal or near-lethal), and it is not what keeps us out of
        lethal range of their next attack: every creature of theirs that can
        attack then and survives this combat, into the creatures this combat
        leaves us, each absorbing one of their biggest attackers
        (``_next_attack_damage``; #171, match 2b77f14d T9: their raw board
        power, 47 against our 19, dropped all four chumps). Dead then either
        way, it stays when they have more creatures than we do, or when the
        line search's best line lives through that attack;
      - the blocker has no death/block payoff or self-pump ability;
      - the attacker has no damage-to-player payoff (or infect/toxic) that the
        block fully stops;
      - the block cannot be what keeps one of our planeswalkers alive (the
        attacker is attacking us, or no walker's loyalty sits between the
        damage with and without the block; unknown loyalty keeps the block);
      - no instant-speed pump or protection trick in hand is affordable.
    Gang blocks, trades, blocks that kill the attacker (deathtouch, first
    strike) and anything with unknown power/toughness are always kept.

    Their attackers carry the pumps their Treasures and open mana pay for
    after blocks (``_incoming_attackers``; ledger #193), and a pump we can't
    price keeps every block. Their next attack is the extra combat that
    follows this one when an attacker's trigger grants it (#191), else their
    next turn's, with its pumps, attack-trigger grants and extra combat
    (``_their_next_attack``, #194).
    """
    from arenamcp.attack_potential import unpriced_pumps

    local = _local_player(state)
    if local is None or not assignments:
        return {}
    life = local.get("life_total")
    if not _is_int(life) or life <= 0:
        return {}
    local_seat = local.get("seat_id")
    cards = {card.get("instance_id"): card for card in state.get("battlefield") or []}
    attackers = _incoming_attackers(state, local_seat, _legal_block_map(state, pending))
    if not attackers or not all(_known_body(card) for card in attackers):
        return {}
    if any(_resolve_attacker(a, []).poison_given or _resolve_attacker(a, []).cards_milled for a in attackers):
        return {}  # do not undo a poison/mill-saving block using life-only arithmetic
    if _affordable_block_trick(state, local):
        return {}
    unpriced = unpriced_pumps(attackers, state)
    if unpriced:
        logger.info("Chump-block guard: keeping every block: their pump %s has no price", unpriced[0])
        return {}
    by_id = {card.get("instance_id"): card for card in attackers}
    groups: dict[int, list[int]] = {}
    for blocker, attacker in assignments.items():
        groups.setdefault(attacker, []).append(blocker)
    # Their next attack (#171): every opposing creature that can attack then, less those this
    # combat kills, into our creatures this combat leaves (_next_attack_damage).
    theirs = [
        card
        for card in cards.values()
        if _controller(card) not in (None, local_seat)
        and "creature" in _types(card)
        and _is_int(card.get("power"))
    ]
    ours = [
        card
        for card in cards.values()
        if _controller(card) == local_seat
        and "creature" in _types(card)
        and _known_body(card)
        and not _CANT_BLOCK.search(_rules_text(card))
        and not leaves_at_our_end_step(card)
    ]
    threats = _extra_combat_threats(state, attackers, local_seat)
    if threats:  # their next attack is the extra combat this turn: our untapped creatures block it
        combats = 1
        ours = [card for card in ours if not card.get("is_tapped")]
    else:
        threats, combats = _their_next_attack(state, theirs, local_seat)
    wider = len(theirs) > sum(
        1 for card in cards.values() if _controller(card) == local_seat and "creature" in _types(card)
    )
    factors = _damage_factors(state, attackers + threats, local_seat)
    through = _damage_through(attackers, assignments, cards, factors)
    line_survives: list = []  # the line search's verdict, asked once and only when needed

    def survives() -> bool | None:
        if not line_survives:
            line_survives.append(_line_search_survives_their_next_attack(state))
        return line_survives[0]

    def next_attack(plan: dict[int, int]) -> int:
        left, coming = _after_combat(attackers, plan, cards, ours, threats)
        return _attacks_damage(coming, left, factors, combats)

    # Candidates first, judged one at a time against the full plan; then dropped
    # cumulatively (smallest saving first) against what is still kept. 2026-10-19
    # 13:48 (match bd34f972 T9, ledger #149): two chumps were each "not needed"
    # (stay at 8 / stay at 6) and together exactly lethal at 14; both were dropped.
    candidates: list[tuple[int, int, list[int], dict, list[dict]]] = []
    for attacker_id, blockers in groups.items():
        attacker = by_id.get(attacker_id) or cards.get(attacker_id)
        bodies = [cards.get(blocker) for blocker in blockers]
        unit = 2 if attacker is not None and _has(attacker, "menace") and len(blockers) == 2 else 1
        if len(blockers) != unit or not _known_body(attacker) or not all(_known_body(b) for b in bodies):
            continue
        outcome = _resolve_attacker(attacker, bodies)
        if outcome.attacker_died or any(body not in outcome.blockers_died for body in bodies):
            continue  # a trade, a kill or a blocker that survives
        if any(_BLOCKER_PAYOFF.search(_rules_text(body)) for body in bodies):
            continue
        if outcome.damage_through == 0 and (
            loses_on_combat_hit(attacker) or _ATTACKER_HIT_PAYOFF.search(_rules_text(attacker))
        ):
            continue
        if _may_guard_planeswalker(attacker, outcome.damage_through, cards, local_seat):
            continue
        alone = {b: a for b, a in assignments.items() if b not in blockers}
        saved_alone = _damage_through(attackers, alone, cards, factors) - through
        candidates.append((saved_alone, attacker_id, blockers, attacker, bodies))
    wasteful: dict[int, str] = {}
    kept = dict(assignments)
    kept_through = through
    for _saved_alone, _attacker_id, blockers, attacker, bodies in sorted(
        candidates, key=lambda c: (c[0], c[1])
    ):
        without = {b: a for b, a in kept.items() if b not in blockers}
        through_without = _damage_through(attackers, without, cards, factors)
        life_without, life_with = life - through_without, life - kept_through
        if life_without <= CHUMP_DANGER_LIFE:
            continue  # lethal or near-lethal (with the other drops): the chump buys survival
        if _chump_for_next_attack(
            life_with,
            life_without,
            next_attack(kept),
            next_attack(without),
            wider=wider,
            line_survives=survives,
        ):
            continue  # it keeps us out of lethal range next turn, or we are dead then either way
        saved = through_without - kept_through
        kept, kept_through = without, through_without
        who = " and ".join(
            f"{body.get('name') or 'blocker'} {body['power']}/{body['toughness']}" for body in bodies
        )
        reason = (
            f"{who} would die to "
            f"{attacker.get('name') or 'the attacker'} {attacker['power']}/{attacker['toughness']} without "
            f"killing it to save {saved} damage; at {life} life we stay at {life_without} without the block"
        )
        wasteful.update(dict.fromkeys(blockers, reason))
    return wasteful


def repair_menace_blocks(
    state: dict, assignments: dict[int, int], pending: dict | None = None
) -> tuple[dict[int, int], list[str]]:
    """Make a block declaration legal against menace and blocker caps.

    Never one lone blocker on a menace attacker; never more blockers than a
    "can't be blocked by more than N creatures" effect allows (repair_blocker_caps).

    2026-10-19 07:34:34 (match cd41ad5a): Rabbit 485 alone blocked Biting-Palm
    Ninja, menace from a counter (ability grpId 142); Arena answered the
    SubmitBlockersReq with FailureReason_CombatRestrictionViolated.

    A lone block is dropped, unless dropping it lets lethal damage through:
    then the cheapest unused creature that may block that attacker joins it.
    Returns the declaration (blocker id -> attacker id) and one note per change.
    """
    cards = {card.get("instance_id"): card for card in state.get("battlefield") or []}
    declared = dict(assignments)
    counts = Counter(declared.values())
    lone = [
        attacker_id
        for attacker_id, count in counts.items()
        if count == 1 and attacker_id in cards and _has(cards[attacker_id], "menace")
    ]
    if not lone:
        return repair_blocker_caps(state, declared, pending)
    local = _local_player(state) or {}
    life = local.get("life_total")
    legal = _legal_block_map(state, pending) or {}
    attackers = _incoming_attackers(state, local.get("seat_id"), legal)
    known = (
        _is_int(life)
        and attackers is not None
        and all(_known_body(card) for card in attackers)
        and all(_known_body(cards.get(blocker)) for blocker in declared)
    )
    factors = _damage_factors(state, attackers or [], local.get("seat_id")) if known else {}

    def name(identity: int) -> str:
        return f"{cards.get(identity, {}).get('name') or 'creature'} [{identity}]"

    notes: list[str] = []
    for attacker_id in lone:
        blocker_id = next(blocker for blocker, target in declared.items() if target == attacker_id)
        without = {blocker: target for blocker, target in declared.items() if blocker != blocker_id}
        partners = sorted(
            (_material(cards[blocker]), blocker)
            for blocker, allowed in legal.items()
            if attacker_id in allowed and blocker not in declared and _known_body(cards.get(blocker))
        )
        if partners and known and _damage_through(attackers, without, cards, factors) >= life:
            partner = partners[0][1]
            declared[partner] = attacker_id
            notes.append(
                f"{name(partner)} joins {name(blocker_id)} on {name(attacker_id)}: it has menace, "
                "and dropping the block is lethal"
            )
            continue
        declared = without
        notes.append(
            f"not blocking {name(attacker_id)} with {name(blocker_id)} alone: it has menace "
            "and can only be blocked by two or more creatures"
        )
    declared, cap_notes = repair_blocker_caps(state, declared, pending)
    return declared, notes + cap_notes


_BLOCKER_CAP_RE = re.compile(r"can't be blocked by more than (one|two|three|\d+) creatures?", re.IGNORECASE)
_CAP_WORDS = {"one": 1, "two": 2, "three": 3}
# A static grant from another permanent: "Each creature you control with power
# 4 or greater can't be blocked by more than one creature." (Flopsie, Bumi's
# Buddy), "Creatures you control can't be blocked by more than one creature."
_BLOCKER_CAP_GRANT_RE = re.compile(
    r"(?:each )?creatures? you control(?: with power (?P<power>\d+) or greater)? "
    r"can't be blocked by more than (?P<cap>one|two|three|\d+) creatures?",
    re.IGNORECASE,
)


def _cap_value(raw: str) -> int:
    return _CAP_WORDS.get(raw.lower()) or int(raw)


def max_blockers(attacker: dict, cards: dict[int, dict] | None = None) -> int | None:
    """How many creatures may block ``attacker`` at most, or None when unrestricted.

    Read from the attacker's own rules text and from the static grants of the
    permanents its controller controls (``cards``: instance id -> battlefield
    card). 2026-10-21 22:09 (match 7b898598): Flopsie, Bumi's Buddy made the
    9/9 Groundchuck & Dirtbag blockable by one creature only; nine Rabbits
    were declared and Arena answered IllegalRequest FailureReason_InvalidBlocker.
    """
    caps: list[int] = []
    own = re.sub(r"\([^()]*\)", "", str(attacker.get("oracle_text") or ""))
    for match in _BLOCKER_CAP_RE.finditer(own):
        caps.append(_cap_value(match.group(1)))
    controller = attacker.get("controller_seat_id")
    power = attacker.get("power")
    for card in (cards or {}).values():
        if card is attacker or card.get("controller_seat_id") != controller:
            continue
        text = re.sub(r"\([^()]*\)", "", str(card.get("oracle_text") or ""))
        for match in _BLOCKER_CAP_GRANT_RE.finditer(text):
            threshold = match.group("power")
            if threshold is not None and not (_is_int(power) and int(power) >= int(threshold)):
                continue
            caps.append(_cap_value(match.group("cap")))
    return min(caps) if caps else None


def _request_flags_restrictions(pending: dict | None) -> bool:
    """True when the DeclareBlockers request says this combat has blocking restrictions.

    The request carries ``hasRestrictions`` (top level or per blocker entry);
    the ledger #220 declaration it rejected had it true.
    """
    if not isinstance(pending, dict):
        return False
    if pending.get("hasRestrictions"):
        return True
    return any(isinstance(blk, dict) and blk.get("hasRestrictions") for blk in pending.get("blockers") or [])


def repair_blocker_caps(
    state: dict, assignments: dict[int, int], pending: dict | None = None
) -> tuple[dict[int, int], list[str]]:
    """Keep a declaration within "can't be blocked by more than N creatures".

    When more blockers than allowed sit on one attacker, keep the ones that
    kill it if any set that size does (highest power first), else the cheapest
    bodies (a chump stays a chump), and drop the rest with one note.

    ``pending``: the live DeclareBlockers request. When it flags blocking
    restrictions (``hasRestrictions``, ledger #220's second half) and no cap
    is readable from the rules text, the declaration is tightened to one
    blocker per attacker anyway: an unknown restriction rejected a nine-Rabbit
    declaration outright (match 7b898598, FailureReason_InvalidBlocker) and a
    legal-but-thinner block beats a MANUAL REQUIRED handover.
    """
    cards = {card.get("instance_id"): card for card in state.get("battlefield") or []}
    declared = dict(assignments)
    notes: list[str] = []
    strict = _request_flags_restrictions(pending)
    for attacker_id, count in Counter(declared.values()).items():
        attacker = cards.get(attacker_id)
        if attacker is None or count <= 1:
            continue
        cap = max_blockers(attacker, cards)
        if cap is None:
            if not strict:
                continue
            cap = 1  # an unknown restriction: never multi-block what we cannot prove accepts it
        elif count <= cap:
            continue
        blockers = [blocker for blocker, target in declared.items() if target == attacker_id]

        def power_of(blocker: int) -> int:
            card = cards.get(blocker) or {}
            return int(card["power"]) if _is_int(card.get("power")) else 0

        toughness = int(attacker["toughness"]) if _is_int(attacker.get("toughness")) else None
        by_power = sorted(blockers, key=lambda b: (-power_of(b), _material(cards.get(b) or {})))
        killers = by_power[:cap]
        kills = toughness is not None and (
            sum(power_of(b) for b in killers) >= toughness
            or any(_has(cards.get(b) or {}, "deathtouch") for b in killers)
        )
        keep = killers if kills else sorted(blockers, key=lambda b: (_material(cards.get(b) or {}), b))[:cap]
        dropped = [blocker for blocker in blockers if blocker not in keep]
        for blocker in dropped:
            del declared[blocker]

        def name(identity: int) -> str:
            return f"{cards.get(identity, {}).get('name') or 'creature'} [{identity}]"

        why = (
            "the request flags blocking restrictions no rules text names"
            if cap == 1 and strict and max_blockers(attacker, cards) is None
            else f"can't be blocked by more than {cap} creature{'s' if cap != 1 else ''}"
        )
        notes.append(
            f"{name(attacker_id)} {why}: "
            f"keeping {', '.join(name(b) for b in keep)}, not blocking with {', '.join(name(b) for b in dropped)}"
        )
    return declared, notes


# The safe default searches every block assignment up to this many (about
# 1.2 us each: 4 attackers x 8 blockers, 390625, took 0.45 s), past the
# solver's 50000 default. 2026-10-19 07:34:45, 4 attackers x 7 blockers: the
# greedy fallback chumped Shark Shredder where the full search kills Dark Leo
# & Shredder, Biting-Palm Ninja and the Ninja token; it runs once per window.
SAFE_DEFAULT_BLOCK_OPTIONS = 400_000


def safe_default_blocks(state: dict, pending: dict | None = None) -> tuple[dict[int, int], str] | None:
    """A validated block declaration for a Declare Blockers request the planner could not answer.

    Returns (blocker id -> attacker id, reason). An empty mapping declares no
    blockers. Blocks come from the combat solver (survive lethal, then the
    best material exchange) minus wasteful chumps, legal against menace.
    Blockers the request already shows selected are choices like any other
    (``_legal_block_map``). None when the board cannot be checked (unknown
    life, attackers or power): no blind declaration then.
    """
    local = _local_player(state)
    if local is None:
        return None
    life = local.get("life_total")
    if not _is_int(life) or life <= 0:
        return None
    legal = _legal_block_map(state, pending)
    if legal is None:
        return None
    legal = {blocker: allowed for blocker, allowed in legal.items() if allowed}
    if not legal:
        return {}, "no creature can block any attacker"
    annotate_death_swings(state.get("battlefield"))
    cards = {card.get("instance_id"): card for card in state.get("battlefield") or []}
    attackers = _incoming_attackers(state, local.get("seat_id"), legal)
    if not attackers or not all(_known_body(card) for card in attackers):
        return None
    blockers = [cards[blocker] for blocker in legal if _known_body(cards.get(blocker))]
    factors = _damage_factors(state, attackers, local.get("seat_id"))
    unblocked = _damage_through(attackers, {}, cards, factors)
    if not blockers:
        if unblocked >= life:
            return None  # only unknown blockers could save us: leave it to a human
        return {}, f"no blocker with known power and toughness; {unblocked} damage at {life} life"
    # The solver counts printed power: x-times damage is lethal at 1/x of our life.
    factor = max(factors.values(), default=1)
    plan = optimal_blocks(
        attackers,
        blockers,
        math.ceil(life / factor),
        blocker_allowed_attackers=legal,
        max_options=SAFE_DEFAULT_BLOCK_OPTIONS,
        caller="safe_default_blocks",
        defender=loss_state(state),
        trick_exposure=combat_solver.attacking_trick_exposure(state),
    )
    assignments = dict(plan.assignments) if plan is not None else {}
    for blocker in wasteful_chump_blocks(state, assignments, pending):
        assignments.pop(blocker, None)
    assignments.update(
        walker_saving_blocks(
            attackers,
            blockers,
            assignments,
            legal,
            cards,
            local.get("seat_id"),
            own_commanders=set(local.get("commander_ids") or ()),
        )
    )
    # The greedy fallback (large boards) can put one blocker on a menace attacker.
    assignments = repair_menace_blocks(state, assignments, pending)[0]
    through = _damage_through(attackers, assignments, cards, factors)
    if not assignments:
        return {}, f"no blocks: {through} damage at {life} life"

    def label(identity: int) -> str:
        return cards[identity].get("name") or f"creature {identity}"

    blocks = ", ".join(f"{label(b)} blocks {label(a)}" for b, a in assignments.items())
    return assignments, f"{blocks}: {through} damage at {life} life (no-block {unblocked})"


# --- Free-block rule -------------------------------------------------------------
#
# 2026-10-19 T9 (match a74bbc90): a 1/1 Pest token and a 1/1 deathtouch Virulent
# Emissary attacked; Slickshot Show-Off 1/2 could block the Pest, kill it and
# survive, but the plan was "Preserve Slickshot as the sole wincon; absorb minor
# damage" and nothing blocked. The mirror of the free-attack rule: a block
# that kills its attacker while the blocker survives (combat solver, first
# strike and deathtouch included) is always declared.

# Combat math the solver does not model: triggers on being blocked.
_BLOCKED_PAYOFF = re.compile(
    r"becomes? blocked|blocks or becomes blocked|is blocked\b"
    r"|\b(?:bushido|rampage|flanking|afflict|provoke)\b"
)
# Their visible instant-speed ways to win the fight: a pump or protection
# ability on the battlefield (their hand is hidden, as for the free-attack rule).
_FIGHT_TRICK = re.compile(
    r"\bgets? \+(?:\d+|x)/\+(?:\d+|x)|\bgains? (?:first strike|double strike|deathtouch|indestructible)\b"
    r"|\bprevent all combat damage\b"
)


def _their_fight_tricks(state: dict, seat) -> list[dict]:
    """Their permanents with an affordable activated pump/protection ability."""
    player = next((p for p in state.get("players") or [] if p.get("seat_id") == seat), None)
    if player is None:
        return []
    mana = _untapped_mana(state, player)
    sources = []
    for card in state.get("battlefield") or []:
        if _controller(card) != seat:
            continue
        for cost, effect in _activated_abilities(card):
            if "t" in _mana_symbols(cost) and card.get("is_tapped"):
                continue
            if _FIGHT_TRICK.search(effect) and _mana_value(cost) <= mana:
                sources.append(card)
                break
    return sources


def free_blocks(state: dict, pending: dict | None = None) -> dict[int, tuple[int, str]]:
    """Blocks that kill an attacker for free, as blocker id -> (attacker id, reason).

    A free block is one legal blocker on one attacker (no menace) that kills
    it and survives, by the combat solver. Attackers with a trigger on being
    blocked, and every attacker while the attacking player has an affordable
    pump or protection ability on the battlefield, are left alone. Each
    attacker gets at most one free blocker, the most valuable attackers
    first, each taking the cheapest body that does the job.
    """
    local = _local_player(state)
    if local is None:
        return {}
    legal = _legal_block_map(state, pending)
    if not legal:
        return {}
    annotate_death_swings(state.get("battlefield"))
    cards = {card.get("instance_id"): card for card in state.get("battlefield") or []}
    attackers = _incoming_attackers(state, local.get("seat_id"), legal)
    if not attackers or not all(_known_body(card) for card in attackers):
        return {}
    tricky = {_controller(card) for card in attackers if _their_fight_tricks(state, _controller(card))}
    used: set[int] = set()
    found: dict[int, tuple[int, str]] = {}
    # A token that leaves at the next end step is worth nothing to kill (ledger #185): it goes last.
    for attacker in sorted(attackers, key=lambda card: -_material(card)):
        if (
            _has(attacker, "menace")
            or _controller(attacker) in tricky
            or _BLOCKED_PAYOFF.search(_rules_text(attacker))
        ):
            continue
        options = []
        for blocker_id, allowed in legal.items():
            blocker = cards.get(blocker_id)
            if blocker_id in used or attacker["instance_id"] not in allowed or not _known_body(blocker):
                continue
            if not _can_block(attacker, blocker):
                continue
            outcome = _resolve_attacker(attacker, [blocker])
            if not outcome.attacker_died or blocker in outcome.blockers_died:
                continue
            # Its death drains us (Vein Ripper, ledger #184): free only if the block saves more.
            prevented = _resolve_attacker(attacker, []).damage_through - outcome.damage_through
            if -swing_of(attacker)[1] > prevented:
                continue
            options.append((_material(blocker), -int(blocker["toughness"]), blocker_id, blocker))
        if not options:
            continue
        _cost, _toughness, blocker_id, blocker = min(options, key=lambda option: option[:3])
        used.add(blocker_id)
        leaves = f" ({attacker.get('token_creator') or 'its creator'} sacrifices it at end step anyway)"
        found[blocker_id] = (
            attacker["instance_id"],
            f"{blocker.get('name') or 'blocker'} {blocker['power']}/{blocker['toughness']} blocks "
            f"{attacker.get('name') or 'attacker'} {attacker['power']}/{attacker['toughness']}, "
            f"kills it and survives{leaves if dies_anyway(attacker) else ''}",
        )
    return found


# --- Live-stat / ability-loss valuation, hatebear preservation, indirect
# enchantment removal, evasive walker kills, direct-damage reach, and
# post-blockers patience ------------------------------------------------------

_TRANSFORM_SUBTYPES = frozenset(
    {
        "elk",
        "frog",
        "toy",
        "insect",
        "treefolk",
        "fish",
        "ape",
        "elephant",
        "legitimate businessperson",
    }
)
_LOSES_ALL_ABILITIES_RE = re.compile(r"\bloses all abilities\b", re.IGNORECASE)
_GLOBAL_LOSE_ABILITIES_RE = re.compile(
    r"(?:^|\n|\.\s*)(?:all\s+)?creatures\s+lose\s+all\s+abilities\b",
    re.IGNORECASE,
)
_ABILITY_TRIGGER_PREFIX_RE = re.compile(
    r"^\s*(?:when|whenever|at the beginning|if)\b",
    re.IGNORECASE,
)
_HATEBEAR_RE = re.compile(
    r"(?:each opponent|opponents|players) can't draw more than one card"
    r"|(?:noncreature )?spells (?:your opponents cast )?cost \{[^}]+\} more to cast"
    r"|(?:each player|opponents?) can't cast more than one spell"
    r"|opponents? can't search librar"
    r"|opponents? can't cast spells from anywhere other than"
    r"|activated abilities of artifacts can't be activated"
    r"|whenever an opponent draws a card,\s*(?:that player loses|they lose)",
    re.IGNORECASE,
)
_TARGET_ENGINE_RE = re.compile(
    r"whenever (?:this creature|a creature you control|you or a permanent you control) "
    r"becomes the target of a spell or ability",
    re.IGNORECASE,
)
_DRAW_ENGINE_RE = re.compile(
    r"whenever [^.\n]*?\b(?:you may )?draw a card\b"
    r"|whenever you discard (?:a|one or more) cards?,\s*exile the top card"
    r"|at the beginning of your upkeep,\s*(?:draw a card|reveal the top card)"
    r"|you may play lands from the top of your library",
    re.IGNORECASE,
)
_SCALING_THREAT_RE = re.compile(
    r"\blevel up\s*\{|:\s*put (?:a|an|one|\d+) \+1/\+1 counters? on (?:this creature|it|~)",
    re.IGNORECASE,
)
_EXALTED_RE = re.compile(r"\bexalted\b", re.IGNORECASE)
_EVASIVE_PROTECTIVE_KWS = ("flying", "menace", "indestructible", "hexproof", "protection")


def _live_pt(card: dict) -> tuple[int, int]:
    """Return live modified (power, toughness), falling back to current power/toughness."""
    raw_p = card.get("modified_power") if _is_int(card.get("modified_power")) else card.get("power")
    raw_t = (
        card.get("modified_toughness") if _is_int(card.get("modified_toughness")) else card.get("toughness")
    )
    power = int(raw_p) if _is_int(raw_p) else 0
    toughness = int(raw_t) if _is_int(raw_t) else 0
    return power, toughness


def _perm_self_stripped(perm: dict) -> bool:
    """True when ``perm`` itself directly lost all abilities (non-recursive)."""
    if perm.get("lost_all_abilities") or perm.get("abilities_removed"):
        return True
    removed = perm.get("removed_abilities")
    if removed:
        tokens = {str(item).strip().lower() for item in removed}
        if tokens & {"all", "all abilities", "*"}:
            return True
    return False


def _has_static_ability_loss_line(rules: str, pattern: re.Pattern[str]) -> bool:
    """True when ``pattern`` matches a standalone static ability line (not activated or triggered)."""
    for raw_line in rules.splitlines():
        line = raw_line.strip().strip('"“”')
        if not line or ":" in line or _ABILITY_TRIGGER_PREFIX_RE.match(line):
            continue
        if pattern.search(line):
            return True
    return False


def has_lost_all_abilities(card: dict, battlefield: list[dict] | None = None) -> bool:
    """True when live game state or an active battlefield effect stripped ``card``'s abilities."""
    if not isinstance(card, dict):
        return False
    if _perm_self_stripped(card):
        return True
    has_printed_text = bool((card.get("oracle_text") or "").strip())
    if (
        "ability_grp_ids" in card
        and not card.get("ability_grp_ids")
        and not card.get("granted_abilities")
        and not card.get("keywords")
        and not card.get("native_abilities_incomplete")
        and has_printed_text
    ):
        return True
    # Detect live subtype transformations (e.g. Elk/Frog/Toy overrides) when empty ability_grp_ids was omitted.
    raw_subtypes = [str(s).strip().lower() for s in (card.get("subtypes") or ()) if str(s).strip()]
    printed_type_line = str(card.get("type_line") or "").lower()
    if (
        raw_subtypes
        and all(sub in _TRANSFORM_SUBTYPES and sub not in printed_type_line for sub in raw_subtypes)
        and not card.get("keywords")
        and not card.get("ability_grp_ids")
        and not card.get("granted_abilities")
        and (
            card.get("modified_power") is not None
            or card.get("modified_toughness") is not None
            or bool(card.get("modified_types"))
            or bool(card.get("modified_name"))
        )
    ):
        return True
    if battlefield:
        host_id = card.get("instance_id")
        card_is_creature = is_creature_now(card)
        for perm in battlefield:
            if (
                not isinstance(perm, dict)
                or perm is card
                or perm.get("is_phased_out")
                or _perm_self_stripped(perm)
            ):
                continue
            rules = _rules_text(perm)
            if not rules:
                continue
            if card_is_creature and _has_static_ability_loss_line(rules, _GLOBAL_LOSE_ABILITIES_RE):
                return True
            att_id = perm.get("attached_to_id")
            if att_id is None:
                att_id = perm.get("parent_instance_id")
            if (
                host_id is not None
                and att_id == host_id
                and _has_static_ability_loss_line(rules, _LOSES_ALL_ABILITIES_RE)
            ):
                return True
    return False


def live_engine_roles(card: dict, battlefield: list[dict] | None = None) -> tuple[str, ...]:
    """Return active ongoing engine/hatebear roles from live rules text (empty if abilities stripped)."""
    if has_lost_all_abilities(card, battlefield):
        return ()
    text = _rules_text(card)
    roles: set[str] = set(combat_solver.combat_resource_roles(card))
    if _HATEBEAR_RE.search(text):
        roles.add("hatebear")
    if _TARGET_ENGINE_RE.search(text):
        roles.add("target_engine")
    if _DRAW_ENGINE_RE.search(text):
        roles.add("draw_engine")
    if _SCALING_THREAT_RE.search(text):
        roles.add("scaling_threat")
    return tuple(sorted(roles))


def _shield_counter_count(card: dict) -> int:
    counters = card.get("counters") or {}
    if not isinstance(counters, dict):
        return 0
    total = 0
    for key, val in counters.items():
        if isinstance(val, bool):
            continue
        if "shield" in str(key).lower():
            try:
                total += max(0, int(val))
            except (TypeError, ValueError):
                continue
    return total


def live_creature_value(card: dict, battlefield: list[dict] | None = None) -> int:
    """Evaluate a creature strictly by live modified stats and live abilities, never printed CMC."""
    if dies_anyway(card):
        return 0
    power, toughness = _live_pt(card)
    base = max(1, power + toughness) + 2
    if has_lost_all_abilities(card, battlefield):
        return base
    roles = set(live_engine_roles(card, battlefield))
    bonus = 0
    if "hatebear" in roles:
        bonus += 6
    if "target_engine" in roles:
        bonus += 7
    if "draw_engine" in roles:
        bonus += 5
    elif "card draw" in roles:
        bonus += 3
    if "scaling_threat" in roles:
        bonus += 4
        counters = card.get("counters") or {}
        if isinstance(counters, dict) and any(
            not isinstance(v, bool) and isinstance(v, (int, float)) and v > 0 for v in counters.values()
        ):
            bonus += 2
    if "mana production" in roles:
        bonus += 4
    if "mana scaling" in roles:
        bonus += 2
    if "token production" in roles:
        bonus += 3
    if "recursion" in roles:
        bonus += 3
    text = _rules_text(card)
    kws = " ".join(str(k).lower() for k in (card.get("keywords") or ()))
    if _EXALTED_RE.search(text) or "exalted" in kws:
        bonus += 2
    if any(_has(card, kw) for kw in _EVASIVE_PROTECTIVE_KWS):
        bonus += 2
    if _shield_counter_count(card) > 0:
        bonus += 2
    engine = int(round(float(card.get("_engine_value") or 0)))
    return base + bonus + max(0, engine)


def _live_material(
    card: dict,
    battlefield: list[dict] | None = None,
    *,
    evasive_clock: bool = False,
    is_ours: bool = False,
) -> int:
    """Combat material valuation that respects ability loss and protects live hatebears/engines."""
    if has_lost_all_abilities(card, battlefield):
        if dies_anyway(card):
            return 0
        power, toughness = _live_pt(card)
        return max(1, power + toughness) + 2
    base = _material(card)
    roles = set(live_engine_roles(card, battlefield))
    extra = 0
    if "hatebear" in roles:
        extra += 6
    if "target_engine" in roles:
        extra += 6
    if is_ours and evasive_clock and (roles & {"hatebear", "target_engine"}):
        extra += 4
    return base + extra


def rank_sacrifice_candidates(
    creatures: list[dict],
    battlefield: list[dict] | None = None,
) -> list[dict]:
    """Order creatures cheapest-to-sacrifice first using live modified stats and live abilities."""

    def _sort_key(card: dict) -> tuple[int, int, int, int]:
        val = live_creature_value(card, battlefield)
        is_non_token = (
            0 if card.get("is_token") or "token" in str(card.get("object_kind") or "").lower() else 1
        )
        power, toughness = _live_pt(card)
        iid = int(card.get("instance_id") or 0)
        return (val, is_non_token, power + toughness, iid)

    return sorted(creatures, key=_sort_key)


def _hatebear_unfavorable_trade_reason(
    attacker: dict,
    blockers: list[dict],
    battlefield: list[dict],
) -> str:
    """Return a hold reason when ground blockers kill a live hatebear/engine at a material loss."""
    atk_val = _live_material(attacker, battlefield, evasive_clock=True, is_ours=True)
    atk_name = str(attacker.get("name") or f"creature [{attacker.get('instance_id')}]")
    atk_p, atk_t = _live_pt(attacker)
    eligible = [b for b in blockers if _can_block(attacker, b)]
    for size in (1, 2):
        for group in combinations(eligible, size):
            grp = list(group)
            if not _group_can_block(attacker, grp):
                continue
            outcome = _resolve_attacker(attacker, grp)
            if not outcome.attacker_died or outcome.damage_through > 0:
                continue
            killed_val = sum(_live_material(b, battlefield) for b in outcome.blockers_died)
            if atk_val > killed_val:
                blk_desc = " and ".join(
                    f"{b.get('name') or 'a creature'} {b['power']}/{b['toughness']}" for b in grp
                )
                return (
                    f"{blk_desc} can block and kill live hatebear/engine {atk_name} {atk_p}/{atk_t} "
                    f"(losing {atk_val} live value for {killed_val}) while your evasive clock already "
                    "pressures safely: preserve the engine"
                )
    return ""


def combat_damage_trigger_advisories(
    state: dict,
    attacker_ids: list[int] | None = None,
) -> list[str]:
    """Return advisory notes for attackers that can kill a larger blocker via a combat-damage trigger."""
    local = _local_player(state)
    opponent = next((p for p in state.get("players") or [] if not p.get("is_local")), None)
    if local is None or opponent is None:
        return []
    battlefield = [c for c in (state.get("battlefield") or []) if isinstance(c, dict)]
    if not battlefield:
        return []
    enriched = with_attached_keywords(battlefield, battlefield)
    cards = {c.get("instance_id"): c for c in enriched if c.get("instance_id") is not None}
    if attacker_ids is None:
        attackers = able_attackers(state)
        attacker_ids = [c["instance_id"] for c in attackers if c.get("instance_id") is not None]
    blockers = _eligible_blockers(state, opponent.get("seat_id"))
    if not blockers:
        return []
    mana = _untapped_mana(state, local)
    advisories: list[str] = []
    seen: set[tuple[int | None, int | None]] = set()
    for iid in attacker_ids:
        attacker = cards.get(iid)
        if attacker is None or _controller(attacker) != local.get("seat_id"):
            continue
        for blocker in blockers:
            if not _can_block(attacker, blocker):
                continue
            kill: TriggerKillLine | None = combat_damage_trigger_kill(
                attacker, blocker, battlefield, available_mana=mana
            )
            if kill is None:
                continue
            key = (kill.attacker_id, kill.blocker_id)
            if key not in seen:
                seen.add(key)
                advisories.append(kill.advisory)
    return advisories


# --- Indirect enchantment removal & engine shielding (#22) -------------------

_SUSTAINING_ENCHANTMENT_RE = re.compile(
    r"when (?:this (?:enchantment|aura)|~|cardname|[^,.\n]+) leaves the battlefield,\s*"
    r"(?:that creature's controller sacrifices it|sacrifice (?:enchanted|that) creature)",
    re.IGNORECASE,
)
_EXILE_UNTIL_LEAVES_RE = re.compile(
    r"exile (?:up to one )?target [^.\n]*?\buntil\b[^.\n]*?\bleaves the battlefield\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class IndirectEnchantmentTarget:
    """An opposing enchantment whose removal kills a sustained creature or recovers an exiled permanent."""

    enchantment_id: int | None
    enchantment_name: str
    kind: str  # "kills_sustained_creature" | "recovers_exiled_permanent"
    linked_name: str
    linked_id: int | None
    effective_value: int
    advisory: str


def indirect_enchantment_targets(state: dict) -> list[IndirectEnchantmentTarget]:
    """Annotate opposing enchantments sustaining creatures (Necromancy/Animate Dead) or exiling ours (O-Rings)."""
    local = _local_player(state)
    if local is None:
        return []
    local_seat = local.get("seat_id")
    battlefield = [c for c in (state.get("battlefield") or []) if isinstance(c, dict)]
    by_id = {c.get("instance_id"): c for c in battlefield if c.get("instance_id") is not None}
    exile = [c for c in (state.get("exile") or []) if isinstance(c, dict)]
    found: list[IndirectEnchantmentTarget] = []

    for perm in battlefield:
        if perm.get("is_phased_out") or _controller(perm) == local_seat:
            continue
        if "enchantment" not in _types(perm) and "aura" not in _types(perm):
            continue
        rules = _rules_text(perm)
        if not rules:
            continue
        ename = str(perm.get("name") or f"enchantment [{perm.get('instance_id')}]")
        eid = perm.get("instance_id")

        # 1. Reanimation Aura sustaining an opposing creature (Necromancy / Animate Dead / Dance of the Dead).
        if _SUSTAINING_ENCHANTMENT_RE.search(rules):
            host_id = perm.get("attached_to_id")
            if host_id is None:
                host_id = perm.get("parent_instance_id")
            host = by_id.get(host_id) if host_id is not None else None
            if host is not None and _controller(host) != local_seat and is_creature_now(host):
                hname = str(host.get("name") or f"creature [{host_id}]")
                val = live_creature_value(host, battlefield)
                hp, ht = _live_pt(host)
                found.append(
                    IndirectEnchantmentTarget(
                        enchantment_id=eid,
                        enchantment_name=ename,
                        kind="kills_sustained_creature",
                        linked_name=hname,
                        linked_id=host_id,
                        effective_value=val,
                        advisory=(
                            f"Destroying {ename} forces opponent to sacrifice {hname} ({hp}/{ht}) "
                            f"— effective creature removal (value {val})."
                        ),
                    )
                )
                continue

        # 2. Oblivion-Ring / Leyline Binding / Ossification holding our exiled permanent.
        if _EXILE_UNTIL_LEAVES_RE.search(rules):
            linked_ids = set(perm.get("linked_exile_ids") or ())
            if perm.get("exiled_card_id") is not None:
                linked_ids.add(perm.get("exiled_card_id"))
            local_exile = [ex for ex in exile if ex.get("owner_seat_id") == local_seat]
            recovered: dict | None = None
            for ex in local_exile:
                if ex.get("exiled_by_id") == eid or ex.get("instance_id") in linked_ids:
                    recovered = ex
                    break
            if recovered is not None:
                rname = str(recovered.get("name") or f"card [{recovered.get('instance_id')}]")
                val = live_creature_value(recovered, battlefield) if is_creature_now(recovered) else 10
                found.append(
                    IndirectEnchantmentTarget(
                        enchantment_id=eid,
                        enchantment_name=ename,
                        kind="recovers_exiled_permanent",
                        linked_name=rname,
                        linked_id=recovered.get("instance_id"),
                        effective_value=val,
                        advisory=(
                            f"Destroying {ename} immediately returns your exiled {rname} "
                            f"to the battlefield (recovery value {val})."
                        ),
                    )
                )
            elif local_exile:
                found.append(
                    IndirectEnchantmentTarget(
                        enchantment_id=eid,
                        enchantment_name=ename,
                        kind="recovers_exiled_permanent",
                        linked_name="exiled permanent",
                        linked_id=None,
                        effective_value=9,
                        advisory=(f"Destroying {ename} recovers the permanent exiled under it."),
                    )
                )

    found.sort(key=lambda item: item.effective_value, reverse=True)
    return found


def protection_target_score(card: dict, battlefield: list[dict] | None = None) -> int:
    """Priority score for placing a protective counter (Shield/Hexproof) on our creature."""
    if has_lost_all_abilities(card, battlefield):
        power, toughness = _live_pt(card)
        return max(1, power + toughness)
    power, toughness = _live_pt(card)
    score = max(1, power + toughness) + 2
    roles = set(live_engine_roles(card, battlefield))
    if "target_engine" in roles:
        score += 16
    if "hatebear" in roles:
        score += 16
    if "draw_engine" in roles:
        score += 10
    if "scaling_threat" in roles:
        score += 8
    if roles & {"mana production", "token production", "recursion"}:
        score += 6
    if _has(card, "flying") or _has(card, "menace"):
        score += 2
    # Avoid stacking redundant protection when another unshielded engine needs it.
    if _shield_counter_count(card) > 0 or _has(card, "indestructible") or _has(card, "hexproof"):
        score -= 6
    return score


def best_shield_target(state: dict, candidates: list[dict] | None = None) -> dict | None:
    """Return our highest-priority creature for a Shield or protective counter (engines > beatsticks)."""
    local = _local_player(state)
    if local is None:
        return None
    local_seat = local.get("seat_id")
    battlefield = [c for c in (state.get("battlefield") or []) if isinstance(c, dict)]
    pool = (
        list(candidates)
        if candidates is not None
        else [
            c
            for c in battlefield
            if _controller(c) == local_seat and is_creature_now(c) and not c.get("is_phased_out")
        ]
    )
    if not pool:
        return None
    return max(
        pool,
        key=lambda c: (
            protection_target_score(c, battlefield),
            live_creature_value(c, battlefield),
            -int(c.get("instance_id") or 0),
        ),
    )


# --- On-board evasive planeswalker kills (#36) -------------------------------

_EVASION_CHECK_KWS = ("flying", "shadow", "horsemanship")


@dataclass(frozen=True)
class EvasiveWalkerKill:
    """An on-board evasive creature that cleanly kills an opposing planeswalker unblocked."""

    attacker_id: int | None
    attacker_name: str
    walker_id: int | None
    walker_name: str
    walker_loyalty: int
    attacker_damage: int
    kills_even_after_plus_one: bool
    advisory: str


def evasive_planeswalker_kills(state: dict) -> list[EvasiveWalkerKill]:
    """Identify opposing planeswalkers that an on-board evasive creature already cleanly kills."""
    local = _local_player(state)
    opponent = next((p for p in state.get("players") or [] if not p.get("is_local")), None)
    if local is None or opponent is None:
        return []
    local_seat, opp_seat = local.get("seat_id"), opponent.get("seat_id")
    battlefield = [c for c in (state.get("battlefield") or []) if isinstance(c, dict)]
    if not battlefield:
        return []
    annotate_cant_be_blocked(battlefield)
    enriched = with_attached_keywords(battlefield, battlefield)
    limits = attached_combat_limits(battlefield)

    opp_walkers = [
        c
        for c in enriched
        if _controller(c) == opp_seat
        and not c.get("is_phased_out")
        and "planeswalker" in _types(c)
        and (loyalty(c) or 0) > 0
    ]
    if not opp_walkers:
        return []

    opp_creatures = [
        c
        for c in enriched
        if _controller(c) == opp_seat
        and not c.get("is_phased_out")
        and is_creature_now(c)
        and not limits.get(c.get("instance_id"), (False, False))[1]
        and not _CANT_BLOCK.search(_rules_text(c))
    ]

    found: list[EvasiveWalkerKill] = []
    for card in enriched:
        if _controller(card) != local_seat or not is_creature_now(card) or card.get("is_phased_out"):
            continue
        if limits.get(card.get("instance_id"), (False, False))[0]:
            continue
        rules = _rules_text(card)
        if _DEFENDER.search(rules) or _CANT_ATTACK_TEXT.search(rules) or _has(card, "defender"):
            continue
        power, _toughness = _live_pt(card)
        if power <= 0:
            continue
        has_evasion = (
            bool(card.get("cant_be_blocked"))
            or any(_has(card, kw) for kw in _EVASION_CHECK_KWS)
            or bool(_UNBLOCKABLE_TEXT.search(rules))
        )
        if not has_evasion:
            continue
        # Must remain unblockable by ALL opposing creatures on board (even once they untap next turn).
        if any(_can_block(card, blocker) for blocker in opp_creatures):
            continue
        dmg = power * (2 if _has(card, "double strike") else 1)
        aname = str(card.get("name") or f"creature [{card.get('instance_id')}]")
        ap, at = _live_pt(card)
        for walker in opp_walkers:
            loy = loyalty(walker)
            if loy is None or loy <= 0 or dmg < loy:
                continue
            wname = str(walker.get("name") or f"planeswalker [{walker.get('instance_id')}]")
            after_plus = dmg >= loy + 1
            advisory = (
                f"{aname} ({ap}/{at}) cleanly kills {wname} (loyalty {loy}) unblocked"
                + (" even after a +1 activation" if after_plus else "")
                + f" — prefer splitting removal onto opposing blockers or pumped tokens rather than spending removal on {wname}."
            )
            found.append(
                EvasiveWalkerKill(
                    attacker_id=card.get("instance_id"),
                    attacker_name=aname,
                    walker_id=walker.get("instance_id"),
                    walker_name=wname,
                    walker_loyalty=loy,
                    attacker_damage=dmg,
                    kills_even_after_plus_one=after_plus,
                    advisory=advisory,
                )
            )
    return found


def evasive_walker_kill_advisories(state: dict) -> list[str]:
    """Return human-readable advisories for on-board evasive planeswalker kills."""
    return [item.advisory for item in evasive_planeswalker_kills(state)]


# --- Unblockable direct-damage / fling reach & modal lifegain (#18) ----------

_BROADSIDE_FLING_RE = re.compile(
    r"sacrifice (?:another )?(?P<kind>creature or artifact|artifact or creature|creature|permanent)\s*:"
    r"[^.\n]*?deals? damage equal to (?P<base>\d+) plus [^.\n]*?mana value to "
    r"(?:any target|target player|target opponent|each opponent)",
    re.IGNORECASE,
)
_POWER_FLING_RE = re.compile(
    r"sacrifice (?:a|an|another) creature\s*:[^.\n]*?deals? damage equal to [^.\n]*?power to "
    r"(?:any target|target player|target opponent|each opponent)",
    re.IGNORECASE,
)
_SAC_PING_RE = re.compile(
    r"(?P<cost>[^:\n]*sacrifice (?:a|an|another) (?:creature|permanent|artifact)[^:\n]*):\s*"
    r"[^.\n]*?deals? (?P<dmg>\d+) damage to (?:any target|target player|target opponent|each opponent)",
    re.IGNORECASE,
)
_MAYHEM_SAC_TRIGGER_RE = re.compile(
    r"whenever (?:a player|you) sacrifices? a permanent,\s*[^.\n]*?deals? (?P<dmg>\d+) damage to "
    r"(?:any target|target player|target opponent|each opponent)",
    re.IGNORECASE,
)
_DIRECT_BURN_ABILITY_RE = re.compile(
    r"deals? (?P<dmg>\d+) damage to (?:any target|target player|target opponent|each opponent)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class DirectDamageReach:
    """Estimated unblockable direct-damage / fling reach threatening our life total."""

    board_reach: int
    red_mana_reach: int
    total_reach: int
    sources: tuple[str, ...]
    elevate_lifegain: bool
    advisory: str


def _card_mana_value(card: dict) -> int:
    for key in ("cmc", "mana_value"):
        val = card.get(key)
        if _is_int(val) and int(val) >= 0:
            return int(val)
        if isinstance(val, float) and val >= 0:
            return int(val)
    return _mana_value(str(card.get("mana_cost") or ""))


def _produces_red_mana(card: dict) -> bool:
    if "R" in {str(c).upper() for c in (card.get("produced_mana") or ())}:
        return True
    tl = _types(card)
    subtypes = " ".join(str(s) for s in (card.get("subtypes") or ())).lower()
    if "land" in tl and ("mountain" in tl or "mountain" in subtypes):
        return True
    rules = _rules_text(card)
    for clause in re.findall(r"\badd\b[^.\n]*", rules):
        if (
            "{r}" in clause
            or "{or}" in clause
            or "any color" in clause
            or "any one color" in clause
            or "chosen color" in clause
        ):
            return True
    return False


def _opponent_hand_count(state: dict, opponent: dict) -> int | None:
    for container in (opponent, state, state.get("zones") or {}):
        if not isinstance(container, dict):
            continue
        for key in ("hand_count", "opponent_hand_count", "opp_hand_count"):
            val = container.get(key)
            if _is_int(val):
                return int(val)
    return None


def visible_direct_damage_reach(
    state: dict,
    *,
    local_life: int | None = None,
) -> DirectDamageReach:
    """Estimate visible unblockable direct-damage/fling reach and whether to elevate lifegain modes."""
    local = _local_player(state)
    opponent = next((p for p in state.get("players") or [] if not p.get("is_local")), None)
    if local is None or opponent is None:
        return DirectDamageReach(0, 0, 0, (), False, "")
    life = int(local_life) if _is_int(local_life) else int(local.get("life_total", 20))
    local_seat, opp_seat = local.get("seat_id"), opponent.get("seat_id")
    battlefield = [c for c in (state.get("battlefield") or []) if isinstance(c, dict)]

    from arenamcp.line_search_moves import life_gain_prevented

    gain_prevented = life_gain_prevented(battlefield, local_seat, opp_seat)

    opp_perms = [c for c in battlefield if _controller(c) == opp_seat and not c.get("is_phased_out")]
    opp_creatures = [c for c in opp_perms if is_creature_now(c)]
    opp_mana_sources = sum(
        1
        for c in opp_perms
        if "land" in _types(c) or bool(re.search(r"\badd\b[^.]*?(?:\{|\bmana\b)", _rules_text(c)))
    )

    board_reach = 0
    sources: list[str] = []
    sac_fodder_count = sum(
        1
        for c in opp_perms
        if any(tok in _types(c) for tok in ("treasure", "clue", "food"))
        or ("land" in _types(c) and re.search(r"sacrifice [^:]*: search your library", _rules_text(c)))
    )

    for perm in opp_perms:
        if has_lost_all_abilities(perm, battlefield):
            continue
        rules = _rules_text(perm)
        if not rules:
            continue
        pname = str(perm.get("name") or f"permanent [{perm.get('instance_id')}]")
        matched_special = False

        # 1. Broadside Bombardiers-class: sacrifice creature/artifact -> 2 + sacrificed mana value.
        bm = _BROADSIDE_FLING_RE.search(rules)
        if bm:
            matched_special = True
            kind = bm.group("kind").lower()
            base_dmg = int(bm.group("base"))
            fodder = [
                other
                for other in opp_perms
                if other is not perm
                and (
                    ("creature" in kind and is_creature_now(other))
                    or ("artifact" in kind and "artifact" in _types(other))
                    or kind == "permanent"
                )
            ]
            if fodder:
                max_mv = max(_card_mana_value(other) for other in fodder)
                dmg = base_dmg + max_mv
                board_reach += dmg
                sources.append(f"{pname} (up to {dmg} unblockable fling dmg)")

        # 2. Power-based Fling outlet on board.
        if not matched_special and _POWER_FLING_RE.search(rules):
            matched_special = True
            fodder = [other for other in opp_creatures if other is not perm]
            if fodder:
                max_p = max(max(0, _live_pt(other)[0]) for other in fodder)
                if max_p > 0:
                    board_reach += max_p
                    sources.append(f"{pname} (up to {max_p} sac-power dmg)")

        # 3. Goblin Bombardment-class repeatable creature sacrifice ping.
        if not matched_special:
            sm = _SAC_PING_RE.search(rules)
            if sm:
                matched_special = True
                per_sac = int(sm.group("dmg"))
                cost_part = sm.group("cost")
                cost_mana = _mana_value(cost_part)
                needs_tap = "t" in _mana_symbols(cost_part)
                if needs_tap:
                    uses = 1 if opp_creatures and cost_mana <= opp_mana_sources else 0
                elif cost_mana > 0:
                    uses = min(len(opp_creatures), opp_mana_sources // cost_mana)
                else:
                    uses = len(opp_creatures)
                dmg = per_sac * uses
                if dmg > 0:
                    board_reach += dmg
                    sources.append(f"{pname} ({dmg} dmg across {uses} sac(s))")

        # 4. Mayhem Devil-class sacrifice trigger.
        mm = _MAYHEM_SAC_TRIGGER_RE.search(rules)
        if mm:
            matched_special = True
            per_sac = int(mm.group("dmg"))
            trigger_uses = max(1, sac_fodder_count) if (sac_fodder_count > 0 or board_reach > 0) else 0
            if trigger_uses > 0:
                dmg = per_sac * trigger_uses
                board_reach += dmg
                sources.append(f"{pname} ({dmg} sacrifice-trigger dmg)")

        # 5. Direct activated pinger / burn ability on board.
        if not matched_special:
            for cost, effect in _activated_abilities(perm):
                dm = _DIRECT_BURN_ABILITY_RE.search(effect)
                if not dm:
                    continue
                cost_mana = _mana_value(cost)
                if cost_mana > opp_mana_sources:
                    continue
                dmg = int(dm.group("dmg"))
                if dmg > 0:
                    board_reach += dmg
                    sources.append(f"{pname} ({dmg} activated direct dmg)")
                    break

    # 6. Open Red mana burn reach when opponent holds cards in hand.
    # On our own turn, opponent's tapped Red lands/mana rocks will untap on their upcoming turn.
    opp_hand = _opponent_hand_count(state, opponent)
    red_mana_reach = 0
    if opp_hand is None or opp_hand > 0:
        turn = state.get("turn") or {}
        is_our_turn = turn.get("active_player") == local_seat

        def _untaps_next_turn(perm: dict) -> bool:
            if perm.get("doesnt_untap"):
                return False
            counters = perm.get("counters") or {}
            if isinstance(counters, dict) and any(
                "stun" in str(k).lower() and not isinstance(v, bool) and isinstance(v, (int, float)) and v > 0
                for k, v in counters.items()
            ):
                return False
            if re.search(
                r"doesn't untap during (?:your|its controller's) (?:next )?untap step", _rules_text(perm)
            ):
                return False
            tl = _types(perm)
            return "land" in tl or "artifact" in tl

        untapped_red = sum(
            1
            for c in opp_perms
            if _produces_red_mana(c) and (not c.get("is_tapped") or (is_our_turn and _untaps_next_turn(c)))
        )
        pool = opponent.get("mana_pool") or {}
        if isinstance(pool, dict) and int(pool.get("R") or 0) > 0:
            untapped_red += int(pool.get("R") or 0)
        if untapped_red >= 2 and opp_mana_sources >= 3:
            red_mana_reach = 4
            sources.append("open Red mana (up to 4 burn reach)")
        elif untapped_red >= 1:
            red_mana_reach = 3
            sources.append("open Red mana (up to 3 burn reach)")

    total_reach = board_reach + red_mana_reach
    elevate = (not gain_prevented) and total_reach > 0 and life <= total_reach + 2
    advisory = ""
    if elevate:
        src_str = "; ".join(sources)
        advisory = (
            f"MODAL LIFEGAIN PRIORITY: At {life} life vs {total_reach} visible unblockable reach "
            f"({src_str}), life <= reach + 2 ({total_reach + 2}) — prioritize lifegain modes "
            "(e.g. +5 life / Jitte life mode) over pure board expansion."
        )
    return DirectDamageReach(
        board_reach=board_reach,
        red_mana_reach=red_mana_reach,
        total_reach=total_reach,
        sources=tuple(sources),
        elevate_lifegain=elevate,
        advisory=advisory,
    )


# --- Post-blockers patience on free instant debuffs/pingers (#11) ------------

_PRE_COMBAT_KILL_URGENT_RE = re.compile(
    r"at the beginning of combat"
    r"|whenever [^.\n]*?\battacks?\b"
    r"|\b(?:exalted|battle cry|mentor|training|mobilize)\b",
    re.IGNORECASE,
)
_FREE_SHRINK_RE = re.compile(r"target (?:[a-z]+ )*?creature gets? [\-−](\d+)/[\-−](\d+)", re.IGNORECASE)
_FREE_PING_RE = re.compile(
    r"deals? (\d+) damage to (?:any target|target (?:[a-z]+ )*?creature)", re.IGNORECASE
)
_REMOVE_COUNTER_COST_RE = re.compile(
    r"remove (?P<n>a|an|one|two|three|\d+) (?P<kind>[a-z0-9+/\- ]+?) counters? from ",
    re.IGNORECASE,
)


def _free_instant_debuff_or_ping(card: dict, battlefield: list[dict]) -> tuple[int, int]:
    """Return ``(max_free_shrink, max_free_ping)`` available right now at 0 mana on ``card``."""
    if has_lost_all_abilities(card, battlefield) or card.get("is_phased_out"):
        return 0, 0
    raw = re.sub(r"<[^>]*>", "", str(card.get("oracle_text") or "")).replace("’", "'").replace("−", "-")
    if not raw.strip():
        return 0, 0
    # Group modal bullets with their activation header.
    blocks: list[str] = []
    for line in raw.splitlines():
        s = line.strip()
        if not s:
            continue
        if blocks and (s.startswith(("•", "-", "*")) or blocks[-1].rstrip().endswith(("—", "-"))):
            blocks[-1] = f"{blocks[-1]}\n{s}"
        else:
            blocks.append(s)
    max_shrink = 0
    max_ping = 0
    for block in blocks:
        header = block.splitlines()[0].lower()
        if ":" not in header or re.match(r"(?:when|whenever|at the beginning|if|as long as)\b", header):
            continue
        cost_part, effect_part = block.lower().split(":", 1)
        if re.match(r"\s*[+\-−–]?\s*(?:\d+|x)\s*$", cost_part):
            continue  # loyalty ability
        if "activate only as a sorcery" in effect_part:
            continue
        if _mana_value(cost_part) > 0:
            continue
        if "t" in _mana_symbols(cost_part):
            if card.get("is_tapped"):
                continue
            if is_creature_now(card) and card.get("summoning_sickness") and not _has(card, "haste"):
                continue
        shrink_vals = [int(m.group(2)) for m in _FREE_SHRINK_RE.finditer(effect_part)]
        ping_vals = [int(m.group(1)) for m in _FREE_PING_RE.finditer(effect_part)]
        per_shrink = max(shrink_vals, default=0)
        per_ping = max(ping_vals, default=0)
        if per_shrink <= 0 and per_ping <= 0:
            continue
        # If activation consumes counters, check live counter count on the permanent.
        rem = _REMOVE_COUNTER_COST_RE.search(cost_part)
        if rem:
            need_word = rem.group("n").strip().lower()
            need = int(need_word) if need_word.isdigit() else _COUNT_WORDS.get(need_word, 1)
            kind = rem.group("kind").strip().lower()
            counters = card.get("counters") or {}
            have = 0
            if isinstance(counters, dict):
                for ck, cv in counters.items():
                    if isinstance(cv, bool):
                        continue
                    ck_norm = str(ck).lower().removeprefix("countertype_")
                    if ck_norm == kind or ck_norm.endswith(kind) or kind in ck_norm:
                        try:
                            have += max(0, int(cv))
                        except (TypeError, ValueError):
                            continue
            uses = have // max(1, need)
            if uses <= 0:
                continue
        else:
            uses = 1
        max_shrink += per_shrink * uses
        max_ping += per_ping * uses
    return max_shrink, max_ping


def post_blockers_debuff_patience_advisory(state: dict) -> str:
    """Advise holding free instant-speed -1/-1 or ping abilities until after Declare Blockers.

    Applies during Opponent's Main 1, Begin Combat, or Declare Attackers (before blockers are
    declared) when holding a free instant debuff/ping (e.g. Umezawa's Jitte counters, pingers)
    and no pre-combat kill is required to stop an attack/begin-combat trigger.
    """
    local = _local_player(state)
    opponent = next((p for p in state.get("players") or [] if not p.get("is_local")), None)
    if local is None or opponent is None:
        return ""
    local_seat, opp_seat = local.get("seat_id"), opponent.get("seat_id")
    turn = state.get("turn") or {}
    if turn.get("active_player") == local_seat:
        return ""

    from arenamcp.board_model import canonical_phase_step

    phase, step = canonical_phase_step(turn)
    pre_blockers = phase == "Phase_Main1" or step in ("Step_BeginCombat", "Step_DeclareAttack")
    if not pre_blockers:
        return ""
    battlefield = [c for c in (state.get("battlefield") or []) if isinstance(c, dict)]
    if any(c.get("is_blocking") for c in battlefield):
        return ""

    sources: list[str] = []
    total_shrink = 0
    total_ping = 0
    for card in battlefield:
        if _controller(card) != local_seat:
            continue
        sh, pg = _free_instant_debuff_or_ping(card, battlefield)
        if sh > 0 or pg > 0:
            total_shrink += sh
            total_ping += pg
            sources.append(str(card.get("name") or f"permanent [{card.get('instance_id')}]"))
    if not sources:
        return ""

    # Check if an opposing creature requires an immediate pre-combat kill (e.g. attack/begin-combat trigger).
    for enemy in battlefield:
        if _controller(enemy) != opp_seat or not is_creature_now(enemy) or enemy.get("is_phased_out"):
            continue
        _ep, et = _live_pt(enemy)
        if et <= 0:
            continue
        marked = int(enemy.get("damage") or 0) if _is_int(enemy.get("damage")) else 0
        eff_t = et - total_shrink
        can_kill = eff_t <= 0 or (not _has(enemy, "indestructible") and marked + total_ping >= eff_t)
        if not can_kill:
            continue
        erules = _rules_text(enemy)
        if _PRE_COMBAT_KILL_URGENT_RE.search(erules):
            return ""

    src_list = ", ".join(dict.fromkeys(sources))
    return (
        f"POST-BLOCKERS PATIENCE ({src_list}): No pre-combat kill is required during Opponent's "
        "Main 1 / Begin Combat / Declare Attackers — hold free instant-speed -1/-1 or ping "
        "activations until after Declare Blockers so you preserve information and pair debuffs "
        "with combat blocks."
    )


# --- Structured combat candidate consequence contract ----------------------

INCOMPLETE_MECHANICAL_COVERAGE = "INCOMPLETE_MECHANICAL_COVERAGE"
PROOF_LEVEL_VERIFIED = "VERIFIED"
PROOF_LEVEL_CONDITIONAL = "CONDITIONAL"
PROOF_LEVEL_ADVISORY = "ADVISORY"
PROOF_LEVEL_ABSTAIN = "ABSTAIN"

_UNMODELLED_LOCAL_COMBAT_RE = re.compile(
    r"\b(?:banding|bushido\s+\d+|flanking|rampage\s+\d+|provoke|dethrone|melee|"
    r"annihilator\s+\d+|afflict\s+\d+|enlist|training|mentor|battle cry|ninjutsu)\b"
    r"|\bassigns? combat damage equal to its toughness\b",
    re.IGNORECASE,
)
_UNMODELLED_GLOBAL_COMBAT_RE = re.compile(
    r"\bprevent (?:all|the next \d+) combat damage\b"
    r"|\bdouble that damage\b"
    r"|\bcombat damage\b[^.\n]{0,60}\b(?:instead|doubled|tripled|prevented)\b"
    r"|\bif a source\b[^.\n]{0,45}\bwould deal combat damage\b[^.\n]{0,45}\binstead\b"
    r"|\beach creature assigns combat damage equal to its toughness\b",
    re.IGNORECASE,
)
_DAMAGE_PREVENTION_OR_MOD_RE = re.compile(
    r"\bprevent (?:all|the next \d+) combat damage\b"
    r"|\bdouble that damage\b"
    r"|\bcombat damage\b[^.\n]{0,60}\b(?:instead|doubled|tripled|prevented)\b"
    r"|\bif a source\b[^.\n]{0,45}\bwould deal combat damage\b[^.\n]{0,45}\binstead\b",
    re.IGNORECASE,
)
_CANDIDATE_ATTACK_TRIGGER_RE = re.compile(
    r"\bwhenever\b[^.\n]{0,50}\battacks?\b|\bwhenever you attack\b"
    r"|\b(?:exalted|mobilize\s+(?:\d+|x)|myriad|boast|battalion|raid|firebending\s+\d+)\b",
    re.IGNORECASE,
)
_CANDIDATE_DEATH_TRIGGER_RE = re.compile(
    r"\bwhen(?:ever)?\b[^.\n]{0,40}\bdies\b",
    re.IGNORECASE,
)


def _battlefield_provenance_status(state: dict) -> tuple[bool, tuple[str, ...]]:
    """Inspect published GameState provenance for battlefield completeness.

    Preserves compatibility for minimal unit-test snapshots that omit
    ``zone_evidence`` / ``state_provenance`` metadata completely, respects
    authoritative per-zone ``battlefield`` completeness (so library-only
    summaries or refreshed battlefield diffs that explicitly confirm
    ``battlefield_complete=True`` remain ``VERIFIED``), and downgrades any
    snapshot whose battlefield completeness is ``False``, unobserved, or
    summarized without explicit battlefield completeness.
    """
    if not isinstance(state, dict):
        return False, ("invalid_state",)
    reasons: list[str] = []
    ze = state.get("zone_evidence") if isinstance(state.get("zone_evidence"), dict) else None
    bf_ev = (
        ze.get("battlefield") if isinstance(ze, dict) and isinstance(ze.get("battlefield"), dict) else None
    )
    prov = state.get("state_provenance") if isinstance(state.get("state_provenance"), dict) else None

    explicit_bf_complete: bool | None = None
    if bf_ev is not None:
        if bf_ev.get("complete") is False:
            explicit_bf_complete = False
            reasons.append("battlefield_zone_evidence_incomplete")
        elif bf_ev.get("source") == "unobserved" and bf_ev.get("complete") is not True:
            explicit_bf_complete = False
            reasons.append("battlefield_zone_unobserved")
        elif bf_ev.get("complete") is True:
            explicit_bf_complete = True
    if prov is not None:
        if prov.get("battlefield_complete") is False:
            explicit_bf_complete = False
            reasons.append("state_provenance_battlefield_incomplete")
        elif prov.get("battlefield_complete") is True and explicit_bf_complete is None:
            explicit_bf_complete = True
    if state.get("battlefield_complete") is False:
        explicit_bf_complete = False
        reasons.append("battlefield_complete_false")
    elif state.get("battlefield_complete") is True and explicit_bf_complete is None:
        explicit_bf_complete = True

    if explicit_bf_complete is not True:
        summarized_gsid = state.get("_log_summarized_at_gsid")
        if (prov is not None and prov.get("summarized_active") is True) or (
            isinstance(summarized_gsid, int)
            and not isinstance(summarized_gsid, bool)
            and summarized_gsid >= 0
        ):
            reasons.append("gre_log_summarized_battlefield")

    deduped = tuple(dict.fromkeys(reasons))
    return (not deduped), deduped


@dataclass(frozen=True)
class CombatProofScope:
    """Bounded proof scope for deterministic visible-board combat verification."""

    visible_board_complete: bool
    hidden_interaction_modeled: bool = False
    unsupported_effects: tuple[str, ...] = ()
    authority_level: str = PROOF_LEVEL_VERIFIED
    abstention_reasons: tuple[str, ...] = ()
    preconditions: tuple[tuple[str, bool], ...] = ()

    @property
    def complete(self) -> bool:
        return (
            self.visible_board_complete
            and not self.unsupported_effects
            and self.authority_level == PROOF_LEVEL_VERIFIED
        )

    @property
    def allows_mandatory_override(self) -> bool:
        return self.complete

    def preconditions_dict(self) -> dict[str, bool]:
        return dict(self.preconditions)

    def to_telemetry(self) -> dict[str, Any]:
        return {
            "authority_level": self.authority_level,
            "visible_board_complete": self.visible_board_complete,
            "complete": self.complete,
            "allows_mandatory_override": self.allows_mandatory_override,
            "hidden_interaction_modeled": self.hidden_interaction_modeled,
            "unsupported_effects": list(self.unsupported_effects),
            "abstention_reasons": list(self.abstention_reasons),
            "preconditions": self.preconditions_dict(),
        }


@dataclass(frozen=True)
class AttackCandidateConsequence:
    """Verified visible-board consequence summary for an attack candidate."""

    attacker_ids: tuple[int, ...]
    attacker_names: tuple[str, ...]
    min_damage_visible_board: int
    max_damage_visible_board: int
    opponent_can_block: bool
    attacker_dies_on_best_block: bool
    opponent_blocker_survives: bool
    best_blockers: tuple[str, ...]
    relevant_attack_triggers: tuple[str, ...]
    relevant_death_triggers: tuple[str, ...]
    is_strictly_dominated: bool
    domination_reason: str
    verified_lethal_visible_board: bool
    proof_scope: CombatProofScope


@dataclass(frozen=True)
class BlockCandidateConsequence:
    """Verified visible-board consequence summary for a defending block plan."""

    assignments: dict[int, int]
    damage_through: int
    net_life_lost: int
    defending_player_dies: bool
    attackers_killed: tuple[str, ...]
    blockers_lost: tuple[str, ...]
    is_strictly_dominated: bool
    domination_reason: str
    survival_assignments: dict[int, int]
    survival_explanation: str
    proof_scope: CombatProofScope
    survival_net_life_lost: int | None = None


def combat_proof_scope(
    state: dict,
    attackers: list[dict],
    blockers: list[dict],
    *,
    legal_recipients_verified: bool = True,
    attack_costs_payable: bool = True,
    opponent_search_exhaustive: bool = True,
) -> CombatProofScope:
    """Verify whether visible-board combat resolution satisfies all proof preconditions.

    Enforces provenance-aware battlefield completeness plus explicit preconditions
    (attacker identities, blocker eligibility, continuous effects, damage/prevention
    mechanics, legal recipients, attack costs, and exhaustive opponent search),
    downgrading ``VERIFIED -> CONDITIONAL -> ADVISORY -> ABSTAIN`` on any gap.
    """
    unsupported: list[str] = []
    abstention: list[str] = []

    battlefield_complete, prov_reasons = _battlefield_provenance_status(state)
    if not battlefield_complete:
        unsupported.extend(prov_reasons)
        abstention.extend(prov_reasons)

    attacker_identities_complete = True
    blocker_eligibility_complete = True
    continuous_effects_covered = True
    damage_prevention_covered = True

    for card in attackers:
        if not isinstance(card, dict):
            attacker_identities_complete = False
            abstention.append("invalid_attacker_object")
            continue
        name = str(card.get("name") or f"[{card.get('instance_id')}]")
        if card.get("instance_id") is None:
            attacker_identities_complete = False
            unsupported.append(f"missing_attacker_id:{name}")
            abstention.append(f"missing_attacker_id:{name}")
        if not _is_int(card.get("power")) or not _is_int(card.get("toughness")):
            attacker_identities_complete = False
            unsupported.append(f"unknown_stats:{name}")
            abstention.append(f"unknown_stats:{name}")
        rules = _rules_text(card)
        if rules:
            if _UNMODELLED_LOCAL_COMBAT_RE.search(rules):
                continuous_effects_covered = False
                unsupported.append(f"unmodelled_combat:{name}")
                abstention.append(f"unmodelled_combat:{name}")
            if _DAMAGE_PREVENTION_OR_MOD_RE.search(rules):
                damage_prevention_covered = False
                unsupported.append(f"unmodelled_damage_effect:{name}")
                abstention.append(f"unmodelled_damage_effect:{name}")
            elif _UNMODELLED_GLOBAL_COMBAT_RE.search(rules):
                continuous_effects_covered = False
                unsupported.append(f"unmodelled_combat:{name}")
                abstention.append(f"unmodelled_combat:{name}")

    for card in blockers:
        if not isinstance(card, dict):
            blocker_eligibility_complete = False
            abstention.append("invalid_blocker_object")
            continue
        name = str(card.get("name") or f"[{card.get('instance_id')}]")
        if card.get("instance_id") is None:
            blocker_eligibility_complete = False
            unsupported.append(f"missing_blocker_id:{name}")
            abstention.append(f"missing_blocker_id:{name}")
        if not _is_int(card.get("power")) or not _is_int(card.get("toughness")):
            blocker_eligibility_complete = False
            unsupported.append(f"unknown_stats:{name}")
            abstention.append(f"unknown_stats:{name}")
        rules = _rules_text(card)
        if rules:
            if _UNMODELLED_LOCAL_COMBAT_RE.search(rules):
                continuous_effects_covered = False
                unsupported.append(f"unmodelled_combat:{name}")
                abstention.append(f"unmodelled_combat:{name}")
            if _DAMAGE_PREVENTION_OR_MOD_RE.search(rules):
                damage_prevention_covered = False
                unsupported.append(f"unmodelled_damage_effect:{name}")
                abstention.append(f"unmodelled_damage_effect:{name}")
            elif _UNMODELLED_GLOBAL_COMBAT_RE.search(rules):
                continuous_effects_covered = False
                unsupported.append(f"unmodelled_combat:{name}")
                abstention.append(f"unmodelled_combat:{name}")

    combatant_ids = {
        card.get("instance_id")
        for card in (*attackers, *blockers)
        if isinstance(card, dict) and card.get("instance_id") is not None
    }
    attacker_seats = {_controller(c) for c in attackers if isinstance(c, dict) and _controller(c) is not None}
    for card in state.get("battlefield") or []:
        if not isinstance(card, dict) or card.get("is_phased_out"):
            continue
        cid = card.get("instance_id")
        if (cid is not None and cid in combatant_ids) or card in attackers or card in blockers:
            continue
        # An untapped opposing creature whose P/T is unknown makes blocker eligibility incomplete.
        ctrl = _controller(card)
        if (
            attacker_seats
            and ctrl is not None
            and ctrl not in attacker_seats
            and is_creature_now(card)
            and not card.get("is_tapped")
            and (not _is_int(card.get("power")) or not _is_int(card.get("toughness")))
        ):
            name = str(card.get("name") or f"[{cid}]")
            blocker_eligibility_complete = False
            unsupported.append(f"unknown_blocker_stats:{name}")
            abstention.append(f"unknown_blocker_stats:{name}")
        rules = _rules_text(card)
        if rules and _UNMODELLED_GLOBAL_COMBAT_RE.search(rules):
            name = str(card.get("name") or f"[{cid}]")
            if _DAMAGE_PREVENTION_OR_MOD_RE.search(rules):
                damage_prevention_covered = False
            else:
                continuous_effects_covered = False
            unsupported.append(f"unmodelled_board_effect:{name}")
            abstention.append(f"unmodelled_board_effect:{name}")

    if not legal_recipients_verified:
        unsupported.append("unverified_legal_recipients")
        abstention.append("unverified_legal_recipients")
    if not attack_costs_payable:
        unsupported.append("unpayable_attack_costs")
        abstention.append("unpayable_attack_costs")
    if not opponent_search_exhaustive:
        unsupported.append("non_exhaustive_opponent_block_search")
        abstention.append("non_exhaustive_opponent_block_search")

    visible_complete = battlefield_complete and attacker_identities_complete and blocker_eligibility_complete
    preconditions = (
        ("battlefield_complete", battlefield_complete),
        ("attacker_identities_complete", attacker_identities_complete),
        ("blocker_eligibility_complete", blocker_eligibility_complete),
        ("continuous_effects_covered", continuous_effects_covered),
        ("damage_prevention_covered", damage_prevention_covered),
        ("legal_recipients_verified", bool(legal_recipients_verified)),
        ("attack_costs_payable", bool(attack_costs_payable)),
        ("opponent_search_exhaustive", bool(opponent_search_exhaustive)),
    )

    if not visible_complete or not legal_recipients_verified or not attack_costs_payable:
        authority_level = PROOF_LEVEL_ABSTAIN
    elif not continuous_effects_covered or not damage_prevention_covered:
        authority_level = PROOF_LEVEL_ADVISORY
    elif not opponent_search_exhaustive:
        authority_level = PROOF_LEVEL_CONDITIONAL
    else:
        authority_level = PROOF_LEVEL_VERIFIED

    deduped_abstention = tuple(dict.fromkeys(abstention))
    if authority_level != PROOF_LEVEL_VERIFIED or not visible_complete or unsupported:
        deduped_unsupported = (INCOMPLETE_MECHANICAL_COVERAGE, *dict.fromkeys(unsupported))
        return CombatProofScope(
            visible_board_complete=visible_complete,
            hidden_interaction_modeled=False,
            unsupported_effects=deduped_unsupported,
            authority_level=authority_level,
            abstention_reasons=deduped_abstention,
            preconditions=preconditions,
        )
    return CombatProofScope(
        visible_board_complete=True,
        hidden_interaction_modeled=False,
        unsupported_effects=(),
        authority_level=PROOF_LEVEL_VERIFIED,
        abstention_reasons=(),
        preconditions=preconditions,
    )


def _relevant_triggers(card: dict) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Extract visible attack and death trigger labels on a creature."""
    name = str(card.get("name") or f"[{card.get('instance_id')}]")
    rules = _rules_text(card)
    atk_triggers: list[str] = []
    death_triggers: list[str] = []
    if rules and _CANDIDATE_ATTACK_TRIGGER_RE.search(rules):
        atk_triggers.append(f"{name}: attack trigger")
    if swing_of(card) != (0, 0) or (rules and _CANDIDATE_DEATH_TRIGGER_RE.search(rules)):
        death_triggers.append(f"{name}: death trigger")
    return tuple(atk_triggers), tuple(death_triggers)


_OPP_CANT_LOSE_RE = re.compile(
    r"\byou can(?:'t|not) lose the game\b"
    r"|\byour opponents can(?:'t|not) win the game\b"
    r"|\byour life total can(?:'t|not) change\b"
    r"|\bplayers can(?:'t|not) lose the game\b"
    r"|\bplayers can(?:'t|not) win the game\b",
    re.IGNORECASE,
)
_SELF_CANT_WIN_RE = re.compile(
    r"\byou can(?:'t|not) win the game\b"
    r"|\byour opponents can(?:'t|not) lose the game\b"
    r"|\bplayers can(?:'t|not) lose the game\b"
    r"|\bplayers can(?:'t|not) win the game\b",
    re.IGNORECASE,
)


def _opponent_has_player_protection(state: dict) -> bool:
    """Whether the defending opponent currently has visible player protection."""
    try:
        from arenamcp.combat_protection import protected_player_combat_warning

        return bool(protected_player_combat_warning(state))
    except Exception:
        return False


def _opponent_cannot_lose_to_damage(state: dict, local_seat: Any, opponent_seat: Any) -> bool:
    """Whether a visible permanent or emblem prevents the opponent from losing to combat damage."""
    for zone_name in ("battlefield", "command", "emblems"):
        for card in state.get(zone_name) or []:
            if not isinstance(card, dict) or card.get("is_phased_out"):
                continue
            rules = _rules_text(card).replace("’", "'")
            if not rules:
                continue
            ctrl = _controller(card)
            if ctrl == opponent_seat and _OPP_CANT_LOSE_RE.search(rules):
                return True
            if ctrl == local_seat and _SELF_CANT_WIN_RE.search(rules):
                return True
    return False


def _enriched_combat_battlefield(state: dict) -> list[dict]:
    """Return a non-mutating copy of battlefield annotated with unblockable, death swings, and attached keywords."""
    battlefield = [dict(c) for c in (state.get("battlefield") or []) if isinstance(c, dict)]
    if not battlefield:
        return []
    annotate_cant_be_blocked(battlefield)
    annotate_death_swings(battlefield)
    creatures = with_attached_keywords([c for c in battlefield if is_creature_now(c)], battlefield)
    by_id = {c.get("instance_id"): c for c in creatures if c.get("instance_id") is not None}
    return [by_id.get(c.get("instance_id"), c) for c in battlefield]


def _player_legal_attacker_ids(
    state: dict, candidate_ids: list[int], opponent_seat: Any, pending: dict | None = None
) -> list[int]:
    """Filter candidate attacker IDs to those allowed to target ``opponent_seat`` when recipients are specified."""
    raw_entries = [
        *(attack_candidates(state) or []),
        *(attack_candidates(state, pending) or [] if pending else []),
    ]
    restricted_disallow: set[int] = set()
    for entry in raw_entries:
        if not isinstance(entry, dict):
            continue
        raw_id = entry.get("attackerInstanceId")
        if not str(raw_id or "").isdigit():
            continue
        iid = int(raw_id)
        recipients = entry.get("legalDamageRecipients")
        if not isinstance(recipients, list) or not recipients:
            continue
        can_hit_player = False
        for rec in recipients:
            try:
                kind, target_id = recipient_key(rec)
            except (TypeError, ValueError):
                continue
            if kind == "player" and target_id == opponent_seat:
                can_hit_player = True
                break
        if not can_hit_player:
            restricted_disallow.add(iid)
    if not restricted_disallow:
        return list(candidate_ids)
    return [iid for iid in candidate_ids if iid not in restricted_disallow]


def evaluate_attack_candidates(
    state: dict,
    candidate_ids: list[int],
    pending: dict | None = None,
    *,
    attacker_targets: dict | None = None,
) -> list[AttackCandidateConsequence]:
    """Compute verified visible-board consequences for each eligible attacker."""
    players = state.get("players") or []
    local = next((p for p in players if p.get("is_local")), None)
    opponent = next((p for p in players if not p.get("is_local")), None)
    if local is None or opponent is None or not candidate_ids:
        return []
    battlefield = _enriched_combat_battlefield(state)
    enriched_state = {**state, "battlefield": battlefield}
    cards = {c.get("instance_id"): c for c in battlefield}
    attackers = [
        cards[iid]
        for iid in candidate_ids
        if iid in cards and _controller(cards[iid]) == local.get("seat_id")
    ]
    if not attackers:
        return []
    blockers = _eligible_blockers(enriched_state, opponent.get("seat_id"))
    opp_life = opponent.get("life_total")
    opp_life = opp_life if _is_int(opp_life) else 20
    opp_protected = _opponent_has_player_protection(enriched_state) or _opponent_cannot_lose_to_damage(
        enriched_state, local.get("seat_id"), opponent.get("seat_id")
    )

    full_scope = combat_proof_scope(enriched_state, attackers, blockers)
    losing = (
        losing_attackers(
            enriched_state,
            [int(a["instance_id"]) for a in attackers],
            pending=pending,
            attacker_targets=attacker_targets,
        )
        if full_scope.complete
        else {}
    )

    results: list[AttackCandidateConsequence] = []
    for card in attackers:
        iid = int(card["instance_id"])
        name = str(card.get("name") or f"[{iid}]")
        card_scope = combat_proof_scope(enriched_state, [card], blockers)
        atk_triggers, death_triggers = _relevant_triggers(card)
        if not card_scope.visible_board_complete:
            results.append(
                AttackCandidateConsequence(
                    attacker_ids=(iid,),
                    attacker_names=(name,),
                    min_damage_visible_board=0,
                    max_damage_visible_board=0,
                    opponent_can_block=bool(blockers),
                    attacker_dies_on_best_block=False,
                    opponent_blocker_survives=False,
                    best_blockers=(),
                    relevant_attack_triggers=atk_triggers,
                    relevant_death_triggers=death_triggers,
                    is_strictly_dominated=False,
                    domination_reason="",
                    verified_lethal_visible_board=False,
                    proof_scope=card_scope,
                )
            )
            continue

        ping = _attack_ping_damage(card)
        max_dmg = max(0, _resolve_attacker(card, []).damage_through) + ping
        legal_single_blockers = [b for b in blockers if _can_block(card, b)]
        if _has(card, "menace"):
            can_block = len(legal_single_blockers) >= 2
        else:
            can_block = bool(legal_single_blockers)

        chosen_blockers: list[dict] = []
        if can_block:
            answering = _answer_groups(card, blockers, battlefield=battlefield, strategy_text="")
            if answering:
                chosen_blockers = list(answering[0])
            else:
                plan = optimal_blocks([card], blockers, opp_life)
                if plan is not None and plan.assignments:
                    chosen_blockers = [
                        b for b in blockers if plan.assignments.get(int(b.get("instance_id") or 0)) == iid
                    ]
                elif legal_single_blockers:
                    chosen_blockers = (
                        legal_single_blockers[:2] if _has(card, "menace") else [legal_single_blockers[0]]
                    )

        outcome = _resolve_attacker(card, chosen_blockers)
        min_dmg = max(0, outcome.damage_through) + ping
        atk_dies = bool(outcome.attacker_died)
        blk_survives = bool(chosen_blockers) and not outcome.blockers_died
        blocker_names = tuple(
            f"{b.get('name') or 'Blocker'} {b.get('power')}/{b.get('toughness')}" for b in chosen_blockers
        )
        reason = losing.get(iid, "")
        strictly_dominated = bool(
            card_scope.complete
            and full_scope.complete
            and iid in losing
            and can_block
            and min_dmg == 0
            and atk_dies
            and blk_survives
            and not atk_triggers
            and not death_triggers
        )
        solo_lethal = bool(
            card_scope.complete
            and not opp_protected
            and opp_life > 0
            and (min_dmg - outcome.blocker_life_gained) >= opp_life
        )
        results.append(
            AttackCandidateConsequence(
                attacker_ids=(iid,),
                attacker_names=(name,),
                min_damage_visible_board=min_dmg,
                max_damage_visible_board=max_dmg,
                opponent_can_block=can_block,
                attacker_dies_on_best_block=atk_dies,
                opponent_blocker_survives=blk_survives,
                best_blockers=blocker_names,
                relevant_attack_triggers=atk_triggers,
                relevant_death_triggers=death_triggers,
                is_strictly_dominated=strictly_dominated,
                domination_reason=reason if strictly_dominated else "",
                verified_lethal_visible_board=solo_lethal,
                proof_scope=card_scope,
            )
        )
    return results


def assess_lethal_attack_group(
    state: dict,
    candidate_ids: list[int],
    pending: dict | None = None,
) -> tuple[AttackCandidateConsequence | None, CombatProofScope]:
    """Evaluate a lethal attack group and return ``(verified_consequence_or_none, proof_scope)``.

    The returned ``CombatProofScope`` always reflects the exact precondition and
    provenance verdict (``VERIFIED`` / ``CONDITIONAL`` / ``ADVISORY`` / ``ABSTAIN``),
    while the consequence is non-``None`` ONLY when ``proof_scope.complete`` is
    ``True`` and lethal is verified through exhaustive opponent blocks.
    """
    players = state.get("players") or []
    local = next((p for p in players if p.get("is_local")), None)
    opponent = next((p for p in players if not p.get("is_local")), None)
    if local is None or opponent is None or not candidate_ids:
        return None, combat_proof_scope(state, [], [], legal_recipients_verified=False)
    local_seat, opp_seat = local.get("seat_id"), opponent.get("seat_id")
    if _opponent_has_player_protection(state) or _opponent_cannot_lose_to_damage(state, local_seat, opp_seat):
        return None, combat_proof_scope(state, [], [], legal_recipients_verified=False)
    opp_life = opponent.get("life_total")
    our_life = local.get("life_total")
    if not _is_int(opp_life) or opp_life <= 0:
        return None, combat_proof_scope(state, [], [], legal_recipients_verified=False)

    legal_player_ids = _player_legal_attacker_ids(state, candidate_ids, opp_seat, pending=pending)
    if not legal_player_ids:
        return None, combat_proof_scope(state, [], [], legal_recipients_verified=False)

    battlefield = _enriched_combat_battlefield(state)
    enriched_state = {**state, "battlefield": battlefield}
    cards = {c.get("instance_id"): c for c in battlefield}
    attackers = [
        cards[iid] for iid in legal_player_ids if iid in cards and _controller(cards[iid]) == local_seat
    ]
    if not attackers:
        return None, combat_proof_scope(enriched_state, [], [], legal_recipients_verified=False)

    from arenamcp.attack_tax import AttackBudget

    costs_payable = AttackBudget(enriched_state).player_payment(attackers) is not None
    blockers = _eligible_blockers(enriched_state, opp_seat)
    pre_scope = combat_proof_scope(
        enriched_state,
        attackers,
        blockers,
        legal_recipients_verified=True,
        attack_costs_payable=costs_payable,
        opponent_search_exhaustive=True,
    )
    if not pre_scope.complete:
        return None, pre_scope

    pings = sum(_attack_ping_damage(a) for a in attackers)
    opp_plan = optimal_blocks(
        attackers, blockers, opp_life, defender=loss_state(enriched_state, opponent=True)
    )
    search_exhaustive = (not blockers) or (
        opp_plan is not None and bool(opp_plan.exhaustive) and opp_plan.evaluated > 0
    )
    if not search_exhaustive:
        downgraded = combat_proof_scope(
            enriched_state,
            attackers,
            blockers,
            legal_recipients_verified=True,
            attack_costs_payable=costs_payable,
            opponent_search_exhaustive=False,
        )
        return None, downgraded
    if opp_plan is None:
        min_net = sum(max(0, _resolve_attacker(a, []).damage_through) for a in attackers) + pings
        our_death_drain = 0
        opp_loses_hit = False
    else:
        min_net = opp_plan.net_life_lost + pings
        our_death_drain = max(0, -opp_plan.attacker_death_life)
        opp_loses_hit = bool(opp_plan.player_loses)
    if _is_int(our_life) and our_death_drain >= our_life:
        return None, pre_scope  # opposing death triggers would kill us simultaneously
    if not opp_loses_hit and min_net < opp_life:
        return None, pre_scope
    max_dmg = sum(max(0, _resolve_attacker(a, []).damage_through) for a in attackers) + pings
    atk_ids = tuple(int(a["instance_id"]) for a in attackers)
    atk_names = tuple(str(a.get("name") or f"[{a['instance_id']}]") for a in attackers)
    return (
        AttackCandidateConsequence(
            attacker_ids=atk_ids,
            attacker_names=atk_names,
            min_damage_visible_board=max(0, min_net),
            max_damage_visible_board=max_dmg,
            opponent_can_block=bool(blockers),
            attacker_dies_on_best_block=bool(opp_plan and opp_plan.attackers_killed_ids),
            opponent_blocker_survives=bool(
                opp_plan and len(opp_plan.blockers_lost_ids) < len(opp_plan.assignments)
            ),
            best_blockers=(),
            relevant_attack_triggers=(),
            relevant_death_triggers=(),
            is_strictly_dominated=False,
            domination_reason="",
            verified_lethal_visible_board=True,
            proof_scope=pre_scope,
        ),
        pre_scope,
    )


def verified_lethal_attack_group(
    state: dict,
    candidate_ids: list[int],
    pending: dict | None = None,
) -> AttackCandidateConsequence | None:
    """Return a group-level consequence when the eligible attackers have verified visible-board lethal."""
    consequence, _scope = assess_lethal_attack_group(state, candidate_ids, pending=pending)
    return consequence


def _merge_enriched_combatant(enriched_by_id: dict[Any, dict], card: dict) -> dict:
    """Combine board-level enrichment with caller-computed combat adjustments (e.g. pumps/hit bonus)."""
    base = enriched_by_id.get(card.get("instance_id"))
    if base is None:
        return card
    merged = {**base, **card}
    base_kws = list(base.get("keywords") or ())
    card_kws = list(card.get("keywords") or ())
    if base_kws or card_kws:
        merged["keywords"] = list(dict.fromkeys([*base_kws, *card_kws]))
    if base.get("cant_be_blocked") and not merged.get("cant_be_blocked"):
        merged["cant_be_blocked"] = base["cant_be_blocked"]
    if base.get("death_swing") and not merged.get("death_swing"):
        merged["death_swing"] = base["death_swing"]
    return merged


def evaluate_block_candidates(
    state: dict,
    attackers: list[dict],
    blockers: list[dict],
    life: int,
    *,
    planned: dict[int, int] | None = None,
    allowed: dict[int, set[int]] | None = None,
) -> BlockCandidateConsequence:
    """Evaluate a defending block plan against verified visible-board survival."""
    battlefield = _enriched_combat_battlefield(state)
    enriched_state = {**state, "battlefield": battlefield}
    enriched_by_id = {c.get("instance_id"): c for c in battlefield if c.get("instance_id") is not None}
    eff_attackers = [_merge_enriched_combatant(enriched_by_id, a) for a in attackers if isinstance(a, dict)]
    eff_blockers = [_merge_enriched_combatant(enriched_by_id, b) for b in blockers if isinstance(b, dict)]

    scope = combat_proof_scope(enriched_state, eff_attackers, eff_blockers)
    assigned = dict(planned or {})
    by_id = {c.get("instance_id"): c for c in (*eff_attackers, *eff_blockers) if isinstance(c, dict)}
    through = 0
    blocker_gain = 0
    death_drain = 0
    hit_loss = False
    alternate = loss_state(enriched_state)
    killed_atks: list[str] = []
    lost_blks: list[str] = []
    face_attackers: list[dict] = []
    for atk in eff_attackers:
        aid = atk.get("instance_id")
        blk_list = [by_id[bid] for bid, target in assigned.items() if target == aid and bid in by_id]
        outcome = _resolve_attacker(atk, blk_list)
        hits_face = atk.get("attack_target_id") not in enriched_by_id
        if hits_face:
            face_attackers.append(atk)
            hit_loss |= outcome.player_loses
            alternate = alternate.hit(outcome.poison_given, outcome.cards_milled)
            through += outcome.damage_through
        blocker_gain += outcome.blocker_life_gained
        blocking_delta, _ = combat_solver._death_life(atk, outcome)
        death_drain -= blocking_delta
        if outcome.attacker_died:
            killed_atks.append(str(atk.get("name") or f"[{aid}]"))
        for dead in outcome.blockers_died:
            lost_blks.append(str(dead.get("name") or f"[{dead.get('instance_id')}]"))
    net_loss = through + death_drain - blocker_gain
    dies = bool(hit_loss or alternate.lost or alternate.draw_loses or net_loss >= life)

    survival_assignments: dict[int, int] = {}
    survival_explanation = ""
    survival_net_life_lost: int | None = None
    strictly_dominated = False
    domination_reason = ""
    if scope.complete and dies and eff_blockers and face_attackers:
        survival = optimal_blocks(
            face_attackers,
            eff_blockers,
            life,
            blocker_allowed_attackers=allowed or None,
            defender=loss_state(enriched_state),
        )
        if (
            survival is not None
            and survival.assignments
            and not survival.player_loses
            and not survival.draw_loss_pending
            and survival.net_life_lost < life
        ):
            survival_assignments = dict(survival.assignments)
            survival_explanation = survival.explanation
            survival_net_life_lost = int(survival.net_life_lost)
            strictly_dominated = True
            domination_reason = (
                f"Planned blocks lose the game ({net_loss} net damage at {life} life) "
                f"while a verified legal block survives ({survival.explanation})"
            )

    return BlockCandidateConsequence(
        assignments=assigned,
        damage_through=through,
        net_life_lost=net_loss,
        defending_player_dies=dies,
        attackers_killed=tuple(killed_atks),
        blockers_lost=tuple(lost_blks),
        is_strictly_dominated=strictly_dominated,
        domination_reason=domination_reason,
        survival_assignments=survival_assignments,
        survival_explanation=survival_explanation,
        proof_scope=scope,
        survival_net_life_lost=survival_net_life_lost,
    )


def format_block_consequence_contract(consequence: BlockCandidateConsequence | None) -> str:
    """Format verified defending block consequences for prompt grounding."""
    if consequence is None:
        return ""
    scope = consequence.proof_scope
    if not scope.complete:
        reasons = ", ".join(scope.abstention_reasons[:3] or scope.unsupported_effects[1:3])
        return (
            "\nBLOCK CANDIDATE CONSEQUENCES (ADVISORY — INCOMPLETE PROOF SCOPE):\n"
            f"- authority={scope.authority_level}, visible_board_complete={scope.visible_board_complete}"
            + (f" ({reasons})" if reasons else "")
            + " — no mandatory override."
        )
    if consequence.is_strictly_dominated and consequence.survival_assignments:
        return (
            "\nBLOCK CANDIDATE CONSEQUENCES (VERIFIED VISIBLE BOARD):\n"
            f"- Declining blocks is STRICTLY DOMINATED / FATAL ({consequence.domination_reason}; "
            f"authority={scope.authority_level})."
        )
    return ""


def format_combat_consequence_contract(
    consequences: list[AttackCandidateConsequence],
    *,
    group_lethal: AttackCandidateConsequence | None = None,
) -> str:
    """Format verified combat candidate consequences for prompt grounding."""
    lines: list[str] = []
    if group_lethal is not None and group_lethal.verified_lethal_visible_board:
        names = ", ".join(group_lethal.attacker_names)
        lines.append(
            f"- VERIFIED LETHAL LINE ({names}): min_damage={group_lethal.min_damage_visible_board} "
            f"through best blocks (proof_scope=COMPLETE)."
        )
    for item in consequences:
        if not item.is_strictly_dominated and item.proof_scope.complete:
            continue
        names = ", ".join(item.attacker_names)
        ids = ",".join(str(i) for i in item.attacker_ids)
        if not item.proof_scope.complete:
            detail = ", ".join(
                item.proof_scope.abstention_reasons[:2] or item.proof_scope.unsupported_effects[1:3]
            )
            lines.append(
                f"- {names} [id:{ids}]: proof_scope={INCOMPLETE_MECHANICAL_COVERAGE} "
                f"(authority={item.proof_scope.authority_level}"
                + (f": {detail}" if detail else "")
                + ") — advisory only."
            )
            continue
        blockers_str = ", ".join(item.best_blockers) or "untapped blocker"
        lines.append(
            f"- {names} [id:{ids}]: min_dmg={item.min_damage_visible_board}, "
            f"max_dmg={item.max_damage_visible_board}, best_block={blockers_str}, "
            "attacker_dies=True, blocker_survives=True, strictly_dominated=True (VERIFIED)."
        )
    if not lines:
        return ""
    return "\nCOMBAT CANDIDATE CONSEQUENCES (VERIFIED VISIBLE BOARD):\n" + "\n".join(lines)
