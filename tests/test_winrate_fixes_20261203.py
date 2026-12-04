"""Regression tests for 2026-12-03 win-rate fixes:

1. Autopilot hard-block scoping & match/game boundary resets:
   - Generic UI/flow actions (click_button | done, pass, resolve) must not
     poison unrelated combat/decision windows across turns/steps.
   - Match transitions, Bo3 game transitions (1 -> 2), and force_stop() clear
     persistent failure counts and hard-blocked keys.
   - Controls: repeating click_button | done in the *same* logical window while
     gameStateId ticks still triggers the hard-block loop breaker; early
     game_number=None -> 1 does NOT spuriously wipe hard-blocks mid-game.
2. Target-benefit false positive on Urza's Bauble / Mishra's Bauble:
   - Controller-side draw/life gain ("You draw a card", "Draw a card",
     "You gain 2 life", "then you may draw a card") must not cause opponent
     player targets to be declined.
   - Controls: third-person / controller / singular-they / plural-player draw
     and life-gain wordings remain flagged by effect_mentions_benefit() and
     declined when unacknowledged.
3. Kicked lethal face burn at opponent's end step + CastingTimeOptions kick:
   - end_step_release() counts affordable generic-kicker face damage (e.g.
     Burst Lightning for 4 with 5 mana, or Burst + Shock for 6 with 6 mana) for
     its lethal override, reports the full lethal total in face_total, and
     deterministically kicks and targets opponent through ActionPlanner.
   - Controls: unaffordable kicker (4 mana vs 4 life), non-kicker conditional
     "deals N damage instead" (Galvanic Blast, Slaying Fire, Brimstone Volley),
     and colored kickers whose extra pips aren't verified must NOT claim lethal.
"""

from __future__ import annotations

import threading
from types import SimpleNamespace

import pytest

from arenamcp.action_planner import DECLINE_DECISION, ActionPlanner, ActionType, GameAction
from arenamcp.autopilot import AutopilotEngine
from arenamcp.burn_timing import end_step_release
from arenamcp.decisions import DecisionOption, PendingDecision
from arenamcp.target_effects import effect_mentions_benefit

# ---------------------------------------------------------------------------
# 1. Autopilot hard-block scoping & match-boundary reset
# ---------------------------------------------------------------------------


def _make_bare_autopilot() -> AutopilotEngine:
    engine = AutopilotEngine.__new__(AutopilotEngine)
    engine._blocked_action_keys = set()
    engine._blocked_action_window_sig = None
    engine._blocked_action_match_key = None
    engine._persistent_failure_counts = {}
    engine._HARD_BLOCK_FAILURE_THRESHOLD = 5
    engine._window_repeat_sig = None
    engine._window_repeat_count = 0
    engine._window_first_seen_at = 0.0
    engine._auto_respond_escaped_sig = None
    engine._reported_bridge_bug_window_sig = None
    engine._reported_bridge_bug_keys = set()
    engine._paused_reasons = []
    engine._pause_for_manual = lambda reason, gs=None: engine._paused_reasons.append(reason)
    return engine


