"""The bounded multi-turn line search (``arenamcp.line_search``) on real recorded states.

Field report (2026-10-06 FRA game 1, standalone.log 15:41-15:45): at T12 the
autopilot cast a mana rock and landcycled its only castable creature, and at
T14 it chose Archive Arbiter's "destroy target noncreature, nonland permanent"
mode over "gain 4 life" at 4 life (match packet decision 18) and died to the
next attack. The greedy projection could not see either: it never compared
lines. These tests pin decision outcomes and invariants on the recorded states
in tests/strategic_states.py, not tuned numbers: the T12 land + Witness pick,
the T14 lifegain mode surviving the first attack, the only surviving line
after the rock, lethal never missed, the baseline never beaten by a worse
line, the rules (sickness, tapped creatures, mana, landcycling, X spells,
counters, bounce), determinism, JSON safety and the latency budget. Review
2026-10-07 boards (tests/strategic_states.py): a noncreature token maker gets its
tokens (two hasty 3/1s are the lethal line, not Grizzly Bears), a creature's
enters trigger removes their flier, tokens it can't read stay unmodelled, and a
plan's noted mode ("Archive Arbiter (choose: gain 4 life)") is the one replayed.
"""

from __future__ import annotations

import json
import os
from copy import deepcopy
from unittest import mock

import pytest
from tests.strategic_states import (
    BUG_135027,
    BUG_174855,
    BUG_180436,
    G1_T8,
    G1_T10,
    G1_T12,
    G1_T12_AFTER_VOLUME,
    G1_T12_MENU,
    G1_T14,
    G1_T14_MODE_CHOSEN,
    G1_T14_MODE_MENU,
    G1_T14_MODE_REQUEST_ID,
    G1_T14_MODE_STATE,
    G1_T14_ON_STACK,
    G1_T15_FROM_OPPONENT,
    G3_T10_BLOCKS,
    actions_decision,
    amend,
    bridge_card,
    card,
    cast,
    modal_decision,
    state,
)

from arenamcp import board_assessment as ba
from arenamcp import line_search, line_search_moves
from arenamcp.board_assessment import TurnProjection
from arenamcp.board_model import build_board_model
from arenamcp.line_search import (
    ALIVE,
    DEAD,
    LINE_TOL,
    NOTHING,
    WIN,
    action_key,
    compare_modes,
    evaluate_plan,
    proxy_outcome,
    search_lines,
)
from arenamcp.line_search_moves import bullets, classify, unmodelled_effect

FIXTURES = {
    "G1_T8": G1_T8,
    "G1_T10": G1_T10,
    "G1_T12": G1_T12,
    "G1_T12_AFTER_VOLUME": G1_T12_AFTER_VOLUME,
    "G1_T14": G1_T14,
    "G1_T14_ON_STACK": G1_T14_ON_STACK,
    "G1_T14_MODE_STATE": G1_T14_MODE_STATE,
    "G1_T15_FROM_OPPONENT": G1_T15_FROM_OPPONENT,
    "G3_T10_BLOCKS": G3_T10_BLOCKS,
    "BUG_135027": BUG_135027,
    "BUG_174855": BUG_174855,
    "BUG_180436": BUG_180436,
}
ISLAND = ("land", (frozenset({"U"}), False))


def _hints(source: dict) -> tuple[bool, bool]:
    """(survival, lethal_now) as the assessment passes them, from today's greedy facts."""
    ba._CACHE.clear()
    with mock.patch.dict(os.environ, {"ARENAMCP_LINE_SEARCH": "0"}):
        assessment = ba.assess(deepcopy(source))
    ba._CACHE.clear()
    return assessment.survival_mode and not assessment.lethal_now, assessment.lethal_now


def _search(source: dict, **kwargs):
    """The search as the assessment runs it, without a wall-clock cap unless one is given.

    The soft limit is a deterministic work budget; only ``hard_ms`` is a
    clock, and a loaded machine must not truncate the decisions these tests
    pin. The latency tests time the production limits themselves.
    """
    survival, lethal_now = _hints(source)
    model = build_board_model(deepcopy(source))
    assert model is not None
    return search_lines(model, survival=survival, lethal_now=lethal_now, **{"hard_ms": 1e9, **kwargs})


def _fastest_ms(run, times: int = 5) -> float:
    """The fastest of ``times`` runs of ``run()`` in CPU ms (``strategic_states.cpu_ms``)."""
    from tests.strategic_states import cpu_ms

    return cpu_ms(run, times)


def _all_lines(result) -> list:
    return [result.best, result.baseline, *result.lines, *result.first_action.values()]


def _two_creatures(*, phase: str = "Phase_Main1", opp_life: int = 20, theorix: dict | None = None) -> dict:
    """Our turn 10 at 20 life: our Theorix Metamage (950) vs their Cadet (951), no hands."""
    return amend(
        state(
            turn=10, active=1, phase=phase, step="", life={1: 20, 2: opp_life}, lands_played={1: 1, 2: 0},
            library=20, opponent_hand=0, battlefield=[(950, "Theorix Metamage", 1, False, 5), (951, "Cadet", 2, False, 5)],
            hand=[], graveyard=[],
        ),
        cards={950: theorix or {}},
    )  # fmt: skip


# --- the recorded decisions -----------------------------------------------------------


def test_t12_best_t_step_is_island_and_undulating_witness():
    result = _search(G1_T12)
    t = result.best.steps[0]
    assert (t.land, t.casts) == ("Island", ("Undulating Witness",))
    assert t.life_after == 7 and result.best.cls == ALIVE
    # The autopilot's actual T12 (the rock, then landcycling Witness) loses 3 life more now.
    rock = result.first_action[("cast", 217, None)]
    cycle = result.first_action[("cycle", 229)]
    assert rock.steps[0].life_after == cycle.steps[0].life_after == 4
    assert rock.score < result.best.score and cycle.score < result.best.score
    assert ("cast", 229, None) in result.best.first_actions and ISLAND in result.best.first_actions


def test_t14_lifegain_mode_survives_their_first_attack_and_destroy_does_not():
    result = _search(G1_T14)
    gain = result.first_action[("cast", 200, 1)]
    destroy = result.first_action[("cast", 200, 0)]
    assert gain.steps[0].modes == (("Archive Arbiter", "gain 4 life"),)
    assert gain.steps[0].life_after == 2 and gain.dead_at == 2
    assert destroy.dead_at == 1 and destroy.steps[0].life_after <= 0
    assert result.best is gain or result.best.first_sig == gain.first_sig
    assert (result.dead_in, result.dead_in_greedy) == (2, 1)
    assert result.only_first_attack_survivor and not result.all_dead_at_first
    # Casting Arbiter at all maps to the lifegain line (the mode is chosen later).
    assert result.first_action[("cast", 200, None)].first_sig == gain.first_sig


@pytest.mark.parametrize("source", [G1_T14_MODE_STATE, G1_T14_ON_STACK], ids=["resolved-trigger", "on-stack"])
def test_compare_modes_on_the_recorded_mode_menu(source):
    decision = modal_decision(G1_T14_MODE_MENU, G1_T14_MODE_REQUEST_ID)
    comparison = compare_modes(deepcopy(source), decision)
    assert comparison is not None and comparison.source == "Archive Arbiter"
    assert comparison.modes == {"idx:0": "other", "idx:1": "gain 4 life"}
    gain, destroy = comparison.lines["idx:1"], comparison.lines["idx:0"]
    assert gain.lives()[0] == 2 and gain.dead_at == 2
    assert destroy.dead_at == 1
    assert G1_T14_MODE_CHOSEN == ["idx:0"]  # the recorded pick is the one that dies at once
    # Splinter Twin's copies are not modelled: the verdict is contingent, never applied.
    assert any("Splinter Twin" in note and "token/copy engine" in note for note in comparison.contingent)
    assert comparison.complete
    json.dumps([line.as_payload() for line in comparison.lines.values()])


def test_after_the_rock_only_the_lifegain_line_survives():
    result = _search(G1_T12_AFTER_VOLUME)
    assert result.baseline.dead_at == 2 and result.dead_in_greedy == 2  # greedy casts Witness at T14
    assert result.best.cls == ALIVE and result.dead_in is None
    then = result.best.steps[1]
    assert then.casts == ("Archive Arbiter",) and then.modes == (("Archive Arbiter", "gain 4 life"),)
    # Not the ONLY survivor (2026-10-07 review): landcycling the Witness first and
    # casting Arbiter next turn also lives, so the uniqueness claim would be false.
    survivors = [line for line in result.lines if line.cls != DEAD]
    assert len({line.steps[0].sig for line in survivors}) >= 2
    assert any(line.steps[0].cycles for line in survivors)
    assert not result.only_survivor and result.greedy_dies


def test_t8_close_call_keeps_the_greedy_theorix_pick():
    result = _search(G1_T8)
    assert result.baseline.steps[0].casts == ("Theorix Metamage",)
    assert result.best.steps[0].casts == ("Theorix Metamage",)
    tetsuko = result.first_action[("cast", 247, None)]
    assert (tetsuko.cls, tetsuko.timing) == (result.best.cls, result.best.timing)


def test_lethal_on_board_is_found_and_marked():
    result = _search(G1_T15_FROM_OPPONENT)
    assert result.best.cls == WIN and result.best.win_at == 1 and result.best.win_turn == 15
    assert result.posture == "lethal" and result.best.steps[0].attack
    rows = result.to_projections()
    assert [row.label for row in rows] == ["T", "T+1", "T+2"]
    assert rows[0].life_after is None


def test_their_lethal_attack_under_way_leaves_no_lines():
    result = _search(BUG_180436)
    assert result.dead_now and result.dead_in == 1 and result.dead_in_greedy == 1
    assert result.all_dead_at_first and result.exact_first_attack
    assert result.lines == [] and result.now_life <= 0
    rows = result.to_projections()
    assert len(rows) == 3 and all(row.life_after is None for row in rows)
    assert result.prompt_line().startswith("LINES")


def test_declared_attackers_offer_advisory_block_variants():
    result = _search(G3_T10_BLOCKS)
    assert result.first_action[("block", "best")].now_life == 20  # the solver's blocks stop it all
    assert result.first_action[("block", "none")].now_life == 12  # 4 + 2 + 2 unblocked
    assert ("block", "crackback") in result.first_action
    # Advisory only: the facts follow the solver's blocks, whatever the variants score.
    assert result.best.block == "best" and result.now_life == 20
    assert any(line.block in ("none", "crackback") for line in result.lines)
    # Our only creature left after those blocks is a defender: no choice, no "only line".
    assert result.posture == "either" and not result.only_survivor


# --- invariants on every fixture -----------------------------------------------------


@pytest.mark.parametrize("name", list(FIXTURES))
def test_best_is_never_worse_than_the_greedy_baseline(name):
    result = _search(FIXTURES[name])
    best, base = result.best, result.baseline
    assert (best.cls, best.timing, best.v) >= (base.cls, base.timing, base.v)
    if (best.cls, best.timing) == (base.cls, base.timing) and best is not base:
        assert best.v - base.v >= LINE_TOL or best.first_sig == base.first_sig
    assert not result.truncated and not result.bounded
    if result.lines:
        assert result.lines[0] is best and len(result.lines) <= 5
        assert len({line.first_sig for line in result.lines}) == len(result.lines)
    for key, line in result.first_action.items():
        assert key in line.first_actions
        assert line.score <= max(line.score for line in [best, *result.first_action.values()])


@pytest.mark.parametrize("name", list(FIXTURES))
def test_payloads_are_json_safe_and_the_prompt_line_is_short(name):
    result = _search(FIXTURES[name])
    text = result.prompt_line()
    assert text.startswith("LINES") and len(text) <= 320
    json.dumps([line.as_payload() for line in _all_lines(result)])
    json.dumps(result.stats())
    for line in _all_lines(result):
        assert len(line.summary()) <= 110


@pytest.mark.parametrize("name", list(FIXTURES))
def test_two_cold_runs_give_identical_lines(name):
    first, second = _search(FIXTURES[name]), _search(FIXTURES[name])

    def facts(result):
        return (
            [line.as_payload() for line in result.lines],
            result.best.as_payload(),
            result.baseline.as_payload(),
            sorted((repr(key), line.summary()) for key, line in result.first_action.items()),
            result.posture,
            result.posture_reason,
            (result.only_survivor, result.only_first_attack_survivor, result.all_dead_at_first),
        )

    assert facts(first) == facts(second)


@pytest.mark.parametrize("name", list(FIXTURES))
def test_creatures_never_attack_the_turn_they_are_cast(name):
    for line in _all_lines(_search(FIXTURES[name])):
        for step in line.steps:
            assert not set(step.attack) & set(step.casts), (name, step)
    # Archive Arbiter entered this turn on the mode-menu board: never attacks at T.
    for line in _all_lines(_search(G1_T14_MODE_STATE)):
        assert not line.steps or "Archive Arbiter" not in line.steps[0].attack


def test_counters_and_x_spells_are_never_cast():
    source = deepcopy(G1_T12)
    source["hand"].append(
        {
            "instance_id": 990, "name": "Fireball", "owner_seat_id": 1, "controller_seat_id": 1,
            "type_line": "Sorcery", "mana_cost": "{X}{R}",
            "oracle_text": "Fireball deals X damage divided evenly, rounded down, among any number of targets.",
            "card_types": ["CardType_Sorcery"],
        }
    )  # fmt: skip
    result = _search(source)
    for line in _all_lines(result):
        for step in line.steps:
            assert "Countersculpt" not in step.casts and "Fireball" not in step.casts
    assert ("cast", 990, None) not in result.first_action and ("cast", 120, None) not in result.first_action


