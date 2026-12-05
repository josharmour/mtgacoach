"""Regression tests for Discord bugs BUG-0AB8E850, BUG-0BB15DA6, and BUG-114FA0AF."""

from __future__ import annotations

from arenamcp.action_planner import ActionPlanner
from arenamcp.action_types import ActionType, GameAction
from arenamcp.autopilot_bridge import _BridgeSubmitMixin
from arenamcp.board_assessment import assess
from arenamcp.board_math_picks import board_math_option_pick, pure_team_counter_activation
from arenamcp.combat_strategy import combat_choice
from arenamcp.decision_memory import critical_decision, lethal_reach, mana_available
from arenamcp.decisions import DecisionOption, PendingDecision
from arenamcp.line_search_moves import _text_x_damage_spell, unmodelled_effect


class _FakeBridgeHost(_BridgeSubmitMixin):
    pass


# ---------------------------------------------------------------------------
# BUG-0AB8E850: Big-board #212 line-search attack stripped to 0 by losing_attackers
# ---------------------------------------------------------------------------


def _bug_0ab8e850_t16_state() -> tuple[dict, dict]:
    my_attackers = [
        (669, "Hare Apparent", 2, 2, 8),
        (740, "Rabbit", 1, 1, 12),
        (741, "Rabbit", 1, 1, 12),
        (742, "Hare Apparent", 2, 2, 12),
        (746, "Rabbit", 1, 1, 12),
        (747, "Rabbit", 1, 1, 12),
        (748, "Rabbit", 1, 1, 12),
        (749, "Rabbit", 1, 1, 12),
        (772, "Hare Apparent", 2, 2, 14),
        (776, "Rabbit", 1, 1, 14),
        (777, "Rabbit", 1, 1, 14),
        (778, "Rabbit", 1, 1, 14),
        (779, "Rabbit", 1, 1, 14),
        (780, "Rabbit", 1, 1, 14),
        (781, "Hare Apparent", 2, 2, 14),
        (785, "Rabbit", 1, 1, 14),
        (786, "Rabbit", 1, 1, 14),
        (787, "Rabbit", 1, 1, 14),
        (788, "Rabbit", 1, 1, 14),
        (789, "Rabbit", 1, 1, 14),
        (790, "Rabbit", 1, 1, 14),
    ]
    my_sick = [
        (840, "Hare Apparent", 2, 2, 16),
        (844, "Rabbit", 1, 1, 16),
        (845, "Rabbit", 1, 1, 16),
        (846, "Rabbit", 1, 1, 16),
        (847, "Rabbit", 1, 1, 16),
    ]
    opp_creatures = [
        (656, "Blightbeetle", 1, 1, [], False),
        (753, "Insect", 1, 1, ["flying", "deathtouch"], False),
        (754, "Insect", 1, 1, ["flying", "deathtouch"], False),
        (810, "Insect", 1, 1, ["flying", "deathtouch"], False),
        (811, "Insect", 1, 1, ["flying", "deathtouch"], False),
        (815, "Teacher's Pest", 1, 1, ["menace"], True),
        (821, "Ardyn, the Usurper", 4, 4, [], False),
        (831, "Insect", 1, 1, [], False),
        (837, "Hare Apparent", 5, 5, ["menace", "lifelink", "haste"], False),
    ]
    bf = []
    for iid, name, p, t, ent in my_attackers + my_sick:
        bf.append(
            {
                "instance_id": iid,
                "name": name,
                "power": p,
                "toughness": t,
                "controller_seat_id": 2,
                "owner_seat_id": 2,
                "is_tapped": False,
                "turn_entered_battlefield": ent,
                "card_types": ["Creature"],
                "type_line": "Creature",
                "keywords": [],
            }
        )
    for iid, name, p, t, kw, tapped in opp_creatures:
        bf.append(
            {
                "instance_id": iid,
                "name": name,
                "power": p,
                "toughness": t,
                "controller_seat_id": 1,
                "owner_seat_id": 1,
                "is_tapped": tapped,
                "turn_entered_battlefield": 12,
                "card_types": ["Creature"],
                "type_line": "Creature",
                "keywords": kw,
            }
        )
    bf.append(
        {
            "instance_id": 639,
            "name": "Grist, the Hunger Tide",
            "controller_seat_id": 1,
            "owner_seat_id": 1,
            "card_types": ["Planeswalker"],
            "type_line": "Legendary Planeswalker — Grist",
            "counters": {"Loyalty": 1},
            "oracle_text": "[+1]: Create a 1/1 black and green Insect creature token, then mill a card.",
        }
    )
    bf.append(
        {
            "instance_id": 799,
            "name": "Grist, the Plague Swarm",
            "controller_seat_id": 1,
            "owner_seat_id": 1,
            "card_types": ["Planeswalker"],
            "type_line": "Legendary Planeswalker — Grist",
            "counters": {"Loyalty": 6},
            "oracle_text": "[+1]: Create a 1/1 black and green Insect creature token, then mill two cards.",
        }
    )
    raw_attackers = [
        {
            "attackerInstanceId": iid,
            "legalDamageRecipients": [{"type": "DamageRecType_Player", "playerSystemSeatId": 1}],
            "mustAttack": False,
        }
        for iid, *_ in my_attackers
    ]
    pending = {
        "has_pending": True,
        "request_class": "DeclareAttackerRequest",
        "request_type": "DeclareAttackers",
        "attackers": raw_attackers,
    }
    state = {
        "turn": {
            "turn_number": 16,
            "active_player": 2,
            "priority_player": 2,
            "phase": "Phase_Combat",
            "step": "Step_DeclareAttack",
        },
        "players": [
            {"seat_id": 1, "life_total": 17, "is_local": False},
            {"seat_id": 2, "life_total": 11, "is_local": True},
        ],
        "battlefield": bf,
        "hand": [],
        "decision_context": {"type": "declare_attackers", "raw_attackers": raw_attackers},
    }
    return state, pending


