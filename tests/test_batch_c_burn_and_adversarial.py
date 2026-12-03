"""Batch C regression & opposite-control tests: Burn fixes, on-draw STABILIZE, and 1-ply removal/sweeper risk."""

from __future__ import annotations

from arenamcp.action_planner import ActionPlanner
from arenamcp.action_types import ActionPlan, ActionType, GameAction
from arenamcp.board_assessment import ROLE_DEFENDER, assess
from arenamcp.combat_keywords import with_attached_keywords
from arenamcp.combat_solver import evaluate_attack
from arenamcp.decision_memory import _damage_may_kill, burn_kills_nothing
from arenamcp.line_search_moves import Moves


def _card(iid: int, name: str, seat: int, **extra) -> dict:
    base = {
        "instance_id": iid,
        "name": name,
        "controller_seat_id": seat,
        "owner_seat_id": seat,
        "is_tapped": False,
        "type_line": "Creature",
        "oracle_text": "",
    }
    base.update(extra)
    return base


def test_aura_granted_trample_prevents_crackback_guard_false_survival_hold():
    """Reported #6404: 11/9 Optimistic Scavenger wearing Aura granting trample still kills through 3/2 Slickshot."""
    scavenger = _card(
        201,
        "Optimistic Scavenger",
        2,
        power=11,
        toughness=9,
        keywords=["Flying", "First Strike"],
    )
    audacity = _card(
        202,
        "Audacity",
        2,
        type_line="Enchantment — Aura",
        attached_to_id=201,
        oracle_text="Enchant creature\nEnchanted creature gets +2/+0 and has trample.",
    )
    slickshot = _card(
        101,
        "Slickshot Show-Off",
        1,
        power=3,
        toughness=2,
        keywords=["Flying"],
    )
    state = {
        "turn": {"turn_number": 9, "active_player": 1, "priority_player": 1, "step": "Step_DeclareAttack"},
        "players": [
            {"seat_id": 1, "is_local": True, "life_total": 1},
            {"seat_id": 2, "is_local": False, "life_total": 8},
        ],
        "battlefield": [scavenger, audacity, slickshot],
        "hand": [],
    }
    merged = with_attached_keywords([scavenger], state["battlefield"])
    assert "trample" in [k.lower() for k in merged[0]["keywords"]]

    # Holding Slickshot back STILL takes 11 - 2 = 9 trample damage -> lethal at 1 life!
    hold_res = evaluate_attack([], [slickshot], [], 8, 1, [scavenger], state=state)
    assert hold_res.worst_case_crackback >= 9

    planner = ActionPlanner(backend=None, land_drop_first=False)
    plan = ActionPlan(
        actions=[
            GameAction(
                action_type=ActionType.DECLARE_ATTACKERS,
                attacker_names=["Slickshot Show-Off"],
                attacker_instance_ids=[101],
            )
        ]
    )
    planner._check_attack_crackback(plan, state, {"type": "declare_attackers"})
    # Must NOT pull Slickshot back when holding still leaves us dead (1 - 9 = -8 <= 0).
    assert plan.actions[0].attacker_instance_ids == [101]

    # Opposite control: WITHOUT trample aura, holding flying Slickshot stops all 11 damage (keeps us at 1 > 0).
    state_no_trample = dict(state, battlefield=[scavenger, slickshot])
    plan_ctrl = ActionPlan(
        actions=[
            GameAction(
                action_type=ActionType.DECLARE_ATTACKERS,
                attacker_names=["Slickshot Show-Off"],
                attacker_instance_ids=[101],
            )
        ]
    )
    planner._check_attack_crackback(plan_ctrl, state_no_trample, {"type": "declare_attackers"})
    assert plan_ctrl.actions[0].attacker_instance_ids == []