# --- rules ----------------------------------------------------------------------------


def test_creatures_tapped_in_the_snapshot_cannot_block_at_t():
    source = deepcopy(G1_T12)
    # Their only untapped creature leaves; their Shaper, Puller and Cadet attacked last turn.
    source["battlefield"] = [c for c in source["battlefield"] if c["instance_id"] != 280]
    source["battlefield"].append(card(990, "Cadet", 1, is_tapped=False, turn_entered_battlefield=10))
    line = _search(source).first_action[("attack", frozenset({990}))]
    assert line.steps[0].attack == ("Cadet",) and line.steps[0].opp_life_after == 18


@pytest.mark.parametrize(("keywords", "life_after"), [([], 18), (["vigilance"], 20)])
def test_our_attackers_stay_tapped_through_their_turn(keywords, life_after):
    result = _search(_two_creatures(theorix={"keywords": keywords}))
    attack = result.first_action[("attack", frozenset({950}))]
    hold = result.first_action[("noattack",)]
    assert attack.steps[0].opp_life_after == 18
    assert attack.steps[0].life_after == life_after  # a tapped Theorix can't block their Cadet
    assert hold.steps[0].life_after == 20


def test_a_suicidal_attack_is_dropped_for_a_safe_one():
    # Their Cadet attacking into our 3/3 dies and our crackback is then lethal (3 life):
    # the paranoid opponent keeps it home instead of handing us the win.
    result = _search(_two_creatures(phase="Phase_Main2", opp_life=3, theorix={"power": 3, "toughness": 3}))
    step = result.best.steps[0]
    assert step.policy == "hold-dying" and step.life_after == 20 and step.their_creatures_after == 1


class _CautiousOpponent:
    def attack_policies(self, moves, able, blockers, life):
        return [("cautious", ())]

    def chance(self, moves, life):
        return [(1.0, NOTHING)]


class _CautiousThenEverything(_CautiousOpponent):
    def attack_policies(self, moves, able, blockers, life):
        return [("cautious", ()), ("everything", tuple(able))]


def test_a_lethal_policy_is_never_filtered_out(unlimited_search_deadline):
    # This comparison needs both policies evaluated through the second attack.
    # The cutoff tests below exercise the production clock at earlier nodes.
    survival, lethal_now = _hints(G1_T14)
    model = build_board_model(deepcopy(G1_T14))
    calm = line_search.search_lines(
        model, survival=survival, lethal_now=lethal_now, opponent=_CautiousOpponent()
    )
    paranoid = line_search.search_lines(
        model, survival=survival, lethal_now=lethal_now, opponent=_CautiousThenEverything()
    )
    assert calm.best.cls == ALIVE and calm.dead_in is None
    assert paranoid.best.cls == DEAD and paranoid.dead_in == 2


def _interrupt_search_clock(monkeypatch, cutoff):
    from types import SimpleNamespace

    tick = line_search_moves.Moves.tick
    elapsed = 0.0

    def delayed_tick(moves):
        nonlocal elapsed
        if not moves.free and moves.nodes + 1 == cutoff:
            elapsed = 0.351
        tick(moves)

    clock = SimpleNamespace(perf_counter=lambda: elapsed)
    monkeypatch.setattr(line_search_moves, "time", clock)
    monkeypatch.setattr(line_search, "time", clock)
    monkeypatch.setattr(line_search_moves.Moves, "tick", delayed_tick)


@pytest.mark.parametrize(
    ("cutoff", "death", "best_death"),
    [(2, None, 1), (4, None, 1), (5, None, 1), (6, 2, 2)],
)
def test_interrupted_policy_search_keeps_only_witnessed_death_clocks(monkeypatch, cutoff, death, best_death):
    survival, lethal_now = _hints(G1_T14)
    model = build_board_model(deepcopy(G1_T14))
    _interrupt_search_clock(monkeypatch, cutoff)
    result = search_lines(model, survival=survival, lethal_now=lethal_now, opponent=_CautiousThenEverything())
    assert result.nodes == cutoff and result.elapsed_ms == 351
    assert result.truncated and not result.exact_first_attack and not result.all_dead_at_first
    assert result.dead_in == death
    assert result.best.dead_at == best_death
    assert result.dead_in_greedy == result.baseline.dead_at == 1
    assert "search interrupted" in result.prompt_line()
    assert ("greedy line" if death is None else "best completed line") in result.prompt_line()
    assert result.posture == "either" and "no attack available" not in result.posture_reason


def test_greedy_sibling_completed_the_horizon_before_cutoff(monkeypatch):
    survival, lethal_now = _hints(G1_T12_AFTER_VOLUME)
    model = build_board_model(deepcopy(G1_T12_AFTER_VOLUME))
    _interrupt_search_clock(monkeypatch, 11)
    result = search_lines(model, survival=survival, lethal_now=lethal_now)
    assert result.truncated and result.nodes == 11
    assert result.best.cls == ALIVE and len(result.best.steps) == 3
    assert result.dead_in is None and result.dead_in_greedy == 2
    assert not result.all_dead_at_first and not result.only_survivor


def test_a_land_that_enters_tapped_adds_mana_from_the_next_turn():
    result = _search(BUG_174855)
    room = result.first_action[("land", (frozenset("WUBRG"), True))]
    assert room.steps[0].land == "Room of Refuge"
    assert (room.steps[0].mana, room.steps[1].mana) == (4, 5)


def test_landcycling_fetches_a_basic_for_the_next_turn():
    result = _search(BUG_135027)
    line = result.first_action[("cycle", 240)]  # either Witness: copies share the lowest id
    t, then = line.steps[0], line.steps[1]
    assert t.cycles == ("Undulating Witness",) and t.mana == 2 and not t.land
    assert then.land == "Island" and then.mana == 3


def test_bounce_returns_their_creature_after_their_next_attack():
    source = deepcopy(G1_T12)
    source["hand"].append(card(991, "Unsummon", 1))
    line = _search(source).first_action[("cast", 991, None)]
    t = line.steps[0]
    (_spell, bounced), = [target for target in t.targets if target[0] == "Unsummon"]  # fmt: skip
    power = {"Heartstring Puller": 3, "Cadet": 2, "Paradox Shaper": 1, "Fatehold Chronologist": 1}
    assert t.their_creatures_after == 4  # back after the attack it missed
    assert t.life_after == 11 - (7 - power[bounced])


def test_removal_without_a_killable_target_is_held():
    source = _two_creatures()  # our turn; their only creature is a 2/2 Cadet
    source["battlefield"] += [
        card(960 + i, "Mountain", 1, is_tapped=False, turn_entered_battlefield=1) for i in (0, 1)
    ]
    burn = {"type_line": "Instant", "mana_cost": "{R}", "card_types": ["CardType_Instant"], "owner_seat_id": 1,
            "controller_seat_id": 1}  # fmt: skip
    source["hand"] = [
        {
            **burn,
            "instance_id": 990,
            "name": "Ping",
            "oracle_text": "Ping deals 1 damage to target creature.",
        },
        {**burn, "instance_id": 991, "name": "Zap", "oracle_text": "Zap deals 2 damage to target creature."},
    ]
    result = _search(source)
    assert ("cast", 990, None) not in result.first_action  # nothing for 1 damage to kill
    zap = result.first_action[("cast", 991, None)]
    assert zap.steps[0].targets == (("Zap", "Cadet"),)


def test_held_removal_answers_their_attack_under_way():
    with_bounce = deepcopy(BUG_174855)
    with_bounce["hand"].append(bridge_card(990, 0, "Unsummon", 2, "hand"))
    assert _search(BUG_174855).now_life == 12
    # Their attacking Hortimancer has ward {1}: with our one open Island, Unsummon
    # ({U}) can't also pay the ward, so it doesn't answer the attack.
    assert _search(with_bounce).now_life == 12
    # A second open land pays the ward: Unsummon bounces the attacker.
    with_bounce["battlefield"].append(bridge_card(989, 106529, "Island", 2, "battlefield", entered=1))
    assert _search(with_bounce).now_life == 14


def test_modal_text_is_deduplicated_and_other_modes_are_worth_nothing():
    text = (
        "Flying\nWhen this creature enters, choose one — \n•Destroy target noncreature, nonland permanent. \n"
        "•You gain 4 life.\nWhen this creature enters, choose one<nobr> —</nobr> \n•<indent=4%>Destroy target "
        "noncreature, nonland permanent. </indent>\n•<indent=4%>You gain 4 life.</indent>\nWhen this creature "
        "enters, choose one — \n•Destroy target noncreature, nonland permanent. \n•You gain 4 life."
    )
    modes = bullets(text)
    assert modes == ["Destroy target noncreature, nonland permanent.", "You gain 4 life."]
    assert classify("Archive Arbiter", modes[0])[:3] == ("other", 0, None)
    assert classify("Archive Arbiter", modes[1])[:2] == ("lifegain", 4)
    assert classify("Fulminous Forte", "Fulminous Forte deals 5 damage to target creature or planeswalker.")[
        0
    ] == ("removal")


# --- interfaces -----------------------------------------------------------------------


def test_projection_rows_keep_the_lookahead_shape():
    rows = _search(G1_T12).to_projections()
    assert all(isinstance(row, TurnProjection) for row in rows)
    assert [(row.label, row.turn) for row in rows] == [("T", 12), ("T+1", 14), ("T+2", 16)]
    assert (rows[0].land, rows[0].casts, rows[0].mana, rows[0].life_after) == (
        "Island",
        ["Undulating Witness"],
        5,
        7,
    )
    assert rows[0].source_colors == ["G", "G", "G", "U", "U"]
    assert {"Undulating Witness", "Murmuring Volume"} <= set(rows[0].castable)


def test_action_keys_for_the_recorded_menu():
    result = _search(G1_T12)
    keys = {o.option_id: action_key(o, G1_T12) for o in actions_decision(G1_T12_MENU).options}
    assert keys == {"idx:1": ("cast", 217, None), "idx:4": ("cycle", 229), "idx:5": ISLAND, "pass": None}
    assert all(key in result.first_action for key in keys.values() if key is not None)
    # Copies of one card share a key: casting the second Witness is casting "Witness".
    decision = actions_decision([("idx:0", "Cast Undulating Witness", cast(304, 106272), True)])
    assert action_key(decision.options[0], BUG_135027) == ("cast", 240, None)


def test_evaluate_plan_checks_the_plan_against_its_own_mana():
    result = _search(G1_T12)
    rock = evaluate_plan(
        result,
        [
            {"turn": 12, "label": "T", "land": "Island", "cast": ["Murmuring Volume"], "attack": "", "hold": "", "mana": 5},
            {"turn": 14, "label": "T+1", "land": "", "cast": ["Archive Arbiter"], "attack": "", "hold": "", "mana": 5},
        ],
        G1_T12,
    )  # fmt: skip
    assert rock.issues == []
    assert [(b["label"], b["mana"]) for b in rock.budgets] == [
        ("T", 5),
        ("T+1", 6),
    ]  # the plan's own rock counts
    assert rock.budgets[1]["source_colors"] == ["G", "G", "G", "U", "U"]
    bad = evaluate_plan(
        result,
        [{"turn": 12, "label": "T", "land": "Island", "cast": ["Undulating Witness", "Archive Arbiter", "Twinned Vision"],
          "attack": "Undulating Witness", "hold": "", "mana": 5}],
        G1_T12,
    )  # fmt: skip
    assert "T: Undulating Witness can't attack the turn it is cast" in bad.issues
    assert any(issue.startswith("T: Archive Arbiter is unpayable") for issue in bad.issues)
    assert "T: Twinned Vision is not in hand" in bad.issues
    assert bad.line.steps[0].casts == ("Undulating Witness",) and not bad.line.steps[0].attack
    assert bad.line.score > rock.line.score  # Witness first beats the rock line, as the search says
    assert evaluate_plan(None, [], G1_T12).line is None


def test_proxy_outcome_replays_the_line_with_a_trick():
    result = _search(G1_T12)
    best, base = proxy_outcome(result, result.best), proxy_outcome(result, result.baseline)
    assert best.cls == ALIVE and base.cls == DEAD  # the greedy line has no slack for a +2/+0 trick
    assert best.steps[0].sig == result.best.steps[0].sig
    assert proxy_outcome(None, result.best) is None and proxy_outcome(result, None) is None
    calm = deepcopy(G1_T12)
    calm["zones"]["opponent_hand_count"] = 0  # no cards: no trick, the plain replay
    quiet = _search(calm)
    assert proxy_outcome(quiet, quiet.best).lives() == quiet.best.lives()


def test_posture_compares_attacking_and_holding_lines():
    assert _search(G1_T12).posture == "either"  # nothing of ours can attack
    # Theorix Metamage into their untapped Cadet: attacking and holding end alike.
    result = _search(_two_creatures())
    assert (result.posture, result.posture_reason) == ("either", "attacking and holding end alike")


# --- deadlines and latency ------------------------------------------------------------


def _crowded() -> dict:
    crowded = deepcopy(G1_T14)
    for index in range(7):
        crowded["battlefield"].append(
            card(900 + index, "Cadet", 2, is_tapped=False, turn_entered_battlefield=13)
        )
        crowded["battlefield"].append(
            card(950 + index, "Theorix Metamage", 1, is_tapped=False, turn_entered_battlefield=13)
        )
    return crowded