def test_hard_blocked_click_done_does_not_poison_other_combat_windows():
    """Reported case (kitaff 5cc6d8ed/d99f68e3/8b2d7c00/b1ddd074): hard-blocking
    click_button|done on one window must NOT block DeclareBlockers/DeclareAttackers
    on a later step or turn."""
    engine = _make_bare_autopilot()
    done = GameAction(action_type=ActionType.CLICK_BUTTON, card_name="done")

    # Fail click_button | done 5 times in a T4 SelectN window with ticking gsid.
    for gsid in range(100, 105):
        select_state = {
            "match_id": "m-kitaff-1",
            "game_number": 1,
            "_bridge_game_state_id": gsid,
            "_bridge_request_type": "SelectN",
            "pending_decision": "Select Cards",
            "turn": {"turn_number": 4, "phase": "Phase_Main1", "step": ""},
        }
        engine._refresh_blocked_action_window(select_state)
        engine._mark_action_blocked(done, select_state, "no progress")

    # Control: still hard-blocked if MTGA re-issues the SAME SelectN window with a new gsid.
    same_window_new_gsid = {
        "match_id": "m-kitaff-1",
        "game_number": 1,
        "_bridge_game_state_id": 106,
        "_bridge_request_type": "SelectN",
        "pending_decision": "Select Cards",
        "turn": {"turn_number": 4, "phase": "Phase_Main1", "step": ""},
    }
    engine._refresh_blocked_action_window(same_window_new_gsid)
    assert engine._is_action_blocked(done, same_window_new_gsid) is True

    # Moving to DeclareBlockers on T6 must NOT inherit the SelectN hard-block.
    blockers_state = {
        "match_id": "m-kitaff-1",
        "game_number": 1,
        "_bridge_game_state_id": 140,
        "_bridge_request_type": "DeclareBlockers",
        "pending_decision": "Declare Blockers",
        "turn": {"turn_number": 6, "phase": "Phase_Combat", "step": "Step_DeclareBlock"},
    }
    engine._refresh_blocked_action_window(blockers_state)
    assert engine._is_action_blocked(done, blockers_state) is False

    # And moving to DeclareAttackers on T7 must also be unblocked.
    attackers_state = {
        "match_id": "m-kitaff-1",
        "game_number": 1,
        "_bridge_game_state_id": 155,
        "_bridge_request_type": "DeclareAttackers",
        "pending_decision": "Declare Attackers",
        "turn": {"turn_number": 7, "phase": "Phase_Combat", "step": "Step_DeclareAttack"},
    }
    engine._refresh_blocked_action_window(attackers_state)
    assert engine._is_action_blocked(done, attackers_state) is False


def test_match_and_bo3_game_transitions_clear_hard_blocked_actions():
    """Hard-blocked actions survive game_number None->1 within a game, clear on Bo3
    game 1->2, and clear on match 1->2."""
    engine = _make_bare_autopilot()
    act = GameAction(
        action_type=ActionType.ACTIVATE_ABILITY,
        card_name="Optimistic Scavenger",
    )
    # Start with game_number=None (early snapshot before GameInfo arrives).
    for gsid in range(200, 205):
        m1_state = {
            "match_id": "match-1",
            "game_number": None,
            "_bridge_game_state_id": gsid,
            "_bridge_request_type": "ActionsAvailable",
            "pending_decision": "Action Required",
            "turn": {"turn_number": 3, "phase": "Phase_Main1", "step": ""},
        }
        engine._refresh_blocked_action_window(m1_state)
        engine._mark_action_blocked(act, m1_state, "bridge gap")

    # Control: game_number becoming 1 (None -> 1) in the same match must NOT wipe it.
    m1_g1 = {
        "match_id": "match-1",
        "game_number": 1,
        "_bridge_game_state_id": 210,
        "_bridge_request_type": "ActionsAvailable",
        "pending_decision": "Action Required",
        "turn": {"turn_number": 5, "phase": "Phase_Main1", "step": ""},
    }
    engine._refresh_blocked_action_window(m1_g1)
    assert engine._is_action_blocked(act, m1_g1) is True

    # Bo3 game 2 of the same match (1 -> 2) MUST clear it.
    m1_g2 = {
        "match_id": "match-1",
        "game_number": 2,
        "_bridge_game_state_id": 5,
        "_bridge_request_type": "ActionsAvailable",
        "pending_decision": "Action Required",
        "turn": {"turn_number": 1, "phase": "Phase_Main1", "step": ""},
    }
    engine._refresh_blocked_action_window(m1_g2)
    assert engine._is_action_blocked(act, m1_g2) is False
    assert engine._persistent_failure_counts == {}

    # Re-trigger hard-block in game 2, then switch to match 2 -> MUST clear it.
    for gsid in range(10, 15):
        m1_g2["_bridge_game_state_id"] = gsid
        engine._refresh_blocked_action_window(m1_g2)
        engine._mark_action_blocked(act, m1_g2, "bridge gap")
    assert engine._is_action_blocked(act, m1_g2) is True

    m2_state = {
        "match_id": "match-2",
        "game_number": 1,
        "_bridge_game_state_id": 10,
        "_bridge_request_type": "ActionsAvailable",
        "pending_decision": "Action Required",
        "turn": {"turn_number": 3, "phase": "Phase_Main1", "step": ""},
    }
    engine._refresh_blocked_action_window(m2_state)
    assert engine._is_action_blocked(act, m2_state) is False
    assert engine._persistent_failure_counts == {}