def test_bug_0ab8e850_big_board_line_search_attack_not_stripped_by_losing_attackers(monkeypatch):
    from arenamcp import line_search as _ls

    orig_search = _ls.search_lines
    monkeypatch.setattr(
        _ls,
        "search_lines",
        lambda model, **kwargs: orig_search(model, **{**kwargs, "hard_ms": 5000.0}),
    )
    state, pending = _bug_0ab8e850_t16_state()
    choice = combat_choice(state)
    assert choice is not None
    assert len(choice.assignments) == 13
    assert choice.line_push is True

    host = _FakeBridgeHost()
    action = host._solver_attack_action(state)
    assert action is not None
    assert action.line_push is True
    assert len(action.attacker_names) == 13

    entries = host._attack_entries(action, action.attacker_names, state, pending)
    submitted_action, submitted_entries = host._prepare_attack_submission(
        action, action.attacker_names, entries, state, pending
    )
    assert len(submitted_entries) == 13
    assert len(submitted_action.attacker_names) == 13


def test_bug_0ab8e850_opposite_control_non_line_push_lone_rabbit_still_held():
    """Control: a normal (non-line_push) lone 1/1 attacking into a 5/5 lifelink is still held."""
    state = {
        "turn": {
            "turn_number": 10,
            "active_player": 2,
            "priority_player": 2,
            "phase": "Phase_Combat",
            "step": "Step_DeclareAttack",
        },
        "players": [
            {"seat_id": 1, "life_total": 17, "is_local": False},
            {"seat_id": 2, "life_total": 11, "is_local": True},
        ],
        "battlefield": [
            {
                "instance_id": 748,
                "name": "Rabbit",
                "power": 1,
                "toughness": 1,
                "controller_seat_id": 2,
                "owner_seat_id": 2,
                "is_tapped": False,
                "turn_entered_battlefield": 8,
                "card_types": ["Creature"],
                "type_line": "Creature",
                "keywords": [],
            },
            {
                "instance_id": 837,
                "name": "Hare Apparent",
                "power": 5,
                "toughness": 5,
                "controller_seat_id": 1,
                "owner_seat_id": 1,
                "is_tapped": False,
                "turn_entered_battlefield": 8,
                "card_types": ["Creature"],
                "type_line": "Creature",
                "keywords": ["lifelink"],
            },
        ],
        "hand": [],
    }
    raw_attackers = [
        {
            "attackerInstanceId": 748,
            "legalDamageRecipients": [{"type": "DamageRecType_Player", "playerSystemSeatId": 1}],
            "mustAttack": False,
        }
    ]
    pending = {
        "has_pending": True,
        "request_class": "DeclareAttackerRequest",
        "request_type": "DeclareAttackers",
        "attackers": raw_attackers,
    }
    state["decision_context"] = {"type": "declare_attackers", "raw_attackers": raw_attackers}
    action = GameAction(
        action_type=ActionType.DECLARE_ATTACKERS,
        attacker_names=["Rabbit"],
        attacker_targets={"Rabbit": "Opponent"},
        line_push=False,
    )
    host = _FakeBridgeHost()
    entries = host._attack_entries(action, action.attacker_names, state, pending)
    _submitted_action, submitted_entries = host._prepare_attack_submission(
        action, action.attacker_names, entries, state, pending
    )
    assert submitted_entries == []