def _worst_case() -> dict:
    """A 13-card hand (three land classes, modal, removal, flash) and 12 creatures a side."""
    source = deepcopy(G1_T12)
    names = [
        "Island", "Forest", "Mountain", "Undulating Witness", "Murmuring Volume", "Archive Arbiter",
        "Theorix Metamage", "Tetsuko Umezawa, Fugitive", "Unsummon", "Fulminous Forte", "Geist of Saint Thalia",
        "Fatehold Chronologist", "Sureshot Sower",
    ]  # fmt: skip
    source["hand"] = [card(700 + i, name, 1) for i, name in enumerate(names)]
    for index in range(6):
        source["battlefield"].append(
            card(800 + index, "Cadet", 2, is_tapped=False, turn_entered_battlefield=9)
        )
        source["battlefield"].append(
            card(850 + index, "Theorix Metamage", 1, is_tapped=False, turn_entered_battlefield=9)
        )
    for index in range(4):
        source["battlefield"].append(
            card(880 + index, "Mountain", 1, is_tapped=False, turn_entered_battlefield=3)
        )
        source["battlefield"].append(
            card(890 + index, "Island", 1, is_tapped=False, turn_entered_battlefield=3)
        )
    return source


@pytest.mark.parametrize("name", [*FIXTURES, "crowded"])
def test_real_and_crowded_boards_finish_inside_the_work_budget(name):
    # The deterministic form of "real boards search in ~15 ms": none exhausts the work
    # budget (2-154 nodes against WORK_BUDGET); the CPU-time target is checked on the
    # slowest real boards (test_the_slowest_real_boards_stay_within_the_latency_target).
    result = _search(_crowded() if name == "crowded" else FIXTURES[name])
    assert not result.bounded and not result.truncated, result.stats()


@pytest.mark.search_latency
def test_worst_case_is_cut_off_by_the_deadlines():
    # One run at production limits: the work budget (or, on a loaded machine, the
    # 350 ms wall-clock cap) stops the search, and CPU time never exceeds wall time.
    from tests.strategic_states import latency_bound

    model = build_board_model(_worst_case())
    results = []
    elapsed = _fastest_ms(lambda: results.append(search_lines(model, survival=True, lethal_now=False)), 1)
    assert elapsed < latency_bound(400)
    assert all(result.bounded or result.truncated for result in results)
    json.dumps([line.as_payload() for line in results[-1].lines])


def test_hard_deadline_returns_the_baseline_at_worst():
    result = _search(G1_T12, hard_ms=0.0)
    assert result.truncated and result.best is result.baseline and result.lines == [result.baseline]
    assert not result.exact_first_attack and not result.all_dead_at_first
    assert len(result.to_projections()) == 3


def test_soft_deadline_finishes_the_rest_greedily():
    result = _search(G1_T12, soft_ms=0.0)
    assert result.bounded and not result.truncated
    assert not result.exact_first_attack and not result.only_first_attack_survivor
    assert any(not line.complete for line in result.lines)
    assert (result.best.cls, result.best.timing, result.best.v) >= (
        result.baseline.cls,
        result.baseline.timing,
        result.baseline.v,
    )


# --- 2026-10-07 review regressions ------------------------------------------------------------


def _plus(source: dict, *, lands: tuple[str, ...] = (), hand: tuple[str, ...] = (), first: int = 900) -> dict:
    """``source`` with untapped basics of ours and cards added to our hand."""
    result = deepcopy(source)
    local = result["local_seat_id"]
    for offset, name in enumerate(lands):
        result["battlefield"].append(
            card(first + offset, name, local, is_tapped=False, turn_entered_battlefield=1)
        )
    for offset, name in enumerate(hand, start=len(lands)):
        result["hand"].append(card(first + offset, name, local))
    return result


def _aimed(result, spell: str) -> set[str]:
    """Every target ``spell`` is aimed at in any line's steps."""
    return {
        target
        for line in _all_lines(result)
        for step in line.steps
        for name, target in step.targets
        if name == spell
    }


def test_restricted_removal_only_hits_legal_targets():
    # Surgical Precision kills only toughness >= 4: Heartstring Puller is a 3/1.
    result = _search(_plus(G1_T14, lands=("Plains",), hand=("Surgical Precision",)))
    assert "Heartstring Puller" not in _aimed(result, "Surgical Precision")
    assert result.best.cls == DEAD  # no fake survival from a free kill
    # Your Fate Ends Here needs mana value >= 3: never the 0-cost Cadet token.
    fate = _search(_plus(G1_T12_AFTER_VOLUME, lands=("Plains",), hand=("Your Fate Ends Here",)))
    assert "Cadet" not in _aimed(fate, "Your Fate Ends Here")
    # A fight needs a creature of ours (G1_T12: we have none) whose power reaches the target.
    prey = {"type_line": "Sorcery", "mana_cost": "{G}", "card_types": ["CardType_Sorcery"],
            "oracle_text": "Target creature you control fights target creature you don't control."}  # fmt: skip
    source = deepcopy(G1_T12)
    source["hand"].append({**card(990, "Unsummon", 1), "name": "Prey Upon", **prey})
    assert _aimed(_search(source), "Prey Upon") <= {"Cadet", "Paradox Shaper", "Fatehold Chronologist"}
    assert not any(step.targets for step in _search(source).best.steps[:1])
    charm = _search(_plus(G1_T12_AFTER_VOLUME, lands=("Plains",), hand=("Vigorbloom Charm",)))
    assert "hold Vigorbloom Charm" not in charm.best.steps[0].text()


def test_hexproof_creatures_are_never_targeted():
    # BUG_180436 moved to our turn 23 at 20 life: Ruric Thar has hexproof (bridge keywords).
    source = deepcopy(BUG_180436)
    source["turn"].update(turn_number=23, active_player=1, priority_player=1)
    for player in source["players"]:
        player["life_total"] = 20 if player["seat_id"] == 1 else player["life_total"]
    for entry in source["battlefield"]:
        entry["is_tapped"] = False if entry["controller_seat_id"] == 1 else entry["is_tapped"]
    source["hand"].append(bridge_card(990, 106283, "Extended Absence", 1, "hand"))
    result = _search(source)
    assert "Ruric Thar, Magecrusher" not in _aimed(result, "Extended Absence")
    assert _aimed(result, "Extended Absence")  # another creature still gets exiled


@pytest.mark.parametrize("name", ["Gideon's Memorial", "Identity Echo", "Way of the Warlord"])
def test_a_permanents_activated_or_granted_removal_is_not_cast_removal(name):
    color = {"Gideon's Memorial": "Plains"}.get(name, "Mountain")
    result = _search(_plus(G1_T12_AFTER_VOLUME, lands=(color,), hand=(name,)))
    assert not _aimed(result, name)
    assert result.best.steps[0].targets == ()
    t14 = _search(_plus(G1_T14, lands=(color,), hand=(name,)))
    assert t14.best.cls == DEAD  # without the card the honest result is dead too


def test_additional_costs_and_life_payments_are_paid():
    # Silence the Echo: {1}{B} plus "pay {3}" (the sacrifice is not modelled): 5 mana, not 2.
    model = build_board_model(_plus(G1_T14, lands=("Swamp",), hand=("Silence the Echo",)))
    assert next(s for s in model.spells if s.name == "Silence the Echo").mana_value == 5
    result = _search(_plus(G1_T14, lands=("Swamp",), hand=("Silence the Echo",)))
    assert not any(
        {"Archive Arbiter", "Silence the Echo"} <= set(line.steps[0].casts)
        for line in _all_lines(result)
        if line.steps
    )
    # Vraska's Final Mercy costs 2 life: at 2 life it is never cast.
    source = state(
        turn=10, active=1, phase="Phase_Main1", step="", life={1: 2, 2: 20}, lands_played={1: 1, 2: 0},
        library=20, opponent_hand=1,
        battlefield=[(10, "Island", 1, False, 1), (11, "Island", 1, False, 2), (12, "Swamp", 1, False, 3),
                     (13, "Swamp", 1, False, 4), (20, "Theorix Metamage", 1, False, 5), (30, "Cadet", 2, False, 7),
                     (31, "Cadet", 2, False, 7)],
        hand=[(40, "Vraska's Final Mercy")], graveyard=[],
    )  # fmt: skip
    mercy = _search(source)
    assert not any("Vraska's Final Mercy" in step.casts for line in _all_lines(mercy) for step in line.steps)
    # At 6 life it can be cast, and the 2 life is paid.
    rich = deepcopy(source)
    rich["players"][0]["life_total"] = 6
    paid = _search(rich)
    cast_line = next(
        line for line in _all_lines(paid) if line.steps and "Vraska's Final Mercy" in line.steps[0].casts
    )
    assert cast_line.steps[0].life_after is None or cast_line.steps[0].life_after <= 4


def _theorix_charm_during_their_attack(step: str) -> tuple[dict, object]:
    source = deepcopy(G3_T10_BLOCKS)
    source["turn"]["step"] = step
    source.pop("decision_context", None)
    source["players"][0]["life_total"] = 4
    source["battlefield"] = [c for c in source["battlefield"] if c["instance_id"] not in (256, 302)]
    source["stack"] = [card(995, "Theorix Charm", 1)]
    texts = [
        "Counter target noncreature spell unless its controller pays {o2}.",
        "Target creature gets -2/-2 until end of turn.",
        "Mill three cards, then draw a card.",
    ]
    meta = {"actionType": "CastingTimeOption", "choiceKind": "modal", "requestClass": "CastingTimeOption_ModalRequest",
            "childIndex": 0, "sourceId": 995, "min": 1, "max": 1}  # fmt: skip
    menu = [
        (f"idx:{i}", f"Mode {i + 1}: {text}", {**meta, "label": f"Mode {i + 1}", "optionIndex": i})
        for i, text in enumerate(texts)
    ]
    return source, modal_decision(menu, (995, 1))


def test_a_mode_that_removes_an_attacker_during_their_attack_stops_its_damage():
    source, decision = _theorix_charm_during_their_attack("Step_DeclareAttack")
    comparison = compare_modes(source, decision)
    assert comparison is not None
    lives = {oid: line.now_life for oid, line in comparison.lines.items()}
    assert lives["idx:1"] > 0 >= lives["idx:0"]  # -2/-2 on an attacker: it no longer deals damage
    assert comparison.lines["idx:1"].cls != DEAD or comparison.lines["idx:1"].dead_at > 1


def test_flash_blockers_cannot_join_blocks_already_being_declared():
    duelist = bridge_card(904, 106255, "Divining Duelist", 1, "hand")
    lands = [card(901 + i, name, 1, is_tapped=False, turn_entered_battlefield=2)
             for i, name in enumerate(("Swamp", "Island", "Swamp"))]  # fmt: skip
    blocks = deepcopy(G3_T10_BLOCKS)
    blocks["battlefield"] = [c for c in blocks["battlefield"] if c["instance_id"] != 256] + lands
    blocks["players"][0]["life_total"] = 2
    blocks["hand"].append(duelist)
    locked = _search(blocks)
    assert locked.dead_now and locked.dead_in == 1  # Step_DeclareBlock: blocks come before our priority
    before_blocks = deepcopy(blocks)
    before_blocks["turn"]["step"] = "Step_DeclareAttack"
    before_blocks.pop("decision_context", None)
    assert not _search(before_blocks).dead_now  # cast in declare attackers, the Duelist blocks
    # The unmodified fixture: the flash body changes no root block variant.
    plain = deepcopy(G3_T10_BLOCKS)
    flashy = deepcopy(G3_T10_BLOCKS)
    flashy["battlefield"] += lands
    flashy["hand"].append(duelist)

    def roots(source):
        return {line.block: line.now_life for line in _search(source).lines if line.steps}

    assert roots(flashy).get("crackback") == roots(plain).get("crackback")


def test_threshold_cast_conditions_are_respected():
    proft = bridge_card(991, 106480, "Proft, Sinister Mastermind", 2, "hand")
    source = deepcopy(BUG_174855)
    source["hand"].append(proft)
    model = build_board_model(source)
    assert model.our_graveyard == 6
    result = _search(source)
    assert not any(
        "Proft, Sinister Mastermind" in step.casts for line in _all_lines(result) for step in line.steps
    )
    assert all("Proft, Sinister Mastermind" not in step.castable for step in result.best.steps)
    seven = deepcopy(source)
    seven["graveyard"].append(bridge_card(992, 106279, "Break Under Pressure", 2, "graveyard"))
    assert build_board_model(seven).our_graveyard == 7
    assert any("Proft, Sinister Mastermind" in step.castable for step in _search(seven).best.steps)


def test_our_first_strike_damage_is_not_dealt_twice():
    source = state(
        turn=10, active=1, phase="Phase_Combat", step="Step_FirstStrikeDamage", life={1: 20, 2: 2},
        lands_played={1: 1, 2: 0}, library=20, opponent_hand=1,
        battlefield=[(10, "Island", 1, True, 1), (20, "Theorix Metamage", 1, True, 5), (30, "Cadet", 2, True, 7)],
        hand=[], graveyard=[],
    )  # fmt: skip
    source = amend(source, {20: {"is_attacking": True, "keywords": ["first strike"]}})
    result = _search(source)
    assert not (result.best.cls == WIN and result.best.win_turn == 10)
    assert result.posture != "lethal"


def test_typed_landcycling_fetches_its_own_basic():
    source = deepcopy(BUG_135027)
    for entry in source["hand"]:
        if entry["name"] == "Undulating Witness":
            entry["oracle_text"] = entry["oracle_text"].replace("Basic landcycling", "Forestcycling")
    result = _search(source)
    fetched = {
        land.name for line in _all_lines(result) if line._leaf is not None for land in line._leaf.lands
    }
    played = {step.land for line in _all_lines(result) for step in line.steps if step.land}
    assert "Island" not in fetched | played and "Forest" in played