def test_force_stop_clears_hard_blocked_actions():
    """force_stop() must clear blocked keys, persistent failure counts, and match key."""
    engine = _make_bare_autopilot()
    engine._abort_event = threading.Event()
    engine._confirm_event = threading.Event()
    engine._skip_event = threading.Event()
    engine._request_tracker = SimpleNamespace(reset=lambda: None)

    done = GameAction(action_type=ActionType.CLICK_BUTTON, card_name="done")
    state = {
        "match_id": "match-3",
        "game_number": 1,
        "_bridge_game_state_id": 50,
        "_bridge_request_type": "DeclareBlockers",
        "pending_decision": "Declare Blockers",
        "turn": {"turn_number": 6, "phase": "Phase_Combat", "step": "Step_DeclareBlock"},
    }
    engine._refresh_blocked_action_window(state)
    for _ in range(5):
        engine._mark_action_blocked(done, state, "no progress")
    assert engine._is_action_blocked(done, state) is True

    engine.force_stop()
    assert engine._is_action_blocked(done, state) is False
    assert engine._persistent_failure_counts == {}
    assert engine._blocked_action_match_key is None


# ---------------------------------------------------------------------------
# 2. Urza's Bauble / Mishra's Bauble target polarity
# ---------------------------------------------------------------------------


URZAS_BAUBLE = (
    "{T}, Sacrifice this artifact: Look at a card at random in target player's hand. "
    "You draw a card at the beginning of the next turn's upkeep."
)
MISHRAS_BAUBLE = (
    "{T}, Sacrifice this artifact: Look at the top card of target player's library. "
    "Draw a card at the beginning of the next turn's upkeep."
)


@pytest.mark.parametrize(
    "oracle,expected",
    [
        (URZAS_BAUBLE, False),
        (MISHRAS_BAUBLE, False),
        ("Look at target player's hand. You gain 2 life.", False),
        ("Tap target permanent. Draw a card.", False),
        ("Look at target player's hand, then you may draw a card.", False),
        ("If target player controls a creature, you may draw a card.", False),
        # Controls: effects where the target / opponent actually benefits must stay True.
        ("Target player draws two cards.", True),
        ("Target player may draw a card.", True),
        ("Target player gains 3 life.", True),
        ("Target player gains that much life.", True),
        ("Target player gains life equal to the number of cards in their hand.", True),
        ("You and target player each draw a card.", True),
        ("You and target player each gain that much life.", True),
        ("Up to two target players gain 3 life.", True),
        ("Its controller may draw a card.", True),
        ("That creature's controller may draw a card.", True),
        ("Target creature's controller may draw a card.", True),
        ("Target creature's controller draws a card.", True),
        ("Target player may draw a card, then you may draw a card.", True),
        ("Target player may exile a card from their graveyard. If they do, they draw a card.", True),
        ("Target player may exile a card from their graveyard. If they do, they gain 3 life.", True),
    ],
)
def test_effect_mentions_benefit_distinguishes_caster_draw_from_target_draw(oracle, expected):
    assert effect_mentions_benefit(oracle) is expected