def test_instant_burn_respects_marked_damage_and_pending_stack_damage():
    """Reported #6372 T6: 3-dmg Lightning Strike kills 0/4 Dalkovan Packbeasts after 1 dmg from Tectonic Hazard."""
    packbeasts = _card(301, "Dalkovan Packbeasts", 2, power=0, toughness=4)
    strike_oracle = "Lightning Strike deals 3 damage to any target."
    strike_card = _card(
        102,
        "Lightning Strike",
        1,
        type_line="Instant",
        mana_cost="{1}{R}",
        oracle_text=strike_oracle,
    )
    base_state = {
        "turn": {"turn_number": 6, "active_player": 1, "priority_player": 1, "phase": "Phase_Main1"},
        "players": [
            {"seat_id": 1, "is_local": True, "life_total": 14},
            {"seat_id": 2, "is_local": False, "life_total": 12},
        ],
        "battlefield": [
            _card(11, "Mountain", 1, type_line="Basic Land — Mountain"),
            _card(12, "Mountain", 1, type_line="Basic Land — Mountain"),
            packbeasts,
        ],
        "hand": [strike_card],
        "stack": [],
    }
    # Opposite control: undamaged 0/4 with empty stack -> 3 damage cannot kill it.
    assert burn_kills_nothing(strike_oracle, base_state, castable=strike_card) is True

    # Case 1: marked damage via `damage_taken` / `marked_damage` field.
    assert _damage_may_kill({**packbeasts, "damage_taken": 1}, 3) is True
    assert _damage_may_kill({**packbeasts, "marked_damage": 1}, 3) is True

    # Case 2: Tectonic Hazard (1 dmg to each creature) is pending on our stack -> Strike finishes the 0/4!
    hazard_on_stack = _card(
        103,
        "Tectonic Hazard",
        1,
        type_line="Sorcery",
        oracle_text="Tectonic Hazard deals 1 damage to each opponent and each creature they control.",
    )
    state_with_stack = dict(base_state, stack=[hazard_on_stack])
    assert burn_kills_nothing(strike_oracle, state_with_stack, castable=strike_card) is False


def test_on_draw_stabilize_role_and_low_life_shock_land_flag():
    """Phase 2: early behind-on-draw triggers STABILIZE posture, and <=12 life flags shock lands."""
    state = {
        "on_play": False,
        "turn": {"turn_number": 3, "active_player": 1, "priority_player": 1, "phase": "Phase_Main1"},
        "players": [
            {"seat_id": 1, "is_local": True, "life_total": 16},
            {"seat_id": 2, "is_local": False, "life_total": 20},
        ],
        "battlefield": [
            _card(11, "Mountain", 1, type_line="Basic Land — Mountain"),
            _card(12, "Mountain", 1, type_line="Basic Land — Mountain"),
            _card(21, "Forest", 2, type_line="Basic Land — Forest"),
            _card(22, "Forest", 2, type_line="Basic Land — Forest"),
            _card(23, "Forest", 2, type_line="Basic Land — Forest"),
            _card(201, "Grizzly Bears", 2, power=2, toughness=2),
            _card(202, "Centaur Courser", 2, power=3, toughness=3),
        ],
        "hand": [
            _card(
                101,
                "Sacred Foundry",
                1,
                type_line="Land — Mountain Plains",
                oracle_text="As Sacred Foundry enters, you may pay 2 life. If you don't, it enters tapped.",
            )
        ],
        "zones": {"opponent_hand_count": 3},
    }
    facts = assess(state)
    assert facts.role == ROLE_DEFENDER
    assert "STABILIZE on the draw" in facts.role_reason
    # At 16 life (>12), shock-land low-life flag must NOT fire.
    assert not any("LOW LIFE" in f for f in facts.flags)

    # Low-life (<=12) control: Sacred Foundry triggers explicit tapped-entry warning.
    state_low = dict(
        state,
        players=[
            {"seat_id": 1, "is_local": True, "life_total": 10},
            {"seat_id": 2, "is_local": False, "life_total": 20},
        ],
    )
    facts_low = assess(state_low)
    assert any("LOW LIFE (10): enter shock land (Sacred Foundry)" in f for f in facts_low.flags)

    # Opposite control: on the play at 16 life does NOT emit STABILIZE on the draw.
    state_ctrl = dict(state, on_play=True)
    facts_ctrl = assess(state_ctrl)
    assert "STABILIZE on the draw" not in facts_ctrl.role_reason
    assert not any("LOW LIFE" in f for f in facts_ctrl.flags)