def test_our_creature_spell_on_the_stack_enters_before_their_attack():
    model = build_board_model(G1_T14_ON_STACK)
    assert [body["name"] for body in model.our_stack_bodies] == ["Archive Arbiter"]
    with_stack = _search(G1_T14_ON_STACK)
    gone = deepcopy(G1_T14_ON_STACK)
    gone["stack"] = []
    without = _search(gone)
    assert with_stack.best.lives()[0] > without.best.lives()[0]  # the 4/4 flier blocks


def test_any_target_burn_can_go_face_for_lethal():
    shock = {"type_line": "Instant", "mana_cost": "{R}", "card_types": ["CardType_Instant"],
             "oracle_text": "Shock deals 2 damage to any target."}  # fmt: skip
    source = state(
        turn=10, active=1, phase="Phase_Main1", step="", life={1: 3, 2: 2}, lands_played={1: 1, 2: 0},
        library=20, opponent_hand=1,
        battlefield=[(10, "Mountain", 1, False, 2), (11, "Mountain", 1, False, 4), (12, "Mountain", 1, False, 6),
                     (20, "Heartstring Puller", 2, False, 7), (21, "Cadet", 2, False, 7)],
        hand=[], graveyard=[],
    )  # fmt: skip
    source["hand"].append({**card(30, "Unsummon", 1), "name": "Shock", **shock})
    result = _search(source)
    assert result.best.cls == WIN and result.best.win_turn == 10 and result.posture == "lethal"
    assert ("Shock", "opponent") in result.best.steps[0].targets
    assert result.first_action[("cast", 30, None)].cls == WIN


def test_restricted_search_is_deterministic_and_bounded_by_work_not_time(monkeypatch):
    from types import SimpleNamespace

    from tests.strategic_states import SLOW_212608

    from arenamcp import line_search_moves

    model = build_board_model(deepcopy(SLOW_212608))
    first = search_lines(model, survival=False, lethal_now=False, hard_ms=1e9)
    assert first.bounded and not first.truncated
    # A machine 1000x slower: every clock read is 50 ms later. Only the hard cap is a
    # clock, so the soft limit (the work budget) stops the search in the same place.
    ticks = iter(range(10**9))
    slow = SimpleNamespace(perf_counter=lambda: next(ticks) * 0.05)
    monkeypatch.setattr(line_search_moves, "time", slow)
    monkeypatch.setattr("arenamcp.line_search.time", slow)
    second = search_lines(model, survival=False, lethal_now=False, hard_ms=1e9)
    assert second.bounded and not second.truncated and second.elapsed_ms > first.elapsed_ms
    assert (second.nodes, second.combats) == (first.nodes, first.combats)
    assert [line.summary() for line in second.lines] == [line.summary() for line in first.lines]


def test_hand_order_never_changes_the_pick():
    source = _plus(G1_T12, lands=("Island", "Island", "Forest"), hand=("Theorix Metamage", "Unsummon"))
    reference = _search(source)
    for order in (list(reversed(source["hand"])), source["hand"][2:] + source["hand"][:2]):
        permuted = deepcopy(source)
        permuted["hand"] = deepcopy(order)
        result = _search(permuted)
        assert result.best.summary() == reference.best.summary()
        assert result.baseline.summary() == reference.baseline.summary()
    content = [(line.block, line.steps[0].sig) for line in reference.lines if line.steps]
    assert len(content) == len(set(content))
    # The baseline's T step is one of the search's own groups, so close calls keep it.
    assert any(line.first_sig == reference.baseline.first_sig for line in reference.lines)


def test_compare_modes_runs_no_line_search_of_its_own_and_splits_the_budget(monkeypatch):
    def refuse(_state):
        raise AssertionError("compare_modes must not run the assessment's search")

    monkeypatch.setattr(ba, "assess", refuse)
    from arenamcp import line_search as ls

    budgets: list[int] = []
    original = ls._Search.__init__

    def record(self, *args, **kwargs):
        original(self, *args, **kwargs)
        budgets.append(self.budget)

    monkeypatch.setattr(ls._Search, "__init__", record)
    comparison = compare_modes(
        deepcopy(G1_T14_MODE_STATE), modal_decision(G1_T14_MODE_MENU, G1_T14_MODE_REQUEST_ID)
    )
    assert comparison is not None and comparison.complete
    assert len(budgets) >= 2 and len(set(budgets)) == 1  # every mode gets the same depth


def test_the_kill_switch_also_stops_mode_comparisons(monkeypatch):
    monkeypatch.setenv("ARENAMCP_LINE_SEARCH", "0")
    decision = modal_decision(G1_T14_MODE_MENU, G1_T14_MODE_REQUEST_ID)
    assert compare_modes(deepcopy(G1_T14_MODE_STATE), decision) is None


@pytest.mark.parametrize("name", ["SLOW_212608", "SLOW_202111"])
@pytest.mark.search_latency
def test_the_slowest_real_boards_stay_within_the_latency_target(name, unlimited_search_deadline):
    from tests import strategic_states

    source = getattr(strategic_states, name)
    stats: list[dict] = []

    def run() -> None:
        ba._CACHE.clear()
        stats.append(dict(ba.assess(deepcopy(source)).search_stats))

    # The deterministic part: the work budget, not the clock, decides where the search
    # stops. Both boards exhaust it (bounded), none ever reaches the 350 ms hard cap
    # (truncated), and every run does the same work.
    elapsed = strategic_states.cpu_ms(run)
    assert all(s["bounded"] and not s["truncated"] for s in stats), stats
    assert len({(s["nodes"], s["combats"]) for s in stats}) == 1, stats
    # The clock: process CPU time, GC off, best of five (``cpu_ms``) against the search's
    # soft deadline tier (its budget is the 120 ms default; real boards aim under 50 ms:
    # these two take ~41 and ~51 ms on an idle M-series core since the crackback-aware
    # opponent policy), with headroom only while the machine is busy (under sustained
    # load every run lands on slower cores alike: 67-99 ms in review).
    assert elapsed < strategic_states.latency_bound(80), elapsed


# --- casts the search used to value as nothing (review 2026-10-07) --------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("create two 3/1 red elemental creature tokens with haste.", [(2, 3, 1, ("haste",), "Elemental token")]),
        ("when this creature enters, create a 2/2 colorless wizard soldier creature token named cadet.",
         [(1, 2, 2, (), "Cadet")]),
        ("create a 1/1 colorless thopter artifact creature token with flying.",
         [(1, 1, 1, ("flying",), "Thopter token")]),
        ("create three 1/1 red goblin creature tokens. they gain haste until end of turn.",
         [(3, 1, 1, ("haste",), "Goblin token")]),
        ("•create a 4/4 green beast creature token.", [(1, 4, 4, (), "Beast token")]),
        ("create a food token.", []),
        ("draw a card.", []),
        ("create x 1/1 white soldier creature tokens.", None),
        ("create a token that's a copy of target creature you control.", None),
        ("create two 3/1 red elemental creature tokens with haste. exile them at the beginning of the next end step.",
         None),
        ("if you control a wizard, create a 2/2 blue wizard creature token.", None),
        ("create a 1/1 white spirit creature token for each creature that died this turn.", None),
        ("create a 2/2 black zombie creature token that's tapped and attacking.", None),
    ],
)  # fmt: skip
def test_token_specs_read_printed_tokens_and_nothing_else(text, expected):
    from arenamcp.line_search_moves import token_specs

    assert token_specs(text) == expected


def test_a_noncreature_token_maker_gets_its_tokens_and_finds_the_lethal_line():
    from tests.strategic_states import HASTE_TOKENS_LETHAL

    # Two hasty 3/1s are exactly lethal (they are at 6, the Giant is tapped); the search
    # scored the token maker as doing nothing and called Grizzly Bears the only line.
    result = _search(HASTE_TOKENS_LETHAL)
    t = result.best.steps[0]
    assert result.best.cls == WIN and result.best.win_turn == 10 and result.posture == "lethal"
    assert t.casts == ("Elemental Uprising",) and t.attack == ("Elemental token", "Elemental token")
    assert result.first_action[("cast", 501, None)].win_at == 1
    assert result.first_action[("cast", 502, None)].score < result.best.score  # the Bears first


def test_a_token_maker_blocks_on_their_turn():
    from tests.strategic_states import mountain_board

    # At 3 life vs an untapped Hill Giant and Gray Ogre: the 4/4 token walls the Giant.
    source = mountain_board(
        life=3, their_life=20, mountains=3,
        theirs=[(410, "Hill Giant", 2, False, 5), (413, "Gray Ogre", 2, False, 7)],
        hand=[(501, "Beast Summons"), (502, "Grizzly Bears")],
    )  # fmt: skip
    result = _search(source)
    assert result.best.steps[0].casts == ("Beast Summons",) and result.best.cls == ALIVE
    assert result.first_action[("cast", 502, None)].cls == DEAD


def test_a_creatures_enters_trigger_removes_their_best_attacker():
    from tests.strategic_states import ENTERS_REMOVAL

    result = _search(ENTERS_REMOVAL)
    t = result.best.steps[0]
    assert t.casts == ("Chupacabra",) and t.targets == (("Chupacabra", "Sky Knight"),)
    assert result.best.cls == ALIVE and result.best.lives()[0] == 4
    assert result.first_action[("cast", 502, None)].score < result.best.score  # the reach blocker first


def test_a_creature_whose_enters_trigger_finds_no_target_still_enters():
    from tests.strategic_states import ENTERS_REMOVAL

    source = amend(ENTERS_REMOVAL, cards={410: {"keywords": ["flying", "hexproof"]}})
    source["battlefield"] = [c for c in source["battlefield"] if c["instance_id"] != 413]
    result = _search(source)
    chupacabra = result.first_action[("cast", 501, None)]
    assert "Chupacabra" in chupacabra.steps[0].casts and not chupacabra.steps[0].targets


def test_unmodelled_effect_names_what_the_search_cannot_value():
    from arenamcp.line_search_moves import unmodelled_effect

    pinger = {
        "name": "Test Raider",
        "type_line": "Creature — Goblin",
        "mana_cost": "{2}{R}",
        "power": 2,
        "toughness": 2,
        "oracle_text": "Whenever this creature attacks, it deals 1 damage to each opponent.",
    }
    fighter = {
        "name": "Test Brawler",
        "type_line": "Creature — Beast",
        "mana_cost": "{3}{G}",
        "power": 4,
        "toughness": 4,
        "oracle_text": "When this creature enters, it fights target creature you don't control.",
    }
    lifelinker = {"name": "Test Cleric", "type_line": "Creature — Cleric", "mana_cost": "{1}{W}", "power": 1,
                  "toughness": 1, "oracle_text": "When this creature enters, you gain 3 life."}  # fmt: skip
    assert unmodelled_effect(card(1, "Elemental Uprising", 1)) == ""
    assert unmodelled_effect(card(2, "Beast Summons", 1)) == ""
    assert unmodelled_effect(card(3, "Beast Charm", 1)) == ""  # both modes are modelled
    assert unmodelled_effect(card(4, "Chupacabra", 1)) == ""
    assert unmodelled_effect(card(5, "Heartstring Puller", 1)) == ""  # its enters token
    assert unmodelled_effect(card(6, "Archive Arbiter", 1)) == ""  # its gain-4 mode is modelled
    assert unmodelled_effect(lifelinker) == ""
    assert unmodelled_effect(card(7, "Elemental Surge", 1)) == "its tokens"  # exiled at end of turn
    # A fixed ping to players on attack is modelled since 2026-10-19 (ledger #19, Hired Claw:
    # ``line_search_moves.attack_pings``); an attack trigger that does anything else is not.
    assert unmodelled_effect(pinger) == ""
    pumper = {**pinger, "oracle_text": "Whenever this creature attacks, it gets +2/+0 until end of turn."}
    assert unmodelled_effect(pumper) == "its triggered ability"
    scaled = {
        **pinger,
        "oracle_text": "Whenever this creature attacks, it deals damage equal to its power to each opponent.",
    }
    assert unmodelled_effect(scaled) == "its triggered ability"
    assert unmodelled_effect(fighter) == "its triggered ability"
    draw = {
        "name": "Test Study",
        "type_line": "Sorcery",
        "mana_cost": "{2}{R}",
        "oracle_text": "Draw two cards.",
    }
    assert unmodelled_effect(draw) == ""  # card draw changes nothing the search values
    assert unmodelled_effect(card(8, "Grizzly Bears", 1)) == ""
    assert unmodelled_effect(card(9, "Unsummon", 1)) == ""  # bounce
    assert unmodelled_effect(card(10, "Splinter Twin", 1))  # an aura granting a copy ability
    assert unmodelled_effect(None) == "" and unmodelled_effect({}) == ""
    assert unmodelled_effect(card(8, "Seismic Jolt", 1)) == "a combat trick"
    assert unmodelled_effect(card(9, "Pacifism", 1)) and unmodelled_effect(card(10, "Splinter Twin", 1))
    assert (
        unmodelled_effect(card(11, "Island", 1)) == ""
        and unmodelled_effect(card(12, "Countersculpt", 1)) == ""
    )
    assert unmodelled_effect(None) == "" and unmodelled_effect({}) == ""