def test_urzas_and_mishras_bauble_target_gate_keeps_opponent_pick(monkeypatch):
    """Reported case (5cc6d8ed / d99f68e3): targeting opponent with Urza's Bauble
    must NOT be declined as 'could help the opponent's permanent'."""
    planner = ActionPlanner.__new__(ActionPlanner)
    decision = SimpleNamespace(slots=[SimpleNamespace(candidate_ids=[1, 2])], options=[])
    monkeypatch.setattr(planner, "_decision_source_is_harmful", lambda *a: None)
    monkeypatch.setattr(planner, "_target_highlights", lambda *a: {})
    monkeypatch.setattr(planner, "_battlefield_controllers", lambda *a: (1, {1: 1, 2: 2}))
    monkeypatch.setattr(planner, "_decision_source_instance", lambda *a: 0)
    monkeypatch.setattr(planner, "_recorded_kick", lambda *a: False)

    for bauble in (URZAS_BAUBLE, MISHRAS_BAUBLE):
        monkeypatch.setattr(planner, "_decision_source_oracle", lambda *a, _t=bauble: _t)
        assert planner._gate_harmful_llm_target_picks(decision, {}, ["tgt:2"]) == ["tgt:2"]
        assert planner._gate_harmful_llm_target_picks(decision, {}, ["tgt:1"]) == ["tgt:1"]

    # Control: "Target player draws two cards." targeting opponent without
    # acknowledged target_controllers MUST still be declined.
    monkeypatch.setattr(planner, "_decision_source_oracle", lambda *a: "Target player draws two cards.")
    assert planner._gate_harmful_llm_target_picks(decision, {}, ["tgt:2"]) == [DECLINE_DECISION]


# ---------------------------------------------------------------------------
# 3. Kicked lethal face burn at opponent's end step + CastingTimeOptions kick
# ---------------------------------------------------------------------------


def _burst_card(
    *,
    instance_id: int = 201,
    name: str = "Burst Lightning",
    mana_cost: str = "{R}",
    oracle_text: str = (
        "Kicker {4}\n"
        "Burst Lightning deals 2 damage to any target. "
        "If this spell was kicked, it deals 4 damage instead."
    ),
) -> dict:
    return {
        "instance_id": instance_id,
        "grp_id": 70000 + instance_id,
        "name": name,
        "mana_cost": mana_cost,
        "type_line": "Instant",
        "card_types": ["CardType_Instant"],
        "oracle_text": oracle_text,
        "controller_seat_id": 1,
        "owner_seat_id": 1,
    }


def _burst_state(
    *,
    untapped_mountains: int,
    untapped_islands: int = 0,
    their_life: int,
    hand: list[dict] | None = None,
    extra_hand: list[dict] | None = None,
) -> dict:
    lands = [
        {
            "instance_id": 10 + i,
            "name": "Mountain",
            "type_line": "Basic Land — Mountain",
            "card_types": ["CardType_Land"],
            "is_tapped": False,
            "controller_seat_id": 1,
            "owner_seat_id": 1,
        }
        for i in range(untapped_mountains)
    ] + [
        {
            "instance_id": 50 + i,
            "name": "Island",
            "type_line": "Basic Land — Island",
            "card_types": ["CardType_Land"],
            "is_tapped": False,
            "controller_seat_id": 1,
            "owner_seat_id": 1,
        }
        for i in range(untapped_islands)
    ]
    illusion = {
        "instance_id": 301,
        "name": "Illusion",
        "type_line": "Token Creature — Illusion",
        "card_types": ["CardType_Creature"],
        "power": 1,
        "toughness": 1,
        "controller_seat_id": 2,
        "owner_seat_id": 2,
    }
    cards = hand if hand is not None else [_burst_card(), *(extra_hand or [])]
    return {
        "local_seat_id": 1,
        "turn": {"turn_number": 24, "active_player": 2, "phase": "Phase_Ending", "step": "Step_End"},
        "players": [
            {"seat_id": 1, "is_local": True, "life_total": 18},
            {"seat_id": 2, "is_local": False, "life_total": their_life},
        ],
        "battlefield": [*lands, illusion],
        "hand": cards,
        "stack": [],
    }