# ---------------------------------------------------------------------------
# BUG-0BB15DA6: Volcanic Geyser ({X}{R}{R}) lethal reach & line_search modeling
# ---------------------------------------------------------------------------


def _volcanic_geyser_card(iid: int = 850) -> dict:
    return {
        "instance_id": iid,
        "name": "Volcanic Geyser",
        "mana_cost": "{X}{R}{R}",
        "type_line": "Instant",
        "card_types": ["Instant"],
        "oracle_text": "Volcanic Geyser deals X damage to any target.",
        "owner_seat_id": 2,
        "controller_seat_id": 2,
    }


def _volcanic_geyser_state(
    *,
    mountains: int = 30,
    treasures: int = 5,
    opp_life: int = 20,
    active_player: int = 2,
    phase: str = "Phase_Ending",
    step: str = "Step_End",
) -> tuple[dict, PendingDecision]:
    geyser = _volcanic_geyser_card()
    bf = [
        {
            "instance_id": 100 + i,
            "name": "Mountain",
            "type_line": "Basic Land — Mountain",
            "card_types": ["Land"],
            "subtypes": ["Mountain"],
            "oracle_text": "({T}: Add {R}.)",
            "color_production": ["Red"],
            "controller_seat_id": 2,
            "owner_seat_id": 2,
            "is_tapped": False,
        }
        for i in range(mountains)
    ] + [
        {
            "instance_id": 300 + i,
            "name": "Treasure",
            "type_line": "Token Artifact — Treasure",
            "card_types": ["Artifact"],
            "subtypes": ["Treasure"],
            "oracle_text": "{T}, Sacrifice this token: Add one mana of any color.",
            "controller_seat_id": 2,
            "owner_seat_id": 2,
            "is_tapped": False,
        }
        for i in range(treasures)
    ]
    bf.append(
        {
            "instance_id": 900,
            "name": "Vampire",
            "type_line": "Creature — Vampire",
            "card_types": ["Creature"],
            "power": 1,
            "toughness": 1,
            "controller_seat_id": 1,
            "owner_seat_id": 1,
            "is_tapped": False,
        }
    )
    state = {
        "turn": {
            "turn_number": 16 if active_player == 2 else 17,
            "active_player": active_player,
            "priority_player": 2,
            "phase": phase,
            "step": step,
        },
        "players": [
            {"seat_id": 1, "life_total": opp_life, "is_local": False},
            {"seat_id": 2, "life_total": 12, "is_local": True, "lands_played": 1},
        ],
        "battlefield": bf,
        "hand": [geyser],
        "stack": [],
    }
    decision = PendingDecision(
        request_id=(431, 1),
        request_type="ActionsAvailable",
        can_pass=True,
        options=(
            DecisionOption(
                option_id="idx:0",
                label="Cast Volcanic Geyser [OK]",
                payable=True,
                meta={"actionType": "ActionType_Cast", "instanceId": 850},
            ),
            DecisionOption(
                option_id="pass",
                label="Pass",
                payable=True,
                meta={"actionType": "ActionType_Pass"},
            ),
        ),
    )
    return state, decision