def _beast_charm_on_the_stack() -> tuple[dict, object]:
    """Our T10 Main1 at 2 life, four tapped Plains, Beast Charm on the stack; their untapped Hill Giant."""
    source = state(
        turn=10, active=1, phase="Phase_Main1", step="", life={1: 2, 2: 20}, lands_played={1: 1, 2: 0},
        library=20, opponent_hand=0,
        battlefield=[*((401 + i, "Plains", 1, True, 2 + 2 * i) for i in range(4)), (410, "Hill Giant", 2, False, 5),
                     (411, "Mountain", 2, False, 1)],
        hand=[], graveyard=[],
    )  # fmt: skip
    source["stack"] = [card(500, "Beast Charm", 1)]
    meta = {"actionType": "CastingTimeOption", "choiceKind": "modal", "childIndex": 0, "sourceId": 500,
            "min": 1, "max": 1}  # fmt: skip
    menu = [
        ("idx:0", "Mode 1: Create a 4/4 green Beast creature token.", {**meta, "optionIndex": 0}),
        ("idx:1", "Mode 2: You gain 3 life.", {**meta, "optionIndex": 1}),
    ]
    return source, modal_decision(menu, (500, 600))


def test_a_token_mode_is_valued_by_the_mode_comparison():
    source, decision = _beast_charm_on_the_stack()
    comparison = compare_modes(deepcopy(source), decision)
    assert comparison is not None and comparison.complete and not comparison.contingent
    assert comparison.modes["idx:0"] != "other" and comparison.modes["idx:1"] == "gain 3 life"
    assert comparison.lines["idx:0"].cls == ALIVE  # the Beast blocks the Giant every turn
    assert comparison.lines["idx:1"].cls == DEAD


# --- plans that note a mode (I3) --------------------------------------------------------------


def _t14_plan(cast_entry: str, **extra) -> list[dict]:
    return [{"label": "T", "land": "Island", "cast": [cast_entry], "attack": "none", **extra}]


@pytest.mark.parametrize(
    "entry",
    [
        "Archive Arbiter (choose: gain 4 life)",
        "Archive Arbiter (gain 4 life)",
        "Archive Arbiter (choose: You gain 4 life.)",
    ],
)
def test_a_plan_noting_the_lifegain_mode_replays_it(entry):
    result = _search(G1_T14)
    evaluation = evaluate_plan(result, _t14_plan(entry), G1_T14)
    t = evaluation.line.steps[0]
    assert t.modes == (("Archive Arbiter", "gain 4 life"),)
    assert evaluation.line.dead_at != 1 and t.life_after == 2  # survives T15 at 2
    assert evaluation.issues == [] and evaluation.unmodelled == []


@pytest.mark.parametrize(
    "plan",
    [
        _t14_plan("Archive Arbiter (choose: destroy target noncreature, nonland permanent)"),
        _t14_plan("Archive Arbiter (choose: destroy target noncreature, nonland…)"),
        _t14_plan(
            "Archive Arbiter", modes={"Archive Arbiter": "Destroy target noncreature, nonland permanent."}
        ),
    ],
)
def test_a_plan_noting_the_destroy_mode_replays_it_not_the_best_mode(plan):
    # The replay used to pick the mode worth most (gain 4) whatever the plan said.
    result = _search(G1_T14)
    evaluation = evaluate_plan(result, plan, G1_T14)
    t = evaluation.line.steps[0]
    assert t.modes == (("Archive Arbiter", "destroy target noncreature, nonland permanent"),)
    assert evaluation.line.dead_turn == 15
    (note,) = evaluation.unmodelled  # the destroy mode's effect is not modelled: no verdict
    assert note.startswith("T: Archive Arbiter (choose: ") and note.endswith("): mode not modelled")


def test_a_plan_without_a_note_replays_the_mode_worth_most():
    result = _search(G1_T14)
    evaluation = evaluate_plan(result, _t14_plan("Archive Arbiter"), G1_T14)
    assert evaluation.line.steps[0].modes == (("Archive Arbiter", "gain 4 life"),)
    assert evaluation.unmodelled == []


def test_a_plan_noting_a_target_aims_there():
    shock = {"type_line": "Instant", "mana_cost": "{R}", "card_types": ["CardType_Instant"],
             "oracle_text": "Shock deals 2 damage to any target."}  # fmt: skip
    source = state(
        turn=10, active=1, phase="Phase_Main1", step="", life={1: 3, 2: 2}, lands_played={1: 1, 2: 0},
        library=20, opponent_hand=1,
        battlefield=[(10, "Mountain", 1, False, 2), (11, "Mountain", 1, False, 4), (12, "Mountain", 1, False, 6),
                     (20, "Heartstring Puller", 2, False, 7), (21, "Cadet", 2, False, 7)],
        hand=[], graveyard=[],
    )  # fmt: skip
    source["hand"].append({**card(30, "Unsummon", 1), "name": "Shock", **shock})
    result = _search(source)
    face = evaluate_plan(result, [{"label": "T", "cast": ["Shock (on opponent)"], "attack": "none"}], source)
    assert face.line.cls == WIN and face.line.steps[0].targets == (("Shock", "opponent"),)
    cadet = evaluate_plan(result, [{"label": "T", "cast": ["Shock (on Cadet)"], "attack": "none"}], source)
    assert cadet.line.steps[0].targets == (("Shock", "Cadet"),)


def test_a_plan_casting_an_unmodelled_card_says_so():
    from tests.strategic_states import HASTE_TOKENS_UNREAD

    result = _search(HASTE_TOKENS_UNREAD)
    plan = [{"label": "T", "land": "", "cast": ["Elemental Surge"], "attack": "all"}]
    evaluation = evaluate_plan(result, plan, HASTE_TOKENS_UNREAD)
    assert evaluation.unmodelled == ["T: Elemental Surge (its tokens)"]
    # The search never casts a card it values as nothing: the replay leaves it out, and says so.
    assert evaluation.line.steps[0].casts == ()
    assert "T: Elemental Surge is not modelled" in evaluation.issues


# --- second review 2026-10-07: what an enters trigger, an X spell or a mode note really does -----


def _vraska_board(**kwargs):
    """Our T10 Main1: two Swamps and two Forests untapped (four lands: Vraska's trigger needs six)."""
    from tests.strategic_states import land_board

    return land_board(
        lands=["Swamp", "Swamp", "Forest", "Forest"], hand=[(501, "Vraska, the Cutting Glare")], **kwargs
    )


def test_a_conditional_enters_trigger_is_not_applied():
    # Vraska destroys only with six or more lands: at four the cast is a 4/4 deathtouch body.
    # The search used to destroy their flier and swing for lethal on T10.
    source = _vraska_board(
        life=20, their_life=6, theirs=[(410, "Sky Knight", 2, False, 5)],
        ours=[(420, "Hill Giant", 1, False, 3), (421, "Hill Giant", 1, False, 3)],
    )  # fmt: skip
    result = _search(source)
    assert not any(step.targets for line in _all_lines(result) for step in line.steps)
    assert result.best.win_turn != 10
    assert unmodelled_effect(card(1, "Vraska, the Cutting Glare", 1)) == "its triggered ability"


def test_a_reflexive_enters_trigger_is_not_applied():
    # "You may discard a card. When you do, ... 2 damage to any target": with an empty hand
    # beside it there is nothing to discard. The search used to burn them out from 2.
    from tests.strategic_states import land_board

    source = land_board(
        life=20, their_life=2, lands=["Mountain"] * 5, theirs=[(410, "Sky Knight", 2, False, 5)],
        hand=[(501, "Tether Technician")],
    )  # fmt: skip
    result = _search(source)
    assert not (result.best.cls == WIN and result.best.win_turn == 10)  # (the 4/5 body attacks later)
    assert not any(step.targets for line in _all_lines(result) for step in line.steps)
    assert unmodelled_effect(card(1, "Tether Technician", 1)) == "its triggered ability"


@pytest.mark.parametrize("name", ["Greenhouse Propagator", "Corpse Knight", "Soul Warden"])
def test_a_trigger_on_another_creature_entering_does_nothing_when_cast(name):
    from arenamcp.board_assessment import _cast_text

    text = _cast_text(card(1, name, 1))
    assert "gain" not in text and "loses" not in text
    assert unmodelled_effect(card(1, name, 1)) == "its triggered ability"
    # The card's own trigger, and one that also fires for others, still act on casting.
    assert "destroy target creature" in _cast_text(card(2, "Chupacabra", 1))
    vaultborn = {"name": "Test Tyrant", "type_line": "Creature — Dinosaur", "mana_cost": "{5}{G}{G}",
                 "power": 6, "toughness": 6, "oracle_text": "Whenever this creature or another creature you "
                 "control with power 4 or greater enters, you gain 3 life and draw a card."}  # fmt: skip
    assert "you gain 3 life" in _cast_text(vaultborn)
    assert unmodelled_effect(vaultborn) == "its triggered ability"  # its later triggers are not modelled


def test_corpse_knight_is_not_lethal_from_one_life():
    from tests.strategic_states import land_board

    source = land_board(
        life=20, their_life=1, lands=["Plains", "Swamp"], theirs=[], hand=[(501, "Corpse Knight")]
    )
    result = _search(source)
    assert not (result.best.cls == WIN and result.best.win_turn == 10) and result.posture != "lethal"
    assert result.first_action[("cast", 501, None)].steps[0].opp_life_after in (None, 1)


def test_greenhouse_propagator_gains_no_life_when_cast():
    from tests.strategic_states import land_board

    source = land_board(
        life=4, their_life=20, lands=["Forest"] * 3, theirs=[(410, "Sky Knight", 2, False, 5)],
        hand=[(501, "Greenhouse Propagator")],
    )  # fmt: skip
    result = _search(source)
    assert all(line.dead_at == 1 for line in _all_lines(result))  # the flier kills us on T11


def test_hushbringer_turns_off_an_enters_trigger():
    from tests.strategic_states import BUG_212848

    # Their Hushbringer: Vaultborn Tyrant's life gain never happens, so no line survives.
    result = _search(BUG_212848)
    assert all(line.cls == DEAD and line.dead_at == 1 for line in _all_lines(result))
    hushless = deepcopy(BUG_212848)
    for entry in hushless["battlefield"]:
        if entry["name"] == "Hushbringer":
            entry["oracle_text"] = "Flying\nLifelink"
        if entry["name"] == "Queza, Augur of Agonies":
            # Its draw drain is in their clock since ledger #133 and kills us on T21 at 1 life whatever
            # the Tyrant gains (test_drain_engines_20261019); this test is about Hushbringer.
            entry["oracle_text"] = ""
    assert any(line.cls != DEAD for line in _all_lines(_search(hushless)))


def test_a_cast_the_search_cannot_value_never_enters_a_line():
    # Seismic Jolt (+3/+0, no creature of ours) had a 1.0 placeholder value: it tied with
    # holding it and won the tiebreak, "Island + Seismic Jolt; then Archive Arbiter".
    source = deepcopy(G1_T12_AFTER_VOLUME)
    source["hand"].append(card(990, "Seismic Jolt", 1))
    result = _search(source)
    assert all("Seismic Jolt" not in step.casts for line in _all_lines(result) for step in line.steps)
    assert ("cast", 990, None) not in result.first_action
    assert "Seismic Jolt" in result.best.steps[0].castable  # still listed as castable
    assert result.best.steps[0].text() == "Island"


def test_unmodelled_effect_calls_an_aura_its_effect_and_reads_x_spells():
    assert unmodelled_effect(card(1, "Pacifism", 1)) == "its effect"  # removal, not a combat trick
    assert unmodelled_effect(card(2, "Arrest U", 1)) == "its effect"
    assert unmodelled_effect(card(3, "Seismic Jolt", 1)) == "a combat trick"
    assert unmodelled_effect(card(4, "Volcanic Spray", 1)) == "its X cost"
    assert unmodelled_effect(card(5, "Stroke U", 1)) == ""  # X card draw
    assert unmodelled_effect(card(6, "Mind Twist", 1)) == ""  # X discard


@pytest.mark.parametrize(
    "entry",
    [
        "Archive Arbiter (gain life)",
        "Archive Arbiter (lifegain)",
        "Archive Arbiter (+4 life)",
        "Archive Arbiter (choose: mode 2)",
        "Archive Arbiter (choose: Mode 2: You gain 4 life.)",
    ],
)
def test_a_mode_note_in_other_words_still_names_the_mode(entry):
    result = _search(G1_T14)
    evaluation = evaluate_plan(result, _t14_plan(entry), G1_T14)
    t = evaluation.line.steps[0]
    assert t.modes == (("Archive Arbiter", "gain 4 life"),) and t.life_after == 2
    assert evaluation.issues == [] and evaluation.unmodelled == []


def test_a_note_naming_the_destroy_target_replays_the_destroy_mode():
    # The game was lost on "destroy Splinter Twin": the replay judged it as gain 4 life.
    result = _search(G1_T14)
    evaluation = evaluate_plan(result, _t14_plan("Archive Arbiter (destroy Splinter Twin)"), G1_T14)
    assert evaluation.line.steps[0].modes == (
        ("Archive Arbiter", "destroy target noncreature, nonland permanent"),
    )
    assert evaluation.unmodelled == ["T: Archive Arbiter (choose: destroy Splinter Twin): mode not modelled"]


def test_a_note_naming_no_mode_is_reported_not_silently_replaced():
    result = _search(G1_T14)
    evaluation = evaluate_plan(result, _t14_plan("Archive Arbiter (choose: as a flying blocker)"), G1_T14)
    assert evaluation.unmodelled == ["T: Archive Arbiter (choose: as a flying blocker): mode not recognised"]