def test_adversarial_one_ply_sweeper_overcommitment_risk_and_empty_board_control():
    """Phase 2: 1-ply sweeper risk penalizes adding a 3rd non-haste body into 4W open mana, not empty boards."""

    class _FakeNode:
        k = 0
        abs_turn = 4

    class _FakeMid:
        node = _FakeNode()
        ours: list[dict] = []

    moves = Moves.__new__(Moves)
    moves.opp_open_mana = 4
    moves.opp_hand_count = 3
    moves.opp_open_colors = {"W", "U"}
    moves.model = type("M", (), {"format_name": "Ladder"})()
    moves.material = lambda b: float(b.get("power", 2)) + 0.5 * float(b.get("toughness", 2))

    b1 = _card(1, "Hired Claw", 1, power=1, toughness=2)
    b2 = _card(2, "Slickshot", 1, power=2, toughness=2)
    b3 = _card(3, "Emberheart Challenger", 1, power=2, toughness=2)

    mid = _FakeMid()
    mid.ours = [b1, b2, b3]
    risk_overcommit = moves._compute_adversarial_risk(mid, [b1, b2])
    assert risk_overcommit > 0.0

    # Opposite control 1: curving out onto an empty/1-creature board is NEVER penalized.
    mid_curve = _FakeMid()
    mid_curve.ours = [b1, b2]
    assert moves._compute_adversarial_risk(mid_curve, [b1]) == 0.0

    # Opposite control 2: opponent tapped out (0 open mana) -> zero risk.
    moves.opp_open_mana = 0
    assert moves._compute_adversarial_risk(mid, [b1, b2]) == 0.0

    # Opposite control 3: opponent has only 1 open mana -> sweeper risk does NOT trigger.
    moves.opp_open_mana = 1
    assert moves._compute_adversarial_risk(mid, [b1, b2]) == 0.0


def test_with_attached_keywords_ignores_activated_gains_reminder_and_loses_all():
    """Reviewer P1 #13: static 'has' only; no false positives from activated gains, reminder text, or Frogify."""
    bear = _card(501, "Grizzly Bears", 2, power=2, toughness=2, keywords=[])
    reach_aura = _card(
        502,
        "Spider Umbra",
        2,
        type_line="Enchantment — Aura",
        attached_to_id=501,
        oracle_text="Enchanted creature gets +1/+1 and has reach. (It can block creatures with flying.)",
    )
    act_equip = _card(
        503,
        "Fire Sword",
        2,
        type_line="Artifact — Equipment",
        attached_to_id=501,
        oracle_text="{1}{R}: Equipped creature gains first strike until end of turn.",
    )
    merged = with_attached_keywords([bear], [bear, reach_aura, act_equip])
    kws = {k.lower() for k in merged[0]["keywords"]}
    assert "reach" in kws
    assert "flying" not in kws
    assert "first strike" not in kws

    # Opposite control: 'loses all abilities' suppresses attachment keyword grants.
    frogify = _card(
        504,
        "Witness Protection",
        1,
        type_line="Enchantment — Aura",
        attached_to_id=501,
        oracle_text="Enchanted creature loses all abilities and is a green and white Citizen creature with base power and toughness 1/1.",
    )
    suppressed = with_attached_keywords([bear], [bear, reach_aura, frogify])
    assert suppressed[0]["keywords"] == []