def test_text_x_damage_spell_parses_clean_and_fails_closed():
    assert _text_x_damage_spell(_volcanic_geyser_card()) == "any"
    assert unmodelled_effect(_volcanic_geyser_card()) == ""

    opp_only = {
        "name": "Mind Burn",
        "mana_cost": "{X}{R}",
        "type_line": "Sorcery",
        "oracle_text": "Mind Burn deals X damage to target opponent.",
    }
    assert _text_x_damage_spell(opp_only) == "opponent"
    assert unmodelled_effect(opp_only) == ""

    each_player = {
        "name": "Symmetry Flare",
        "mana_cost": "{X}{R}",
        "type_line": "Sorcery",
        "oracle_text": "Symmetry Flare deals X damage to each player.",
    }
    assert _text_x_damage_spell(each_player) == "each_player"

    # Opposite controls: complex X damage spells fail closed.
    for complex_card in (
        {
            "name": "Banefire",
            "mana_cost": "{X}{R}",
            "type_line": "Sorcery",
            "oracle_text": "Banefire deals X damage to any target. If X is 5 or more, this spell can't be countered.",
        },
        {
            "name": "Crackle with Power",
            "mana_cost": "{X}{X}{X}{R}{R}",
            "type_line": "Sorcery",
            "oracle_text": "Crackle with Power deals five times X damage to each of up to X targets.",
        },
        {
            "name": "Fireball",
            "mana_cost": "{X}{R}",
            "type_line": "Sorcery",
            "oracle_text": "Fireball deals X damage divided evenly, rounded down, among any number of targets.",
        },
    ):
        assert _text_x_damage_spell(complex_card) is None, complex_card["name"]
        assert unmodelled_effect(complex_card) == "its X cost", complex_card["name"]


def test_bug_0bb15da6_volcanic_geyser_detected_as_lethal_and_prioritized():
    # Turn 16 End Step (our turn): 30 Mountains + 5 Treasures vs 20 life -> lethal!
    state, decision = _volcanic_geyser_state(mountains=30, treasures=5, opp_life=20, active_player=2)
    assert mana_available(state) >= 35
    reach = lethal_reach(decision, state)
    assert reach is not None
    assert reach.damage >= 20
    assert critical_decision(decision, state).startswith("within lethal reach:")

    assessment = assess(state)
    assert assessment is not None
    assert assessment.posture == "lethal"
    assert assessment.line_search.best.win_at == 1
    assert "Volcanic Geyser" in assessment.line_search.best.steps[0].casts

    planner = ActionPlanner.__new__(ActionPlanner)
    concerns = planner._second_look_concerns(
        decision, state, ["pass"], "Pass to hold Volcanic Geyser.", assessment.line_search, {}
    )
    assert any(kind == "missed_lethal_cast" for kind, _ in concerns)

    picked, _why = board_math_option_pick(decision, state)
    assert picked == ["idx:0"]

    # Turn 17 Opponent's Main 1: lethal_reach STILL fires so opponent-turn call stays high effort!
    opp_state, opp_decision = _volcanic_geyser_state(
        mountains=30,
        treasures=5,
        opp_life=20,
        active_player=1,
        phase="Phase_Main1",
        step="Step_None",
    )
    opp_reach = lethal_reach(opp_decision, opp_state)
    assert opp_reach is not None
    assert opp_reach.damage >= 20
    assert critical_decision(opp_decision, opp_state).startswith("within lethal reach:")


def test_bug_0bb15da6_opposite_control_insufficient_mana_not_lethal():
    """Control: 5 Mountains (max X=3) vs 20 life is NOT lethal."""
    state, decision = _volcanic_geyser_state(mountains=5, treasures=0, opp_life=20, active_player=2)
    assert lethal_reach(decision, state) is None
    assessment = assess(state)
    assert assessment is not None
    assert assessment.posture != "lethal"

    planner = ActionPlanner.__new__(ActionPlanner)
    concerns = planner._second_look_concerns(
        decision, state, ["pass"], "Pass to hold Volcanic Geyser.", assessment.line_search, {}
    )
    assert not any(kind == "missed_lethal_cast" for kind, _ in concerns)


# ---------------------------------------------------------------------------
# BUG-114FA0AF: Abandoned Air Temple pure team +1/+1 counter activation
# ---------------------------------------------------------------------------