def _end_step_menu(state: dict) -> PendingDecision:
    opts = [
        DecisionOption(
            option_id=f"idx:{i}",
            label=f"Cast {card['name']}",
            payable=True,
            meta={
                "actionType": "ActionType_Cast",
                "instanceId": card["instance_id"],
                "grpId": card.get("grp_id", 0),
            },
        )
        for i, card in enumerate(state["hand"])
    ]
    opts.append(DecisionOption(option_id="pass", label="Pass"))
    return PendingDecision(
        request_type="ActionsAvailable",
        request_id=(1, 1),
        options=tuple(opts),
        can_pass=True,
    )


def test_end_step_release_recognizes_kicked_burst_lightning_lethal():
    """With 5 mana and opponent at 4 life + a 1/1 Illusion, kicked Burst Lightning
    (4 dmg) is lethal now and must override the removal-keep check."""
    state = _burst_state(untapped_mountains=5, their_life=4)
    plan = end_step_release(_end_step_menu(state), state)
    assert plan is not None and plan.pick is not None
    assert plan.pick.name == "Burst Lightning"
    assert plan.pick.target == "opponent"
    assert plan.pick.damage == 4
    assert plan.pick.kick is True
    assert plan.face_total == 4
    assert "lethal" in plan.pick.why


def test_end_step_release_multi_spell_kicked_lethal_casts_kicks_and_targets_face():
    """With 6 mana and opponent at 6 life + a 1/1 Illusion, kicked Burst (4) + Shock (2)
    is lethal: end_step_release reports face_total=6 and ActionPlanner deterministically
    casts Burst Lightning, kicks it on CastingTimeOptions, and targets opponent."""
    shock = _burst_card(
        instance_id=202,
        name="Shock",
        mana_cost="{R}",
        oracle_text="Shock deals 2 damage to any target.",
    )
    state = _burst_state(untapped_mountains=6, their_life=6, extra_hand=[shock])
    menu = _end_step_menu(state)
    plan = end_step_release(menu, state)
    assert plan is not None and plan.pick is not None
    assert plan.pick.name == "Burst Lightning"
    assert plan.pick.target == "opponent"
    assert plan.pick.kick is True
    assert plan.face_total == 6
    assert "6 face damage now is lethal" in plan.pick.why

    # End-to-end through ActionPlanner.plan_decision_options with model down:
    class _DeadBackend:
        calls: list = []

        def complete(self, *args, **kwargs):
            raise RuntimeError("model down")

    planner = ActionPlanner(backend=_DeadBackend())
    # Step 1: ActionsAvailable -> picks Burst Lightning
    assert planner.plan_decision_options(menu, state) == ["idx:0"]
    # Step 2: CastingTimeOptions -> deterministically kicks Burst Lightning
    state["stack"] = [_burst_card(instance_id=201)]
    kicker_menu = PendingDecision(
        request_type="CastingTimeOptions",
        request_id=(1, 2),
        source_label="Burst Lightning",
        options=(
            DecisionOption(
                option_id="opt:0",
                label="Kicker {4}",
                payable=True,
                meta={"choiceKind": "kicker", "sourceId": 201},
            ),
            DecisionOption(
                option_id="opt:1",
                label="Done",
                payable=True,
                meta={"choiceKind": "done", "sourceId": 201},
            ),
        ),
    )
    assert planner.plan_decision_options(kicker_menu, state) == ["opt:0"]
    # Step 3: SelectTargets -> deterministically targets opponent (seat 2)
    target_menu = PendingDecision(
        request_type="SelectTargets",
        request_id=(1, 3),
        source_label="Burst Lightning",
        options=(
            DecisionOption(option_id="tgt:1", label="You"),
            DecisionOption(option_id="tgt:2", label="Opponent"),
            DecisionOption(option_id="tgt:301", label="Illusion"),
        ),
    )
    assert planner.plan_decision_options(target_menu, state) == ["tgt:2"]