def test_a_plan_casting_an_x_spell_is_reported_unmodelled():
    from tests.strategic_states import mountain_board

    source = mountain_board(
        life=3, their_life=20, mountains=4, theirs=[(410, "Hill Giant", 2, False, 5)],
        hand=[(501, "Volcanic Spray"), (502, "Grizzly Bears")],
    )  # fmt: skip
    result = _search(source)
    evaluation = evaluate_plan(result, [{"label": "T", "cast": ["Volcanic Spray"], "attack": "none"}], source)
    assert evaluation.unmodelled == ["T: Volcanic Spray (its X cost)"]
    assert "T: Volcanic Spray is not modelled" in evaluation.issues


def test_the_lines_prompt_marks_unmodelled_casts_and_our_pending_choice():
    from tests.strategic_states import BUG_212848

    result = _search(BUG_212848)
    plain = result.prompt_line(320)
    marked = result.prompt_line(320, unmodelled=["Vaultborn Tyrant"], pending=["Test trigger (choose one)"])
    assert "not modelled)" not in plain.removeprefix(
        "LINES (2-turn search, greedy 3rd; their new cards/tricks not modelled)"
    )
    assert "(Vaultborn Tyrant not modelled)" in marked
    assert marked.endswith(" — before our pending Test trigger (choose one) resolves") and len(marked) <= 320


# --- commanders cast from the command zone (Brawl, 2026-10-07) ---------------------------------


def _casts_of(line, name: str) -> list[int]:
    return [step.turn for step in line.steps if name in step.casts]


def test_our_commander_is_cast_from_the_command_zone_once_and_enters_summoning_sick():
    from tests.strategic_states import BRAWL_COMMANDER_SAVES

    # Eight lands: Prosper ({2}{B}{R}) and Mind Stone fit on T and again on T+1, but the
    # commander leaves the command zone when cast: never twice in a line.
    rich = deepcopy(BRAWL_COMMANDER_SAVES)
    rich["battlefield"] += [card(420 + i, name, 1, is_tapped=False, turn_entered_battlefield=3)
                            for i, name in enumerate(["Swamp", "Mountain", "Swamp", "Mountain"])]  # fmt: skip
    result = _search(rich)
    lines = _all_lines(result)
    assert _casts_of(result.best, "Prosper, Tome-Bound") == [10]
    assert all(len(_casts_of(line, "Prosper, Tome-Bound")) <= 1 for line in lines)
    # No haste: it can't attack the turn it is cast.
    for line in lines:
        for step in line.steps:
            assert not ("Prosper, Tome-Bound" in step.casts and "Prosper, Tome-Bound" in step.attack)
    search = result._search
    (commander,) = [hs for hs in search.spells if hs.spell.zone == "command"]
    assert commander.key_iid == 301 and commander.index not in result.best._leaf.hand


def test_the_commander_tax_and_colours_decide_whether_the_lines_cast_it():
    from tests.strategic_states import BRAWL_COMMANDER_SAVES, BRAWL_SECOND_CAST, BRAWL_TAXED_OUT

    assert _casts_of(_search(BRAWL_COMMANDER_SAVES).best, "Prosper, Tome-Bound") == [10]
    taxed = _search(BRAWL_TAXED_OUT)  # {4}{B}{R} with four lands
    assert not any(_casts_of(line, "Prosper, Tome-Bound") for line in _all_lines(taxed))
    assert taxed.best.cls == DEAD and "Prosper, Tome-Bound" not in taxed.best.steps[0].castable
    second = _search(BRAWL_SECOND_CAST)  # six lands pay the taxed second cast
    assert _casts_of(second.best, "Prosper, Tome-Bound") == [10] and second.best.cls == ALIVE
    assert second.best.steps[0].mana == 6
    # Four lands that make no red: the commander's {R} can't be paid.
    no_red = deepcopy(BRAWL_COMMANDER_SAVES)
    for entry in no_red["battlefield"]:
        if entry["name"] == "Mountain" and entry["controller_seat_id"] == 1:
            entry.update(card(entry["instance_id"], "Swamp", 1, turn_entered_battlefield=2))
    assert not any(_casts_of(line, "Prosper, Tome-Bound") for line in _all_lines(_search(no_red)))


def test_a_command_zone_cast_option_maps_to_the_searched_commander():
    from tests.strategic_states import BRAWL_COMMANDER_SAVES, BRAWL_MENU, BRAWL_T7, BRAWL_T7_MENU

    result = _search(BRAWL_COMMANDER_SAVES)
    decision = actions_decision(BRAWL_MENU)
    key = action_key(decision.find("idx:0"), BRAWL_COMMANDER_SAVES)
    assert key == ("cast", 301, None) and key in result.best.first_actions
    assert action_key(decision.find("idx:1"), BRAWL_COMMANDER_SAVES) == ("cast", 501, None)
    # The real T7 menu: the commander's own key, found among the lines' first actions.
    t7 = _search(BRAWL_T7)
    key = action_key(actions_decision(BRAWL_T7_MENU).find("idx:0"), BRAWL_T7)
    assert key == ("cast", 249, None) and t7.first_action[key].steps[0].casts[-1] == "The Notary Hobbits"


def test_the_notary_hobbits_copies_are_unmodelled_and_a_plan_may_cast_the_commander():
    from tests.strategic_states import BRAWL_T7

    # "When The Notary Hobbits enter" (a plural name) is its own enters trigger: copies of itself.
    hobbits = BRAWL_T7["command"][0]
    assert unmodelled_effect(hobbits) == "its tokens"
    result = _search(BRAWL_T7)
    evaluation = evaluate_plan(result, [{"label": "T", "land": "Forest", "cast": ["The Notary Hobbits"]}])
    assert evaluation.issues == [] and _casts_of(evaluation.line, "The Notary Hobbits") == [7]
    assert evaluation.unmodelled == ["T: The Notary Hobbits (its tokens)"]
    # Cast once: a plan casting it again on T+1 finds it gone from the command zone.
    again = evaluate_plan(
        result,
        [
            {"label": "T", "land": "Forest", "cast": ["The Notary Hobbits"]},
            {"label": "T+1", "cast": ["The Notary Hobbits"]},
        ],
    )
    assert again.issues == ["T+1: The Notary Hobbits is not in the command zone (cast earlier)"]


def test_land_drop_adds_the_colour_the_board_lacks_over_a_fifth_copy():
    """Four Forests out, Forest + Mountain in hand, Twinned Vision ({1}{U/R}) in hand.

    Sealed FRA 2026-10-09 07:58: the autopilot played the fifth Forest "toward
    Garruk" (two G pips) and left the red hybrid spell uncastable. A land that
    adds a colour no source makes yet outranks one that only repeats a pip count.
    """
    source = state(
        turn=9, active=1, phase="Phase_Main1", step="", life={1: 20, 2: 17}, lands_played={1: 0, 2: 0},
        library=25, opponent_hand=3,
        battlefield=[(401, "Forest", 1, False, 1), (402, "Forest", 1, False, 3), (403, "Forest", 1, False, 5),
                     (404, "Forest", 1, False, 7), (405, "Sureshot Sower", 1, False, 7), (411, "Mountain", 2, False, 2)],
        hand=[(501, "Twinned Vision"), (502, "Forest"), (503, "Mountain")], graveyard=[],
    )  # fmt: skip
    result = _search(source)
    assert result.best.steps[0].land == "Mountain"
    assert ("land", (frozenset("R"), False)) in result.first_action


def _slickshot_return_attack():
    board = state(
        turn=8,
        active=1,
        phase="Phase_Combat",
        step="Step_DeclareAttack",
        life={1: 6, 2: 14},
        lands_played={1: 1, 2: 0},
        library=25,
        opponent_hand=2,
        battlefield=[(11, "Fatehold Chronologist", 1, False, 4), (20, "Mountain", 2, True, 1)],
        hand=[],
        graveyard=[],
    )
    board["battlefield"][0].update(power=6, toughness=6)
    for iid in (21, 22):
        board["battlefield"].append(
            {
                "name": "Slickshot Show-Off",
                "mana_cost": "{1}{R}",
                "instance_id": iid,
                "controller_seat_id": 2,
                "owner_seat_id": 2,
                "type_line": "Creature — Bird Wizard",
                "power": 1,
                "toughness": 2,
                "is_tapped": True,
                "keywords": ["flying", "haste"],
                "oracle_text": "Flying, haste\nWhenever you cast a noncreature spell, this creature gets +2/+0 until end of turn.",
            }
        )
    return board


def test_two_tapped_slickshots_threaten_lethal_after_one_noncreature_cast(monkeypatch):
    from arenamcp.line_guard import attack_line_guard

    board = _slickshot_return_attack()
    result = _search(board)
    swing = result.first_action[("attack", frozenset({11}))]
    assert swing.steps[0].cast_trigger_lethal
    assert swing.steps[0].life_after == 4  # ordinary visible-board damage stays factual
    assert not result.best.steps[0].attack
    assert not result.best.steps[0].cast_trigger_lethal
    monkeypatch.setenv("ARENAMCP_ATTACK_LINE_GUARD", "on")
    verdict = attack_line_guard(result, [11], board, lethal_now=False, all_in=False)
    assert verdict.applies and verdict.hold_ids == [11]
    board["zones"]["opponent_hand_count"] = 0
    assert not _search(board).first_action[("attack", frozenset({11}))].steps[0].cast_trigger_lethal


def test_last_mana_compares_removal_and_ground_creature_against_the_return_attack():
    board = _slickshot_return_attack()
    board["turn"].update(phase="Phase_Main1", step="")
    board["battlefield"][0]["is_tapped"] = True
    board["battlefield"].append(card(30, "Plains", 1, is_tapped=False))
    board["hand"] = [
        {
            "instance_id": 41,
            "name": "Seam Rip",
            "type_line": "Enchantment",
            "mana_cost": "{W}",
            "oracle_text": "When this enchantment enters, exile target nonland permanent an opponent controls with mana value 2 or less until this enchantment leaves the battlefield.",
        },
        {
            "instance_id": 42,
            "name": "Savannah Lions",
            "type_line": "Creature — Cat",
            "mana_cost": "{W}",
            "power": 2,
            "toughness": 1,
        },
    ]
    result = _search(board)
    assert result.best.steps[0].casts == ("Seam Rip",)
    assert not result.best.steps[0].cast_trigger_lethal
    assert result.first_action[("cast", 42, None)].steps[0].cast_trigger_lethal


# --- A1: the planner reads card facts for cards it cannot parse -----------------------
# Real logged cases: the cards below are copied verbatim from the match packets
# (paths under the evidence copy of ~/.arenamcp), and the "can't value" symptoms
# from standalone.log (game_plan validation, 2026-11-06/08 sessions).

_FURY_CARD = {
    "name": "Fury",
    "oracle_text": "Double strike\nWhen this creature enters, it deals 4 damage divided as you choose"
    " among any number of target creatures and/or planeswalkers.\nEvoke\u2014Exile a red card from your hand.",
    "type_line": "Creature \u2014 Elemental Incarnation",
    "mana_cost": "{3}{R}{R}",
    "power": "4",  # the printed body: a record must never leave it on the battlefield
    "toughness": "4",  # when the mode says it does not stay (evoke)
}  # packet_20261108_202900_12ead896-be78-41ba-a95b-1e59565c95b5.json
_LOTUS_COBRA_CARD = {
    "name": "Lotus Cobra",
    "oracle_text": "<i>Landfall</i> \u2014 Whenever a land you control enters, add one mana of any color.",
    "type_line": "Creature \u2014 Snake",
    "mana_cost": "{1}{G}",
    "power": "2",
    "toughness": "1",
}  # packet_20261108_183413_9a3389b8-cff0-4f91-9353-f46cd8d6cb92.json
_CHROME_MOX_CARD = {
    "name": "Chrome Mox",
    "oracle_text": "<i>Imprint</i> \u2014 When this artifact enters, you may exile a nonartifact, nonland card"
    " from your hand.\n{oT}: Add one mana of any of the exiled card's colors.",
    "type_line": "Artifact",
    "mana_cost": "{0}",
}  # packet_20261108_182732_385fcb7c-50e1-4ac5-93fe-33045576c87a.json
_SHOCK_CARD = {  # a second red card: Fury's evoke exile cost is PAYABLE, and still no
    "name": "Shock",  # variant may be invented for it (the search cannot consume the cost)
    "oracle_text": "Shock deals 2 damage to any target.",
    "type_line": "Instant",
    "mana_cost": "{1}{R}",
}