def _bug_114fa0af_state(
    *,
    phase: str = "Phase_Main1",
    step: str = "Step_None",
    hand: list[dict] | None = None,
    stack: list[dict] | None = None,
    opp_creatures: list[dict] | None = None,
    temple_oracle: str = (
        "This land enters tapped unless you control a basic land.\n"
        "{oT}: Add {oW}.\n"
        "{o3oW}, {oT}: Put a +1/+1 counter on each creature you control."
    ),
) -> tuple[dict, PendingDecision]:
    if opp_creatures is None:
        opp_creatures = [
            {
                "instance_id": 367,
                "name": "Brigid, Clachan's Heart",
                "power": 3,
                "toughness": 2,
                "controller_seat_id": 2,
                "owner_seat_id": 2,
                "is_tapped": False,
                "card_types": ["Creature"],
                "type_line": "Legendary Creature — Kithkin",
                "keywords": [],
            },
            {
                "instance_id": 430,
                "name": "Stadium Headliner",
                "power": 1,
                "toughness": 1,
                "controller_seat_id": 2,
                "owner_seat_id": 2,
                "is_tapped": False,
                "card_types": ["Creature"],
                "type_line": "Creature",
                "keywords": [],
            },
            {
                "instance_id": 455,
                "name": "Sanguine Evangelist",
                "power": 2,
                "toughness": 1,
                "controller_seat_id": 2,
                "owner_seat_id": 2,
                "is_tapped": False,
                "card_types": ["Creature"],
                "type_line": "Creature",
                "keywords": [],
            },
        ]
    bf = [
        {
            "instance_id": 349 + i,
            "name": "Plains",
            "type_line": "Basic Land — Plains",
            "card_types": ["Land"],
            "subtypes": ["Plains"],
            "oracle_text": "({oT}: Add {oW}.)",
            "color_production": ["White"],
            "controller_seat_id": 1,
            "owner_seat_id": 1,
            "is_tapped": False,
        }
        for i in range(6)
    ]
    bf.extend(
        [
            {
                "instance_id": 443,
                "name": "Abandoned Air Temple",
                "type_line": "Land",
                "card_types": ["Land"],
                "oracle_text": temple_oracle,
                "color_production": ["White"],
                "controller_seat_id": 1,
                "owner_seat_id": 1,
                "is_tapped": False,
            },
            {
                "instance_id": 350,
                "name": "Optimistic Scavenger",
                "type_line": "Creature — Human Scout",
                "card_types": ["Creature"],
                "power": 19,
                "toughness": 17,
                "keywords": ["lifelink", "first strike"],
                "counters": {"P1P1": 9},
                "controller_seat_id": 1,
                "owner_seat_id": 1,
                "is_tapped": phase == "Phase_Combat",
                "is_attacking": phase == "Phase_Combat",
                "turn_entered_battlefield": 4,
            },
            {
                "instance_id": 556,
                "name": "Skyward Spider",
                "type_line": "Creature — Spider",
                "card_types": ["Creature"],
                "power": 2,
                "toughness": 2,
                "keywords": [],
                "counters": {},
                "oracle_text": "Ward {o2}\nThis creature has flying as long as it's modified.",
                "controller_seat_id": 1,
                "owner_seat_id": 1,
                "is_tapped": phase == "Phase_Combat",
                "is_attacking": phase == "Phase_Combat",
                "turn_entered_battlefield": 22,
            },
        ]
    )
    bf.extend(opp_creatures)
    state = {
        "turn": {
            "turn_number": 24,
            "active_player": 1,
            "priority_player": 1,
            "phase": phase,
            "step": step,
        },
        "players": [
            {"seat_id": 1, "life_total": 57, "is_local": True, "lands_played": 1},
            {"seat_id": 2, "life_total": 5, "is_local": False},
        ],
        "battlefield": bf,
        "hand": hand if hand is not None else [],
        "hand_complete": True,
        "stack": stack if stack is not None else [],
    }
    decision = PendingDecision(
        request_id=(825, 1),
        request_type="ActionsAvailable",
        can_pass=True,
        options=(
            DecisionOption(
                option_id="idx:0",
                label="Activate Ability: Abandoned Air Temple [OK]",
                payable=True,
                meta={"actionType": "ActionType_Activate", "instanceId": 443, "abilityGrpId": 192868},
            ),
            DecisionOption(
                option_id="pass",
                label="Pass",
                payable=True,
                meta={"actionType": "ActionType_Pass"},
            ),
        ),
    )
    return state, decision