def test_end_step_release_control_does_not_claim_kicked_lethal_when_unaffordable():
    """Control: with only 4 mana (kicker needs 5), Burst Lightning deals 2 (< 4 life)
    and must NOT falsely release at the opponent's face as lethal."""
    state = _burst_state(untapped_mountains=4, their_life=4)
    plan = end_step_release(_end_step_menu(state), state)
    assert plan is not None
    assert plan.pick is None or (plan.pick.target != "opponent" and "lethal" not in plan.pick.why)


def test_end_step_release_arena_o4_kicker_dialect_requires_five_mana():
    """Arena's {o4}/{oR} mana dialect must parse Kicker {o4} as 4 mana (total 5),
    NOT 1 mana (total 2)."""
    arena_burst = _burst_card(
        instance_id=203,
        mana_cost="{oR}",
        oracle_text=(
            "Kicker {o4}\n"
            "Burst Lightning deals 2 damage to any target. "
            "If this spell was kicked, it deals 4 damage instead."
        ),
    )
    # Control: 4 lands is NOT enough to kick {oR} + {o4} (needs 5).
    state_4 = _burst_state(untapped_mountains=4, their_life=4, hand=[arena_burst])
    plan_4 = end_step_release(_end_step_menu(state_4), state_4)
    assert plan_4 is not None
    assert plan_4.pick is None or (plan_4.pick.target != "opponent" and "lethal" not in plan_4.pick.why)

    # 5 lands IS enough for kicked 4-damage lethal.
    state_5 = _burst_state(untapped_mountains=5, their_life=4, hand=[arena_burst])
    plan_5 = end_step_release(_end_step_menu(state_5), state_5)
    assert plan_5 is not None and plan_5.pick is not None
    assert plan_5.pick.target == "opponent"
    assert plan_5.pick.damage == 4
    assert plan_5.pick.kick is True


@pytest.mark.parametrize(
    "name,mana_cost,oracle,mountains,islands,their_life",
    [
        (
            "Galvanic Blast",
            "{R}",
            "Galvanic Blast deals 2 damage to any target. Metalcraft — If you control three or more artifacts, Galvanic Blast deals 4 damage instead.",
            1,
            0,
            4,
        ),
        (
            "Slaying Fire",
            "{2}{R}",
            "Slaying Fire deals 3 damage to any target. Adamant — If at least three red mana was spent to cast this spell, it deals 4 damage instead.",
            1,
            2,
            4,
        ),
        (
            "Brimstone Volley",
            "{2}{R}",
            "Brimstone Volley deals 3 damage to any target. Morbid — Brimstone Volley deals 5 damage to that permanent or player instead if a creature died this turn.",
            3,
            0,
            5,
        ),
        (
            "Colored Kicker Burn",
            "{R}",
            "Kicker {2}{R}{R}\nColored Kicker Burn deals 2 damage to any target. If this spell was kicked, it deals 4 damage instead.",
            1,
            4,
            4,
        ),
    ],
)
def test_end_step_release_controls_reject_non_kicker_and_colored_kicker_false_lethal(
    name, mana_cost, oracle, mountains, islands, their_life
):
    """Controls: non-kicker conditional 'instead' spells (Galvanic Blast, Slaying Fire,
    Brimstone Volley) and colored kickers on insufficient colored lands must NOT trigger
    a false kicked-lethal override."""
    card = _burst_card(instance_id=205, name=name, mana_cost=mana_cost, oracle_text=oracle)
    state = _burst_state(
        untapped_mountains=mountains,
        untapped_islands=islands,
        their_life=their_life,
        hand=[card],
    )
    plan = end_step_release(_end_step_menu(state), state)
    assert plan is not None
    assert plan.pick is None or (plan.pick.target != "opponent" and "lethal" not in plan.pick.why)