_FURY_RECORD = {
    "name": "Fury",
    "type_line": _FURY_CARD["type_line"],
    "mana_cost": _FURY_CARD["mana_cost"],
    "body": {"power": "4", "toughness": "4", "keywords": ("Double strike",)},
    "effects": [
        {
            "trigger": "ENTERS_THE_BATTLEFIELD_OR_EVOKE",
            "effect": {
                "effect_type": "Damage",
                "amount": 4,
                "target": "divided among any number of target creatures and/or planeswalkers",
            },
        }
    ],
    "modes": [
        {
            "name": "evoke",
            "cost_text": "Exile a red card from your hand.",
            "cost": {"mana": ""},
            "stays_on_battlefield": False,
        }
    ],
}
_LOTUS_COBRA_RECORD = {
    # The compiler modelled only the landfall mana: a known type the search has no
    # cast-time representation for, so the card must stay unmodelled (round 2).
    "name": "Lotus Cobra",
    "type_line": _LOTUS_COBRA_CARD["type_line"],
    "mana_cost": _LOTUS_COBRA_CARD["mana_cost"],
    "body": {"power": "2", "toughness": "1"},
    "effects": [
        {
            "trigger": "ENTERS_THE_BATTLEFIELD",
            "effect": {"effect_type": "AddMana", "mana": "any color", "amount": 1},
        }
    ],
    "modes": [],
}
_CHROME_MOX_RECORD = {
    # AddMana + Exile: neither has a cast-time representation; conservative.
    "name": "Chrome Mox",
    "type_line": _CHROME_MOX_CARD["type_line"],
    "mana_cost": _CHROME_MOX_CARD["mana_cost"],
    "effects": [
        {"trigger": "", "effect": {"effect_type": "AddMana", "mana": "any color", "amount": 1}},
        {
            "trigger": "ENTERS_THE_BATTLEFIELD",
            "effect": {"effect_type": "Exile", "target": "a nonartifact, nonland card from your hand"},
        },
    ],
    "modes": [],
}
_FURY_CONDITIONED_RECORD = {  # review round 2 probe: a condition the search cannot evaluate
    "name": "Fury",
    "type_line": _FURY_CARD["type_line"],
    "mana_cost": _FURY_CARD["mana_cost"],
    "body": {"power": "4", "toughness": "4"},
    "effects": [
        {
            "trigger": "",
            "effect": {
                "effect_type": "Damage",
                "amount": 4,
                "target": "divided among any number of target creatures and/or planeswalkers",
            },
            "conditions": ["only if you control three artifacts"],  # JSON: a list
        }
    ],
    "modes": [],
}
_FURY_UNKNOWN_RECORD = {  # the compiler could not model the ETB sentence: rule 3 keeps today's behaviour
    "name": "Fury",
    "type_line": _FURY_CARD["type_line"],
    "mana_cost": _FURY_CARD["mana_cost"],
    "effects": [
        {
            "trigger": "",
            "effect": {"effect_type": "Unknown", "text": "it deals 4 damage divided as you choose"},
        }
    ],
    "modes": [],
}


@pytest.fixture(autouse=True)
def _isolated_record_state():
    """A1: record cache and use-log state never leak between tests in either
    direction (a test must not inherit another test's remembered records)."""
    from arenamcp import line_search_moves as lsm

    lsm.reset_record_cache()
    lsm.reset_record_use_log()
    yield


def _with_records(monkeypatch, records) -> dict:
    """Serve ``records`` ((card dict, record dict) pairs) from a mutable fake client.

    Returns the backing store: a test may add a record mid-test to imitate the
    S3 background fetch landing AFTER an earlier miss was served (round 2).
    """
    from arenamcp import line_search_moves as lsm
    from arenamcp.card_facts.client import hash_for_card

    store = {hash_for_card(card): rec for card, rec in records}
    calls: list[int] = []

    def fake_facts_for(cards):
        calls.append(1)
        out = {}
        for c in cards or []:
            d = hash_for_card(c)
            if d in store:
                out[d] = store[d]
        return out

    monkeypatch.setattr(lsm, "facts_for", fake_facts_for)
    lsm.reset_record_cache()
    store["_calls"] = calls  # type: ignore[assignment]
    return store


def _a1_board(*cards: dict) -> dict:
    source = _two_creatures()
    for i, extra in enumerate(cards):
        source["hand"].append({"instance_id": 900 + i, **extra})
    return source


def _a1_variants(source: dict) -> dict:
    """name → (variants, plain) as Moves builds them, with the production search run."""
    from arenamcp import line_search_moves as lsm

    ba._CACHE.clear()
    with mock.patch.dict(os.environ, {"ARENAMCP_LINE_SEARCH": "0"}):
        model = build_board_model(deepcopy(source))
        original = lsm.Moves._variants
        seen: dict = {}

        def spy(self, hs):
            out = original(self, hs)
            seen[hs.name] = out
            return out

        with mock.patch.object(lsm.Moves, "_variants", spy):
            search_lines(model, survival=True, lethal_now=False, hard_ms=1e9)
    ba._CACHE.clear()
    return seen


def test_fury_hard_cast_and_evoke_valued_from_record(monkeypatch, caplog):
    """standalone.log:2102062 'can't value: Fury (its triggered ability)' — with a
    record the hard cast's ETB damage is removal reach AND the evoke mode becomes a
    real variant: mana value 0, one red hand card paid on the cast, and the 4/4 body
    is sacrificed before combat (stays_on_battlefield False)."""

    from arenamcp import line_search_moves as lsm
    from arenamcp.card_facts.schema import card_facts_from_dict

    record = card_facts_from_dict(_FURY_RECORD)
    assert [m.stays_on_battlefield for m in record.modes] == [False]  # fixture sanity

    source = _a1_board(_FURY_CARD, _SHOCK_CARD)
    before = _a1_variants(source)
    assert lsm.unmodelled_effect(dict(_FURY_CARD)) == "its triggered ability"
    # Real 4/4 body: the hard cast is valued as a body alone, but the ETB damage is not
    # (reach None) and no evoke variant exists without the record.
    assert before["Fury"][1] is not None and before["Fury"][1].reach is None
    assert all(v.mana_value == 5 for v in before["Fury"][0])

    _with_records(monkeypatch, [(_FURY_CARD, _FURY_RECORD)])
    with caplog.at_level("INFO", logger="arenamcp.line_search_moves"):
        after = _a1_variants(source)
        assert lsm.unmodelled_effect(dict(_FURY_CARD)) == ""
        assert sum("card facts record used for Fury" in rec.message for rec in caplog.records) == 1
    plain = after["Fury"][1]
    assert plain is not None and plain.reach is not None  # the hard cast values the ETB damage
    evokes = [v for v in after["Fury"][0] if v.mana_value == 0]
    assert len(evokes) == 1  # exactly one evoke variant, from the record's mode
    evoke = evokes[0]
    assert evoke.consumes == 1 and evoke.consume_spec == ("red", frozenset())
    assert evoke.ephemeral  # stays_on_battlefield False: gone from the next search node
    assert (evoke.body or {}) == (plain.body or {})
    assert evoke.reach == plain.reach  # the ETB damage fires on the evoke too
    hard = [v for v in after["Fury"][0] if v.mana_value == 5]
    assert hard and all(not v.ephemeral and not v.consumes for v in hard)


def test_record_arrival_after_cached_miss_is_noticed(monkeypatch):
    """Review round 2 probe 1: a miss must not be remembered. The S3 client fetches in
    the background; once the record lands, the very next call sees it — no cache reset."""
    from arenamcp import line_search_moves as lsm
    from arenamcp.card_facts.client import hash_for_card

    store = _with_records(monkeypatch, [])  # the server holds nothing yet
    assert lsm.unmodelled_effect(dict(_FURY_CARD)) == "its triggered ability"

    store[hash_for_card(_FURY_CARD)] = _FURY_RECORD  # the background fetch lands
    assert lsm.unmodelled_effect(dict(_FURY_CARD)) == ""
    assert len(store["_calls"]) >= 2  # the client was asked again after the miss


def test_lotus_cobra_landfall_mana_is_not_a_cast_discount(monkeypatch):
    """Oracle: "Whenever a land you control enters, add one mana of any color" — the
    mana arrives when a LAND enters, never when the Cobra is cast (#A1 review round 5).
    The record's ETB AddMana is therefore NOT folded into the payable casting cost:
    its casting variants are exactly the
    text-parser baseline — {1}{G}, no discount, no consumption."""
    import dataclasses

    from arenamcp import line_search_moves as lsm
    from arenamcp.ability_synthesizer import record_cast_text
    from arenamcp.card_facts.schema import card_facts_from_dict

    assert record_cast_text(card_facts_from_dict(_LOTUS_COBRA_RECORD)) == ""

    source = _a1_board(_LOTUS_COBRA_CARD)
    baseline = _a1_variants(source)
    baseline_reason = lsm.unmodelled_effect(dict(_LOTUS_COBRA_CARD))
    assert baseline_reason == "its triggered ability"

    _with_records(monkeypatch, [(_LOTUS_COBRA_CARD, _LOTUS_COBRA_RECORD)])
    after = _a1_variants(source)
    # Future land entries are represented separately; casting still costs two.
    assert lsm.unmodelled_effect(dict(_LOTUS_COBRA_CARD)) == ""
    base_plain, after_plain = baseline["Lotus Cobra"][1], after["Lotus Cobra"][1]
    assert base_plain is not None and after_plain is not None
    assert base_plain.mana_value == 2 and after_plain.mana_value == 2  # still {1}{G}

    # Variant is eq=False: compare field dicts, not identities.
    def as_dicts(variants):
        return [dataclasses.asdict(v) for v in variants]

    assert as_dicts(after["Lotus Cobra"][0]) == as_dicts(baseline["Lotus Cobra"][0])
    assert all(not v.consumes and not v.ephemeral for v in after["Lotus Cobra"][0])


def test_chrome_mox_imprint_cost_paid_from_record(monkeypatch):
    """standalone.log:2104931 'can't value: Chrome Mox (its triggered ability)' — the
    AddMana + Exile record makes the rock's cast pay its imprint: one nonartifact,
    nonland hand card is consumed on the cast; the rock itself is unchanged."""
    from arenamcp import line_search_moves as lsm
    from arenamcp.ability_synthesizer import record_cast_text
    from arenamcp.card_facts.schema import card_facts_from_dict

    assert record_cast_text(card_facts_from_dict(_CHROME_MOX_RECORD)) == ""

    source = _a1_board(_CHROME_MOX_CARD)
    baseline = _a1_variants(source)
    baseline_reason = lsm.unmodelled_effect(dict(_CHROME_MOX_CARD))
    assert baseline_reason == "its triggered ability"
    # No-record unknown imprint must not masquerade as an evaluated mana rock.
    assert baseline["Chrome Mox"] == ((), None)

    _with_records(monkeypatch, [(_CHROME_MOX_CARD, _CHROME_MOX_RECORD)])
    after = _a1_variants(source)
    assert lsm.unmodelled_effect(dict(_CHROME_MOX_CARD)) == ""
    plain = next(v for v in after["Chrome Mox"][0] if v.imprint_rock)
    assert plain is not None and plain.rock  # still a mana rock
    assert plain.imprint_rock  # its colours come from the exiled card, not any colour
    assert plain.consumes == 1  # the imprint exile is paid on the cast
    assert plain.consume_spec == ("", frozenset({"nonartifact", "nonland"}))
    assert plain.mana_value == 0  # {0}: no discount to fold

    # The paid record-backed cast preserves the real spell's zero mana cost;
    # there is no longer an unsafe free-mana baseline to compare flags against.
    assert plain.mana_value == 0 and plain.consume_spec[1] == frozenset({"nonartifact", "nonland"})
    assert any(not v.rock and not v.consumes for v in after["Chrome Mox"][0])
    assert not after["Chrome Mox"][1].rock  # baseline declines optional imprint
    assert all(not v.ephemeral for v in after["Chrome Mox"][0])


def test_conditioned_record_effect_not_rendered_unconditionally(monkeypatch):
    """Review round 2 probe 3: a record effect under a condition the search cannot
    evaluate is not rendered as an unconditional 4 damage — the card stays unmodelled
    and its variants are exactly what they were without a record."""
    import dataclasses

    from arenamcp import line_search_moves as lsm
    from arenamcp.ability_synthesizer import record_cast_text
    from arenamcp.card_facts.schema import card_facts_from_dict

    assert record_cast_text(card_facts_from_dict(_FURY_CONDITIONED_RECORD)) == ""

    source = _a1_board(_FURY_CARD, _SHOCK_CARD)
    baseline = _a1_variants(source)
    baseline_reason = lsm.unmodelled_effect(dict(_FURY_CARD))

    _with_records(monkeypatch, [(_FURY_CARD, _FURY_CONDITIONED_RECORD)])
    after = _a1_variants(source)
    assert lsm.unmodelled_effect(dict(_FURY_CARD)) == baseline_reason == "its triggered ability"
    assert [dataclasses.asdict(v) for v in after["Fury"][0]] == [
        dataclasses.asdict(v) for v in baseline["Fury"][0]
    ]
    assert (after["Fury"][1] is None) == (baseline["Fury"][1] is None)


def test_card_facts_record_with_unknown_effect_changes_nothing(monkeypatch):
    """Rule 3: a record with any unknown effect leaves the card unmodelled, as today."""
    import dataclasses

    from arenamcp import line_search_moves as lsm

    source = _a1_board(_FURY_CARD, _SHOCK_CARD)
    baseline = _a1_variants(source)
    baseline_reason = lsm.unmodelled_effect(dict(_FURY_CARD))

    _with_records(monkeypatch, [(_FURY_CARD, _FURY_UNKNOWN_RECORD)])
    after = _a1_variants(source)
    assert lsm.unmodelled_effect(dict(_FURY_CARD)) == baseline_reason == "its triggered ability"
    assert [dataclasses.asdict(v) for v in after["Fury"][0]] == [
        dataclasses.asdict(v) for v in baseline["Fury"][0]
    ]
    assert (after["Fury"][1] is None) == (baseline["Fury"][1] is None)


def test_missing_record_behaves_exactly_as_before(monkeypatch):
    """A card with no record behaves exactly as before: same reason, same variants."""
    import dataclasses

    from arenamcp import line_search_moves as lsm

    cards = (_FURY_CARD, _LOTUS_COBRA_CARD, _CHROME_MOX_CARD)
    unpatched = {c["name"]: (_a1_variants(_a1_board(c)), lsm.unmodelled_effect(dict(c))) for c in cards}

    _with_records(monkeypatch, [])  # the client answers, but holds no record for any of them
    for extra in cards:
        name = extra["name"]
        after = _a1_variants(_a1_board(extra))
        base_vars, base_reason = unpatched[name]
        assert lsm.unmodelled_effect(dict(extra)) == base_reason
        assert [dataclasses.asdict(v) for v in after[name][0]] == [
            dataclasses.asdict(v) for v in base_vars[name][0]
        ]
        assert (after[name][1] is None) == (base_vars[name][1] is None)