def test_bug_114fa0af_activates_abandoned_air_temple_in_main1_and_declare_attack():
    # Turn 24 Main 1 (after false_lethal sets aside ['pass'], fallback must activate Abandoned Air Temple!)
    state_m1, decision_m1 = _bug_114fa0af_state(phase="Phase_Main1", step="Step_None")
    picked, why = board_math_option_pick(decision_m1, state_m1)
    assert picked == ["idx:0"]
    assert "Abandoned Air Temple" in why
    assert "Skyward Spider" in why

    planner = ActionPlanner.__new__(ActionPlanner)
    concerns_m1 = planner._second_look_concerns(decision_m1, state_m1, ["pass"], "Pass to combat.", None, {})
    assert any(kind == "team_counter_activation" for kind, _ in concerns_m1)

    # Turn 24 Step_DeclareAttack (before blockers: activating gives Skyward Spider flying!)
    state_atk, decision_atk = _bug_114fa0af_state(phase="Phase_Combat", step="Step_DeclareAttack")
    picked_atk, why_atk = board_math_option_pick(decision_atk, state_atk)
    assert picked_atk == ["idx:0"]
    assert "Skyward Spider" in why_atk

    concerns_atk = planner._second_look_concerns(
        decision_atk, state_atk, ["pass"], "Pass to blockers.", None, {}
    )
    assert any(kind == "team_counter_activation" for kind, _ in concerns_atk)


def test_bug_114fa0af_opposite_controls_respect_instants_stack_counter_prevention_and_lethal():
    # Control 1: Flash spell in hand (Shardmage's Rescue) -> allow holding mana for instant-speed play
    rescue = {
        "instance_id": 550,
        "name": "Shardmage's Rescue",
        "type_line": "Enchantment — Aura",
        "card_types": ["Enchantment"],
        "mana_cost": "{W}",
        "oracle_text": "Flash\nEnchant creature you control\nEnchanted creature gets +1/+1.",
    }
    state_flash, decision_flash = _bug_114fa0af_state(hand=[rescue])
    assert pure_team_counter_activation(decision_flash, state_flash) is None
    picked_flash, _ = board_math_option_pick(decision_flash, state_flash)
    assert picked_flash == ["pass"]

    # Control 2: Opponent controls Blightbeetle ("can't have +1/+1 counters") -> do NOT activate
    blightbeetle = {
        "instance_id": 656,
        "name": "Blightbeetle",
        "power": 1,
        "toughness": 1,
        "controller_seat_id": 2,
        "owner_seat_id": 2,
        "is_tapped": False,
        "card_types": ["Creature"],
        "type_line": "Creature — Insect",
        "oracle_text": "Protection from green\nCreatures your opponents control can't have +1/+1 counters put on them.",
    }
    state_beetle, decision_beetle = _bug_114fa0af_state(opp_creatures=[blightbeetle])
    assert pure_team_counter_activation(decision_beetle, state_beetle) is None

    # Control 3: Non-empty stack (our Shardmage's Rescue resolving) -> pass and let it resolve
    state_stack, decision_stack = _bug_114fa0af_state(
        stack=[{"name": "Shardmage's Rescue", "controller_seat_id": 1}]
    )
    assert pure_team_counter_activation(decision_stack, state_stack) is None

    # Control 4: Destructive sacrifice cost -> do NOT auto-activate
    state_sac, decision_sac = _bug_114fa0af_state(
        temple_oracle="{3}{W}, {T}, Sacrifice this land: Put a +1/+1 counter on each creature you control."
    )
    assert pure_team_counter_activation(decision_sac, state_sac) is None

    # Control 5: Already provably lethal on board (no opponent blockers vs 19/17 at 5 life) -> pass to win
    state_lethal, decision_lethal = _bug_114fa0af_state(opp_creatures=[])
    assert pure_team_counter_activation(decision_lethal, state_lethal) is None

    # Control 6: Sorcery-speed creature in hand during Main 1 / Step_DeclareAttack -> do not strand Main 2 cast
    sorcery_creature = {
        "instance_id": 610,
        "name": "Serra Angel",
        "type_line": "Creature — Angel",
        "card_types": ["Creature"],
        "mana_cost": "{3}{W}{W}",
        "oracle_text": "Flying, vigilance",
    }
    state_m1_hand, dec_m1_hand = _bug_114fa0af_state(phase="Phase_Main1", hand=[sorcery_creature])
    assert pure_team_counter_activation(dec_m1_hand, state_m1_hand) is None
    state_atk_hand, dec_atk_hand = _bug_114fa0af_state(
        phase="Phase_Combat", step="Step_DeclareAttack", hand=[sorcery_creature]
    )
    assert pure_team_counter_activation(dec_atk_hand, state_atk_hand) is None

    # Control 7: Battlefield instant-speed mana sink (Clue token) -> allow holding mana for sink
    state_clue, dec_clue = _bug_114fa0af_state()
    state_clue["battlefield"].append(
        {
            "instance_id": 777,
            "name": "Clue",
            "type_line": "Token Artifact — Clue",
            "card_types": ["Artifact"],
            "controller_seat_id": 1,
            "owner_seat_id": 1,
            "is_tapped": False,
            "oracle_text": "{2}, Sacrifice this artifact: Draw a card.",
        }
    )
    assert pure_team_counter_activation(dec_clue, state_clue) is None

    # Control 8: Symmetric counter prevention (Solemnity) on our own board -> do not activate
    state_sol, dec_sol = _bug_114fa0af_state()
    state_sol["battlefield"].append(
        {
            "instance_id": 778,
            "name": "Solemnity",
            "type_line": "Enchantment",
            "card_types": ["Enchantment"],
            "controller_seat_id": 1,
            "owner_seat_id": 1,
            "oracle_text": "Players can't get counters.\nCounters can't be put on artifacts, creatures, enchantments, or lands.",
        }
    )
    assert pure_team_counter_activation(dec_sol, state_sol) is None