def test_gre_turn_parity_on_draw_stabilize_and_targeted_stack_burn():
    """Reviewer P1 #11 & P1 #12: live GRE T4 parity infers on_draw without on_play key; stack 'targeting' counts."""
    state_t4_draw = {
        "turn": {"turn_number": 4, "active_player": 1, "priority_player": 1, "phase": "Phase_Main1"},
        "players": [
            {"seat_id": 1, "is_local": True, "life_total": 16},
            {"seat_id": 2, "is_local": False, "life_total": 20},
        ],
        "battlefield": [
            _card(11, "Mountain", 1, type_line="Basic Land — Mountain"),
            _card(12, "Mountain", 1, type_line="Basic Land — Mountain"),
            _card(21, "Forest", 2, type_line="Basic Land — Forest"),
            _card(22, "Forest", 2, type_line="Basic Land — Forest"),
            _card(201, "Grizzly Bears", 2, power=2, toughness=2),
            _card(202, "Centaur Courser", 2, power=3, toughness=3),
        ],
        "hand": [],
        "zones": {"opponent_hand_count": 3},
    }
    facts = assess(state_t4_draw)
    assert facts.role == ROLE_DEFENDER
    assert "STABILIZE on the draw" in facts.role_reason

    # Arena 'targeting' field on a stack Shock (2 dmg) makes 3-dmg Strike finish a 5-toughness creature.
    giant = _card(601, "Hill Giant", 2, power=3, toughness=5)
    strike = _card(
        102,
        "Lightning Strike",
        1,
        type_line="Instant",
        mana_cost="{1}{R}",
        oracle_text="Lightning Strike deals 3 damage to any target.",
    )
    shock_on_stack = _card(
        104,
        "Shock",
        1,
        type_line="Instant",
        mana_cost="{R}",
        oracle_text="Shock deals 2 damage to any target.",
        targeting=[601],
    )
    st = {
        "turn": {"turn_number": 6, "active_player": 1, "priority_player": 1, "phase": "Phase_Main1"},
        "players": [
            {"seat_id": 1, "is_local": True, "life_total": 14},
            {"seat_id": 2, "is_local": False, "life_total": 12},
        ],
        "battlefield": [
            _card(11, "Mountain", 1, type_line="Basic Land — Mountain"),
            _card(12, "Mountain", 1, type_line="Basic Land — Mountain"),
            giant,
        ],
        "hand": [strike],
        "stack": [shock_on_stack],
    }
    assert burn_kills_nothing(strike["oracle_text"], st, castable=strike) is False


def test_end_to_end_search_lines_applies_adversarial_sweeper_risk():
    """Reviewer P0 #2: real search_lines() passes mid.node.ours so adding a 3rd body into 4W mana adds risk."""
    from arenamcp.board_model import build_board_model
    from arenamcp.line_search import search_lines

    state = {
        "turn": {"turn_number": 4, "active_player": 1, "priority_player": 1, "phase": "Phase_Main1"},
        "players": [
            {"seat_id": 1, "is_local": True, "life_total": 20},
            {"seat_id": 2, "is_local": False, "life_total": 20},
        ],
        "battlefield": [
            _card(11, "Mountain", 1, type_line="Basic Land — Mountain"),
            _card(12, "Mountain", 1, type_line="Basic Land — Mountain"),
            _card(1, "Hired Claw", 1, power=1, toughness=2),
            _card(2, "Slickshot", 1, power=2, toughness=2),
            _card(21, "Plains", 2, type_line="Basic Land — Plains", is_tapped=False),
            _card(22, "Plains", 2, type_line="Basic Land — Plains", is_tapped=False),
            _card(23, "Island", 2, type_line="Basic Land — Island", is_tapped=False),
            _card(24, "Island", 2, type_line="Basic Land — Island", is_tapped=False),
        ],
        "hand": [
            _card(
                3,
                "Emberheart Challenger",
                1,
                type_line="Creature — Mouse",
                mana_cost="{1}{R}",
                power=2,
                toughness=2,
            )
        ],
        "zones": {"opponent_hand_count": 3},
    }
    model = build_board_model(state)
    assert model is not None
    res_open = search_lines(model, survival=False, lethal_now=False, hard_ms=1e9)
    cast_open = [
        line for line in res_open.lines if line.steps and "Emberheart Challenger" in line.steps[0].casts
    ]
    assert cast_open, "Expected a line casting Emberheart Challenger"

    # Opposite control: identical board with opponent tapped out -> higher score (zero sweeper risk).
    state_tapped = dict(
        state,
        battlefield=[
            {**c, "is_tapped": True} if c.get("controller_seat_id") == 2 else c for c in state["battlefield"]
        ],
    )
    model_tapped = build_board_model(state_tapped)
    assert model_tapped is not None
    res_tapped = search_lines(model_tapped, survival=False, lethal_now=False, hard_ms=1e9)
    cast_tapped = [
        line for line in res_tapped.lines if line.steps and "Emberheart Challenger" in line.steps[0].casts
    ]
    assert cast_tapped
    assert max(line.score for line in cast_open) < max(line.score for line in cast_tapped)