def test_record_use_log_resets_between_matches(caplog):
    """Do item 4: once per card per MATCH — reset_record_use_log() lets the log
    fire again for the same card in the next match (the coach serves matches
    back to back in one process)."""
    from arenamcp import line_search_moves as lsm

    lsm.reset_record_use_log()
    try:
        with caplog.at_level("INFO", logger="arenamcp.line_search_moves"):
            lsm._log_record_use("Fury")
            lsm._log_record_use("Fury")  # same match: suppressed
            assert sum("card facts record used for Fury" in rec.message for rec in caplog.records) == 1
            lsm.reset_record_use_log()  # new match begins
            lsm._log_record_use("Fury")
            assert sum("card facts record used for Fury" in rec.message for rec in caplog.records) == 2
    finally:
        lsm.reset_record_use_log()


def test_known_record_refreshes_when_store_serves_new_payload(monkeypatch):
    """Review round 3: a known record the store later replaces with one holding an
    unknown effect flips the card back to unmodelled on the very next call — no
    manual cache reset (the optimistic parse must not outlive its payload)."""
    from arenamcp import line_search_moves as lsm
    from arenamcp.card_facts.client import hash_for_card

    store = _with_records(monkeypatch, [(_FURY_CARD, _FURY_RECORD)])
    assert lsm.unmodelled_effect(dict(_FURY_CARD)) == ""

    store[hash_for_card(_FURY_CARD)] = _FURY_UNKNOWN_RECORD  # a compiler refresh lands
    assert lsm.unmodelled_effect(dict(_FURY_CARD)) == "its triggered ability"

    store[hash_for_card(_FURY_CARD)] = _FURY_RECORD  # ...and back to known again
    assert lsm.unmodelled_effect(dict(_FURY_CARD)) == ""


def test_unknown_record_refreshes_into_known_without_reset(monkeypatch):
    """Review round 3: the reverse refresh — an unknown-effect record replaced by a
    known one is picked up on the next call without anyone resetting the cache."""
    from arenamcp import line_search_moves as lsm
    from arenamcp.card_facts.client import hash_for_card

    store = _with_records(monkeypatch, [(_FURY_CARD, _FURY_UNKNOWN_RECORD)])
    assert lsm.unmodelled_effect(dict(_FURY_CARD)) == "its triggered ability"

    store[hash_for_card(_FURY_CARD)] = _FURY_RECORD  # the compiler models the effect
    assert lsm.unmodelled_effect(dict(_FURY_CARD)) == ""


def test_match_boundary_resets_the_record_use_log():
    """Review round 3: the per-match reset has a production caller — the coach's
    match-boundary block resets it alongside the other coaching state."""
    import inspect

    from arenamcp import standalone

    source = inspect.getsource(standalone)
    marker = source.index("Match boundary detected")
    window = source[marker : marker + 4000]
    assert "reset_record_use_log()" in window


def test_a1_payments_and_evoke_are_applied_to_real_search_nodes(monkeypatch):
    """A1 captured Fury/Chrome Mox cases: inspect actual transitions, not variant flags."""
    from arenamcp import line_search_moves as lsm

    _with_records(monkeypatch, [(_FURY_CARD, _FURY_RECORD), (_CHROME_MOX_CARD, _CHROME_MOX_RECORD)])
    blue = {"name": "Blue payment", "type_line": "Sorcery", "mana_cost": "{U}", "oracle_text": ""}
    source = _a1_board(_FURY_CARD, _CHROME_MOX_CARD, _SHOCK_CARD, blue)
    source = amend(source, cards={950: {"oracle_text": ""}})  # plain body, no graveyard engine
    observed = []
    apply = lsm.Moves._apply_casts

    def inspect(self, mid, *args, **kwargs):
        before = set(mid.hand)
        apply(self, mid, *args, **kwargs)
        casting = {v.spell for v, _ in mid.casts}
        paid = [i for v, _ in mid.casts for i in v.payment]
        assert not casting.intersection(paid)
        assert len(paid) == len(set(paid))
        assert set(paid).issubset(before)
        assert not set(paid).intersection(mid.hand)
        for var, _ in mid.casts:
            if var.ephemeral:
                assert all(b["instance_id"] != var.body["instance_id"] for b in mid.ours)
                observed.append("evoke")
            if var.imprint_rock:
                expected = set().union(
                    *(lsm._body_colors(self.spells[i].spell.card) or set() for i in var.payment)
                )
                rocks = [r for r in mid.rocks if r.name == self.spells[var.spell].name]
                assert rocks and rocks[-1].produces == frozenset(expected)
                observed.append(tuple(sorted(expected)))
            elif self.spells[var.spell].name == "Chrome Mox":
                assert not var.consumes and not var.rock
                observed.append("decline")

    monkeypatch.setattr(lsm.Moves, "_apply_casts", inspect)
    _a1_variants(source)
    assert "evoke" in observed
    assert "decline" in observed
    assert ("R",) in observed and ("U",) in observed


def test_a1_landfall_mana_requires_existing_body_and_real_land_entry(monkeypatch):
    """Cobra captured oracle: tapped land still triggers; no entry means no mana."""
    from types import SimpleNamespace

    from arenamcp import line_search_moves as lsm

    _with_records(monkeypatch, [(_LOTUS_COBRA_CARD, _LOTUS_COBRA_RECORD)])
    moves = lsm.Moves.__new__(lsm.Moves)
    moves.our_turn = True
    moves.model = SimpleNamespace(sources_now=[], sources_all=[], our_permanents=[])
    body = {"instance_id": 900, "_card": dict(_LOTUS_COBRA_CARD)}
    node = SimpleNamespace(k=0, played=(), rocks=(), ours=(body,))
    land = lsm.Land(
        42,
        "Tapped land",
        frozenset({"G"}),
        True,
        SimpleNamespace(produces=frozenset({"G"}), name="Tapped land"),
    )
    assert moves.sources(node, None) == ([], [])
    base, all_sources = moves.sources(node, land)
    assert not base and len(all_sources) == 1 and all_sources[0].produces == frozenset("WUBRG")
    node.ours = ()
    assert moves.sources(node, land) == ([], [])  # not yet cast: no trigger


def test_a1_self_entry_mana_never_prepays_cast_and_unknown_costs_abstain():
    from arenamcp import line_search_moves as lsm
    from arenamcp.card_facts.schema import card_facts_from_dict

    card = dict(_LOTUS_COBRA_CARD, oracle_text="When this creature enters, add one mana of any color.")
    assert lsm._record_semantics(card_facts_from_dict(_LOTUS_COBRA_RECORD), card["name"], card) is None
    for cost in ("{C}", "{2/R}", "{R/P}", "{X}", "not mana"):
        assert lsm._cost_mana_value(cost) is None
    assert lsm._cost_mana_value("{3}{R}{R}") == 5


def test_a1_captured_case_unevaluated_count_improves_without_model(monkeypatch):
    from arenamcp import line_search_moves as lsm

    cases = [
        (_FURY_CARD, _FURY_RECORD),
        (_LOTUS_COBRA_CARD, _LOTUS_COBRA_RECORD),
        (_CHROME_MOX_CARD, _CHROME_MOX_RECORD),
    ]
    _with_records(monkeypatch, [])
    before = sum(bool(lsm.unmodelled_effect(dict(card))) for card, _ in cases)
    _with_records(monkeypatch, cases)
    after = sum(bool(lsm.unmodelled_effect(dict(card))) for card, _ in cases)
    assert (before, after) == (3, 0)  # captured-card test boards, not live-match evidence


@pytest.mark.parametrize("mutation", ["amount", "mana", "cost", "restriction", "death"])
def test_a1_imprint_unsupported_record_keeps_missing_record_transitions(monkeypatch, mutation):
    from arenamcp import line_search_moves as lsm
    from arenamcp.card_facts.schema import card_facts_from_dict

    card, record = deepcopy(_CHROME_MOX_CARD), deepcopy(_CHROME_MOX_RECORD)
    if mutation == "amount":
        record["effects"][0]["effect"]["amount"] = 2
    elif mutation == "mana":
        record["effects"][0]["effect"]["mana"] = "red"
    elif mutation == "cost":
        card["oracle_text"] = card["oracle_text"].replace("{oT}:", "{1}, {oT}:")
    elif mutation == "restriction":
        card["oracle_text"] += " Activate only during your turn."
    else:
        record["effects"].append(
            {"trigger": "DIES", "effect": {"effect_type": "AddMana", "mana": "any color", "amount": 1}}
        )
    assert lsm._record_semantics(card_facts_from_dict(record), card["name"], card) is None
    # Run the real search and compare actual applied states against no record,
    # not merely the unmodelled flag or generated variants.
    states = []
    original = lsm.Moves._apply_casts

    def capture(self, mid, *args, **kwargs):
        original(self, mid, *args, **kwargs)
        states.append(
            (
                tuple(sorted(mid.hand)),
                tuple(sorted(r.name for r in mid.rocks)),
                tuple(sorted(b["instance_id"] for b in mid.ours)),
                mid.our_life,
                mid.opp_life,
            )
        )

    monkeypatch.setattr(lsm.Moves, "_apply_casts", capture)
    _with_records(monkeypatch, [])
    _a1_variants(_a1_board(card, _SHOCK_CARD))
    expected = list(states)
    states.clear()
    _with_records(monkeypatch, [(card, record)])
    _a1_variants(_a1_board(card, _SHOCK_CARD))
    assert states and states == expected


@pytest.mark.parametrize(
    "text",
    [
        "Whenever another creature dies, each opponent loses 1 life.",
        "When this creature dies, return it to the battlefield.",
        "If a creature would die, exile it instead.",
        "Undying",
        "Whenever you sacrifice a permanent, create a 1/1 creature token.",
    ],
)
def test_a1_evoke_interactions_abstain_before_mutating_actual_mid(monkeypatch, text):
    from arenamcp import line_search_moves as lsm
    from arenamcp.sacrifice_continuation import UnsupportedContinuation

    _with_records(monkeypatch, [(_FURY_CARD, _FURY_RECORD)])
    original = lsm.Moves._apply_casts
    rejected = []

    def probe(self, mid, *args, **kwargs):
        if any(v.ephemeral for v, _ in mid.casts):
            # Add a visible interaction to the real search node at application.
            body = {
                "instance_id": 987654,
                "_card": {"name": "Interaction", "oracle_text": text, "type_line": "Creature"},
            }
            mid.theirs.append(body)
            before = deepcopy((mid.hand, mid.ours, mid.theirs, mid.our_life, mid.opp_life, mid.rocks))
            with pytest.raises(UnsupportedContinuation):
                original(self, mid, *args, **kwargs)
            assert (mid.hand, mid.ours, mid.theirs, mid.our_life, mid.opp_life, mid.rocks) == before
            assert "Fury" in self.public_unmodelled
            rejected.append(True)
            raise UnsupportedContinuation("tested unsupported evoke interaction")
        original(self, mid, *args, **kwargs)

    monkeypatch.setattr(lsm.Moves, "_apply_casts", probe)
    _a1_variants(_a1_board(_FURY_CARD, _SHOCK_CARD))
    assert rejected


def test_a1_default_lookup_is_hermetic_and_records_are_explicit(monkeypatch):
    from arenamcp import line_search_moves as lsm
    from arenamcp.card_facts import client

    # Neither imported entry point may instantiate a shared client or inspect
    # real disk data. Explicit fake-record tests can still override the default.
    def forbidden_client():
        raise AssertionError("shared client accessed")

    monkeypatch.setattr(client, "shared_client", forbidden_client)
    assert client.facts_for([_FURY_CARD]) == {}
    assert lsm.facts_for([_FURY_CARD]) == {}
    with pytest.raises(AssertionError, match="explicitly faked"):
        client._default_opener("unused", b"", {})
    _with_records(monkeypatch, [(_FURY_CARD, _FURY_RECORD)])
    assert lsm.unmodelled_effect(_FURY_CARD) == ""


@pytest.mark.parametrize("word,count", [("four", 4), ("five", 5), ("six", 6)])
def test_a1_hand_count_parser_does_not_overwrite_token_counts(word, count):
    from arenamcp.line_search_moves import token_specs

    assert token_specs(f"create {word} 1/1 red goblin creature tokens.") == [
        (count, 1, 1, (), "Goblin token")
    ]


@pytest.mark.parametrize(
    "cost",
    [
        "Discard a red card from your hand.",
        "Exile a red card from your hand only if you control a Mountain.",
        "Exile a red card from your hand and pay 3 life.",
        "Reveal a red card from your hand.",
        "Exile a red card from your hand or sacrifice a creature.",
    ],
)
def test_a1_unrepresented_hand_costs_do_not_gain_evoke_transitions(monkeypatch, cost):
    from arenamcp import line_search_moves as lsm

    record = deepcopy(_FURY_RECORD)
    record["modes"][0]["cost_text"] = cost
    _with_records(monkeypatch, [(_FURY_CARD, record)])
    seen = []
    original = lsm.Moves._apply_casts

    def inspect(self, mid, *args, **kwargs):
        original(self, mid, *args, **kwargs)
        seen.append(True)
        assert not any(v.ephemeral or v.payment for v, _ in mid.casts)

    monkeypatch.setattr(lsm.Moves, "_apply_casts", inspect)
    _a1_variants(_a1_board(_FURY_CARD, _SHOCK_CARD))
    assert seen
    assert lsm.unmodelled_effect(_FURY_CARD) == "its triggered ability"