def test_review_hardening_x_damage_removal_dialect_and_opponent_turn_control():
    # Arena {oXoRoR} dialect normalizes cleanly in _text_x_damage_spell and lethal_reach
    arena_geyser = {**_volcanic_geyser_card(), "mana_cost": "{oXoRoR}"}
    assert _text_x_damage_spell(arena_geyser) == "any"
    assert unmodelled_effect(arena_geyser) == ""

    # Creature removal via Volcanic Geyser (instant held to kill 12/4 flyer) and sorcery X-burn (cast on T)
    state, _dec = _volcanic_geyser_state(
        mountains=6, treasures=0, opp_life=20, active_player=2, phase="Phase_Main1", step="Step_None"
    )
    state["battlefield"] = [c for c in state["battlefield"] if c.get("instance_id") != 900]
    state["battlefield"].append(
        {
            "instance_id": 901,
            "name": "Lethal Threat",
            "type_line": "Creature — Demon",
            "card_types": ["Creature"],
            "power": 12,
            "toughness": 4,
            "keywords": ["flying"],
            "controller_seat_id": 1,
            "owner_seat_id": 1,
            "is_tapped": False,
            "turn_entered_battlefield": 10,
        }
    )
    # Without X-damage removal, 12/4 flyer kills us from 12 life; with Volcanic Geyser (instant) we hold & survive.
    assessment = assess(state)
    assert assessment is not None
    assert assessment.line_search is not None
    assert assessment.line_search.best.outcome == "alive"
    assert "Volcanic Geyser" in assessment.line_search.best.steps[0].held

    # Sorcery-speed single-{X} burn (Blaze) casts immediately on T targeting Lethal Threat.
    state["hand"] = [
        {
            "instance_id": 851,
            "name": "Blaze",
            "mana_cost": "{X}{R}",
            "type_line": "Sorcery",
            "card_types": ["Sorcery"],
            "oracle_text": "Blaze deals X damage to any target.",
            "owner_seat_id": 2,
            "controller_seat_id": 2,
        }
    ]
    blaze_assess = assess(state)
    assert blaze_assess is not None and blaze_assess.line_search is not None
    blaze_best = blaze_assess.line_search.best
    assert blaze_best.outcome == "alive"
    assert "Blaze" in blaze_best.steps[0].casts
    assert any(tgt == "Lethal Threat" for _name, tgt in blaze_best.steps[0].targets)

    # Opponent-turn tapped-down control: 17 tapped + 3 untapped Mountains vs opp at 18 life
    opp_state, opp_dec = _volcanic_geyser_state(
        mountains=20, treasures=0, opp_life=18, active_player=1, phase="Phase_Main1", step="Step_None"
    )
    tapped = 0
    for card in opp_state["battlefield"]:
        if card.get("name") == "Mountain" and tapped < 17:
            card["is_tapped"] = True
            tapped += 1
    opp_assess = assess(opp_state)
    planner = ActionPlanner.__new__(ActionPlanner)
    concerns = planner._second_look_concerns(
        opp_dec, opp_state, ["pass"], "Wait to untap.", opp_assess.line_search if opp_assess else None, {}
    )
    assert not any(kind == "missed_lethal_cast" for kind, _ in concerns)
    assert "missed_lethal_cast" in ActionPlanner._HARD_SECOND_LOOK_CONCERNS
    assert "team_counter_activation" in ActionPlanner._HARD_SECOND_LOOK_CONCERNS
