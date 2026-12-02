"""Phase 2 tests: close-combat trick awareness, on-board pumps, and indestructible precision.

Covers reported failure modes and opposite controls:
1. Castable instant hand pump (+P/+T) turning blocked trades profitable and enabling lethal reach,
   vs opposite control when mana is tapped / wrong color / silenced.
2. Castable hand protection (indestructible/hexproof), double strike, and lifelink tricks.
3. Affordable on-board repeatable pumps ({R}: +1/+0) and protection activations, plus excluding
   non-vigilant attackers from paying for tricks.
4. Indestructible attackers (printed, GRE ability_grp_ids=104, Keyword_Indestructible, and
   "as long as it's your turn" indestructible) surviving lethal/deathtouch blocks.
5. Blocking with our own affordable trick vs tapped-out opposite control.
6. Backward compatibility for callers not passing state/own_tricks, plus coach prompt wiring.
"""

from __future__ import annotations

from typing import Any

from arenamcp.coach import CoachEngine
from arenamcp.combat_solver import (
    _resolve_attacker,
    evaluate_attack,
    optimal_attacks,
    optimal_blocks,
    own_combat_tricks,
)


def _creature(
    iid: int,
    name: str,
    power: int,
    toughness: int,
    *,
    seat: int = 1,
    keywords: list[str] | None = None,
    oracle_text: str = "",
    tapped: bool = False,
    **extra: Any,
) -> dict[str, Any]:
    card: dict[str, Any] = {
        "instance_id": iid,
        "name": name,
        "owner_seat_id": seat,
        "controller_seat_id": seat,
        "type_line": "Creature — Test",
        "power": power,
        "toughness": toughness,
        "keywords": list(keywords or ()),
        "oracle_text": oracle_text,
        "is_tapped": tapped,
        "turn_entered_battlefield": 1,
    }
    card.update(extra)
    return card


def _land(iid: int, name: str, *, seat: int = 1, tapped: bool = False) -> dict[str, Any]:
    color_map = {
        "Plains": "({T}: Add {W}.)",
        "Island": "({T}: Add {U}.)",
        "Swamp": "({T}: Add {B}.)",
        "Mountain": "({T}: Add {R}.)",
        "Forest": "({T}: Add {G}.)",
    }
    return {
        "instance_id": iid,
        "name": name,
        "owner_seat_id": seat,
        "controller_seat_id": seat,
        "type_line": f"Basic Land — {name}",
        "oracle_text": color_map[name],
        "is_tapped": tapped,
        "turn_entered_battlefield": 1,
    }


def _instant(iid: int, name: str, mana_cost: str, oracle_text: str, *, seat: int = 1) -> dict[str, Any]:
    return {
        "instance_id": iid,
        "name": name,
        "owner_seat_id": seat,
        "controller_seat_id": seat,
        "type_line": "Instant",
        "mana_cost": mana_cost,
        "oracle_text": oracle_text,
    }


def _state(
    *,
    battlefield: list[dict[str, Any]],
    hand: list[dict[str, Any]] | None = None,
    active: int = 1,
    our_life: int = 20,
    opp_life: int = 20,
    phase: str = "Phase_Combat",
    step: str = "Step_DeclareAttack",
) -> dict[str, Any]:
    return {
        "local_seat_id": 1,
        "turn": {
            "turn_number": 5,
            "active_player": active,
            "priority_player": 1,
            "phase": phase,
            "step": step,
        },
        "players": [
            {"seat_id": 1, "is_local": True, "life_total": our_life, "lands_played": 1},
            {"seat_id": 2, "is_local": False, "life_total": opp_life, "lands_played": 1},
        ],
        "battlefield": battlefield,
        "hand": list(hand or ()),
        "stack": [],
        "graveyard": [],
        "exile": [],
        "command": [],
        "legal_actions": ["Pass"],
    }


# ── 1. Castable instant hand pump tricks & opposite controls ────────────────


def test_hand_pump_trick_finds_lethal_reach():
    bear = _creature(10, "Grizzly Bears", 2, 2, seat=1)
    forest = _land(11, "Forest", seat=1, tapped=False)
    giant_growth = _instant(
        20, "Giant Growth", "{G}", "Target creature gets +3/+3 until end of turn.", seat=1
    )
    st = _state(battlefield=[bear, forest], hand=[giant_growth], opp_life=5)

    tricks = own_combat_tricks(st)
    assert len(tricks) == 1
    assert tricks[0].name == "Giant Growth"
    assert (tricks[0].power_bonus, tricks[0].toughness_bonus) == (3, 3)

    plan = optimal_attacks(
        [bear],
        [],
        opponent_life=5,
        your_life=20,
        opponent_attackers_next_turn=[],
        your_remaining_blockers=[],
        own_tricks=tricks,
    )
    assert plan is not None
    assert plan.attacker_ids == [10]
    assert plan.trick_lethal is True
    assert plan.trick_used == "Giant Growth"
    assert plan.score >= 10_000.0
    assert "LETHAL" in plan.explanation


def test_hand_pump_trick_unblocks_profitable_attack_into_bigger_blocker():
    bear = _creature(10, "Runebound Bear", 2, 2, seat=1)
    ogre = _creature(30, "Hill Giant", 3, 3, seat=2)
    forest = _land(11, "Forest", seat=1, tapped=False)
    giant_growth = _instant(
        20, "Giant Growth", "{G}", "Target creature gets +3/+3 until end of turn.", seat=1
    )
    st = _state(battlefield=[bear, ogre, forest], hand=[giant_growth], opp_life=10, our_life=20)

    # Without trick: 2/2 into 3/3 holds back (suicidal attack).
    no_trick = optimal_attacks([bear], [ogre], 10, 20, [ogre], [])
    assert no_trick is not None and no_trick.attacker_ids == []

    # With affordable Giant Growth: attacking into 3/3 is profitable (wins combat or deals 2 free).
    with_trick = optimal_attacks([bear], [ogre], 10, 20, [ogre], [], own_tricks=own_combat_tricks(st))
    assert with_trick is not None
    assert with_trick.attacker_ids == [10]
    assert with_trick.trick_used == "Giant Growth"


def test_hand_pump_trick_opposite_controls_tapped_wrong_color_or_silenced():
    bear = _creature(10, "Runebound Bear", 2, 2, seat=1)
    ogre = _creature(30, "Hill Giant", 3, 3, seat=2)
    giant_growth = _instant(
        20, "Giant Growth", "{G}", "Target creature gets +3/+3 until end of turn.", seat=1
    )

    # Tapped Forest -> cannot cast Giant Growth -> holds back.
    st_tapped = _state(battlefield=[bear, ogre, _land(11, "Forest", tapped=True)], hand=[giant_growth])
    assert own_combat_tricks(st_tapped) == ()
    plan_tapped = optimal_attacks([bear], [ogre], 10, 20, [ogre], [], state=st_tapped)
    assert plan_tapped is not None and plan_tapped.attacker_ids == []

    # Wrong color (Plains only) -> cannot cast {G} -> holds back.
    st_wrong_color = _state(battlefield=[bear, ogre, _land(11, "Plains", tapped=False)], hand=[giant_growth])
    assert own_combat_tricks(st_wrong_color) == ()

    # Opponent has Grand Abolisher on opponent's turn -> we cannot cast spells on their turn.
    abolisher = _creature(
        31,
        "Grand Abolisher",
        2,
        2,
        seat=2,
        oracle_text="During your turn, your opponents can't cast spells or activate abilities of artifacts, creatures, or enchantments.",
    )
    st_silenced = _state(
        battlefield=[bear, ogre, abolisher, _land(11, "Forest", tapped=False)],
        hand=[giant_growth],
        active=2,
    )
    assert own_combat_tricks(st_silenced) == ()


# ── 2. Protection, double strike, and lifelink hand tricks ────────────────


def test_hand_indestructible_protection_trick_wins_trade_into_deathtouch():
    giant = _creature(10, "Colossus", 5, 5, seat=1)
    viper = _creature(30, "Deadly Viper", 1, 1, seat=2, keywords=["deathtouch"])
    plains = _land(11, "Plains", seat=1, tapped=False)
    skill = _instant(
        20,
        "Blacksmith's Skill",
        "{W}",
        "Target creature you control gains hexproof and indestructible until end of turn.",
        seat=1,
    )
    st = _state(battlefield=[giant, viper, plains], hand=[skill], opp_life=10, our_life=20)
    tricks = own_combat_tricks(st)
    assert len(tricks) == 1
    assert "indestructible" in tricks[0].keywords
    assert "hexproof" in tricks[0].keywords

    no_trick = optimal_attacks([giant], [viper], 10, 20, [viper], [])
    assert no_trick is not None and no_trick.attacker_ids == []

    with_trick = optimal_attacks([giant], [viper], 10, 20, [viper], [], own_tricks=tricks)
    assert with_trick is not None
    assert with_trick.attacker_ids == [10]
    assert with_trick.trick_used == "Blacksmith's Skill"


def test_hand_double_strike_trick_reaches_lethal():
    knight = _creature(10, "Red Knight", 3, 3, seat=1)
    m1 = _land(11, "Mountain", seat=1)
    m2 = _land(12, "Mountain", seat=1)
    rage = _instant(
        20,
        "Temur Battle Rage",
        "{1}{R}",
        "Target creature gains double strike until end of turn.",
        seat=1,
    )
    st = _state(battlefield=[knight, m1, m2], hand=[rage], opp_life=6)
    plan = optimal_attacks([knight], [], 6, 20, [], [], own_tricks=own_combat_tricks(st))
    assert plan is not None
    assert plan.trick_lethal is True
    assert plan.trick_used == "Temur Battle Rage"
    assert plan.attacker_ids == [10]


def test_hand_lifelink_trick_survives_crackback():
    knight = _creature(10, "Knight", 4, 4, seat=1)
    opp_crusher = _creature(30, "Crusher", 6, 6, seat=2, keywords=["flying"])
    plains = _land(11, "Plains", seat=1)
    lifelink_trick = _instant(
        20,
        "Light of Hope",
        "{W}",
        "Target creature gets +1/+1 and gains lifelink until end of turn.",
        seat=1,
    )
    st = _state(
        battlefield=[knight, opp_crusher, plains],
        hand=[lifelink_trick],
        opp_life=10,
        our_life=5,
    )
    # Without lifelink trick: 5 life vs 6 flying crackback -> doomed (-1000).
    base = evaluate_attack([knight], [], [], 10, 5, [opp_crusher])
    assert base.score <= -1_000.0
    assert base.worst_case_crackback >= 5

    # With +1/+1 lifelink trick: gain 5 life -> 10 life survives 6 flying crackback!
    pumped = evaluate_attack([knight], [], [], 10, 5, [opp_crusher], own_tricks=own_combat_tricks(st))
    assert pumped.score > -1_000.0
    assert pumped.life_gained >= 5
    assert pumped.trick_used == "Light of Hope"
    assert pumped.score > base.score


# ── 3. On-board pump / protection activations & mana-dork exclusion ───────


def test_on_board_repeatable_firebreathing_pump_reaches_lethal():
    dragon = _creature(
        10,
        "Shivan Whelp",
        2,
        2,
        seat=1,
        keywords=["flying"],
        oracle_text="Flying\n{R}: Shivan Whelp gets +1/+0 until end of turn.",
    )
    mountains = [_land(11 + i, "Mountain", seat=1) for i in range(3)]
    st = _state(battlefield=[dragon, *mountains], opp_life=5)

    tricks = own_combat_tricks(st)
    assert len(tricks) == 1
    assert tricks[0].source_kind == "board"
    assert tricks[0].total_power_bonus == 3  # 3 Mountains -> 3 activations

    plan = optimal_attacks([dragon], [], 5, 20, [], [], own_tricks=tricks)
    assert plan is not None
    assert plan.trick_lethal is True
    assert plan.attacker_ids == [10]

    # Opposite control: tapped Mountains -> no affordable activation -> not lethal.
    tapped_mountains = [_land(11 + i, "Mountain", seat=1, tapped=True) for i in range(3)]
    st_tapped = _state(battlefield=[dragon, *tapped_mountains], opp_life=5)
    assert own_combat_tricks(st_tapped) == ()
    plan_tapped = optimal_attacks([dragon], [], 5, 20, [], [], state=st_tapped)
    assert plan_tapped is not None and plan_tapped.trick_lethal is False


def test_non_vigilant_mana_dork_attacker_cannot_pay_for_own_trick():
    elf = _creature(
        10,
        "Llanowar Elves",
        1,
        1,
        seat=1,
        oracle_text="{T}: Add {G}.",
    )
    giant_growth = _instant(
        20, "Giant Growth", "{G}", "Target creature gets +3/+3 until end of turn.", seat=1
    )
    st = _state(battlefield=[elf], hand=[giant_growth], opp_life=4)

    # Without attacking, the elf can tap for {G}; when attacking (without vigilance), it CANNOT!
    assert len(own_combat_tricks(st, attacking_ids=())) == 1
    assert own_combat_tricks(st, attacking_ids=(10,)) == ()

    # Passing state directly to optimal_attacks excludes attacking non-vigilant elf from mana sources.
    plan = optimal_attacks([elf], [], 4, 20, [], [], state=st)
    assert plan is not None
    assert plan.trick_lethal is False


def test_on_board_indestructible_activation_enables_profitable_swing():
    guardian = _creature(
        10,
        "Seasoned Hallowblade",
        3,
        1,
        seat=1,
        oracle_text="{1}{W}: Seasoned Hallowblade gains indestructible until end of turn.",
    )
    blocker = _creature(30, "Ogre", 3, 3, seat=2)
    lands = [_land(11, "Plains", seat=1), _land(12, "Plains", seat=1)]
    st = _state(battlefield=[guardian, blocker, *lands], opp_life=10, our_life=20)

    tricks = own_combat_tricks(st)
    assert any("indestructible" in t.keywords for t in tricks)

    plan = optimal_attacks([guardian], [blocker], 10, 20, [blocker], [], own_tricks=tricks)
    assert plan is not None
    assert plan.attacker_ids == [10]


# ── 4. Indestructible attackers precision ─────────────────────────────────


def test_indestructible_attacker_variants_survive_lethal_and_deathtouch():
    viper = _creature(30, "Deadly Viper", 5, 4, seat=2, keywords=["deathtouch"])

    # (a) Printed keyword
    atk_kw = _creature(10, "God", 4, 4, keywords=["indestructible"])
    out_kw = _resolve_attacker(atk_kw, [viper])
    assert out_kw.attacker_died is False
    assert [b["instance_id"] for b in out_kw.blockers_died] == [30]

    # (b) GRE ability_grp_ids = [104] (Indestructible)
    atk_gre = _creature(11, "GRE God", 4, 4, ability_grp_ids=[104])
    out_gre = _resolve_attacker(atk_gre, [viper])
    assert out_gre.attacker_died is False

    # (c) Keyword_Indestructible alias
    atk_alias = _creature(12, "Alias God", 4, 4, keywords=["Keyword_Indestructible"])
    out_alias = _resolve_attacker(atk_alias, [viper])
    assert out_alias.attacker_died is False

    # (d) "as long as it's your turn, this creature has indestructible" survives our attack
    atk_turn = _creature(
        13,
        "Turn God",
        4,
        4,
        oracle_text="As long as it's your turn, this creature has indestructible.",
    )
    plan = optimal_attacks([atk_turn], [viper], 10, 20, [viper], [])
    assert plan is not None
    assert plan.attacker_ids == [13]
    assert plan.attackers_lost_material == 0


def test_coach_combat_trade_formats_indestructible_without_negative_hp():
    coach = CoachEngine.__new__(CoachEngine)
    atk = _creature(10, "Darksteel Myr", 4, 2, keywords=["indestructible"])
    blk = _creature(30, "Wall of Swords", 5, 3)
    res = coach._compute_combat_trade(atk, blk)
    assert res is not None
    desc, atk_dies, blk_dies = res
    assert atk_dies is False and blk_dies is True
    assert "(indestructible)" in desc
    assert "-3 left" not in desc


# ── 5. Blocking with own trick + opposite control ─────────────────────────


def test_blocking_with_own_trick_turns_chump_into_win_vs_tapped_out_control():
    attacker = _creature(30, "Giant", 4, 4, seat=2, is_attacking=True)
    blocker = _creature(10, "Bear", 2, 2, seat=1)
    forest = _land(11, "Forest", seat=1, tapped=False)
    giant_growth = _instant(
        20, "Giant Growth", "{G}", "Target creature gets +3/+3 until end of turn.", seat=1
    )
    st = _state(battlefield=[attacker, blocker, forest], hand=[giant_growth], active=2, our_life=10)

    # Without trick (tapped out / no tricks): Bear wouldn't profitably block 4/4 at 10 life.
    base = optimal_blocks([attacker], [blocker], your_life=10)
    assert base is not None
    assert base.own_trick_used == ""

    # With affordable Giant Growth: Bear blocks 4/4, kills it and survives!
    backed = optimal_blocks([attacker], [blocker], your_life=10, own_tricks=own_combat_tricks(st))
    assert backed is not None
    assert backed.assignments == {10: 30}
    assert backed.own_trick_used == "Giant Growth"
    assert backed.blockers_lost_material == 0
    assert backed.attackers_killed_material > 0


# ── 6. Coach prompt integration ───────────────────────────────────────────


def test_coach_format_attack_combat_surfaces_hand_trick_lethal():
    coach = CoachEngine.__new__(CoachEngine)
    bear = _creature(10, "Grizzly Bears", 2, 2, seat=1)
    forest = _land(11, "Forest", seat=1, tapped=False)
    giant_growth = _instant(
        20, "Giant Growth", "{G}", "Target creature gets +3/+3 until end of turn.", seat=1
    )
    st = _state(battlefield=[bear, forest], hand=[giant_growth], opp_life=5, our_life=20)
    ctx = coach._format_game_context(st, for_planner=True)
    assert "Computed optimal attack:" in ctx
    assert "Giant Growth" in ctx
    assert "LETHAL" in ctx

    # P1-3 regression: attacking non-vigilant mana dork alone CANNOT both attack and pay {G} in coach prompt!
    elf = _creature(10, "Llanowar Elves", 1, 1, seat=1, oracle_text="{T}: Add {G}.")
    st_elf = _state(battlefield=[elf], hand=[giant_growth], opp_life=4, our_life=20)
    ctx_elf = coach._format_game_context(st_elf, for_planner=True)
    attack_line = next(line for line in ctx_elf.splitlines() if "Computed optimal attack:" in line)
    assert "Giant Growth" not in attack_line
    assert "LETHAL" not in attack_line


def test_p1_3_self_tap_summoning_sickness_attached_equipment_scope_and_flashback():
    """P1-3 + P2: verify mana-dork self-tap, summoning sickness, equipment attachment, combat scopes, and flashback."""
    # 1) Mana creature with {1}, {T}: pump cannot tap itself for BOTH {1} and {T}.
    dork_pumper = _creature(
        10,
        "Grove Tender",
        1,
        1,
        seat=1,
        oracle_text="{T}: Add {G}.\n{1}, {T}: Target creature gets +2/+2 until end of turn.",
    )
    st_no_extra = _state(battlefield=[dork_pumper], opp_life=10)
    assert own_combat_tricks(st_no_extra) == ()
    # Opposite control: with 1 Forest + Grove Tender, it CAN pay {1} with Forest and {T} itself.
    st_with_land = _state(battlefield=[dork_pumper, _land(11, "Forest", seat=1)], opp_life=10)
    assert len(own_combat_tricks(st_with_land)) == 1

    # 2) Summoning-sick creature cannot activate a {T} combat trick (unless it has haste).
    sick_pumper = _creature(
        12,
        "Sick Mentor",
        2,
        2,
        seat=1,
        oracle_text="{T}: Target creature gets +2/+2 until end of turn.",
    )
    sick_pumper["summoning_sickness"] = True
    assert own_combat_tricks(_state(battlefield=[sick_pumper])) == ()
    # Opposite control: haste creature entered this turn CAN activate {T}.
    haste_pumper = {**sick_pumper, "keywords": ["haste"]}
    assert len(own_combat_tricks(_state(battlefield=[haste_pumper]))) == 1

    # 3) Equipment/Aura activated pump binds strictly to attached_to_id (unattached -> ignored).
    bear_a = _creature(20, "Bear A", 2, 2, seat=1)
    bear_b = _creature(21, "Bear B", 2, 2, seat=1)
    unattached_equip = {
        "instance_id": 30,
        "name": "Blazing Sword",
        "type_line": "Artifact — Equipment",
        "card_types": ["CardType_Artifact"],
        "controller_seat_id": 1,
        "owner_seat_id": 1,
        "oracle_text": "{R}: Equipped creature gets +3/+0 until end of turn.",
    }
    mtn = _land(31, "Mountain", seat=1)
    assert own_combat_tricks(_state(battlefield=[bear_a, bear_b, unattached_equip, mtn])) == ()

    attached_equip = {**unattached_equip, "attached_to_id": 20}
    tricks_eq = own_combat_tricks(_state(battlefield=[bear_a, bear_b, attached_equip, mtn]))
    assert len(tricks_eq) == 1
    assert tricks_eq[0].bound_target_id == 20
    # Bear A (id=20) gets +3/+0 -> lethal at 5 life; Bear B (id=21) alone does NOT!
    plan_a = evaluate_attack([bear_a], [], [], 5, 20, [], own_tricks=tricks_eq)
    plan_b = evaluate_attack([bear_b], [], [], 5, 20, [], own_tricks=tricks_eq)
    assert plan_a.trick_lethal is True
    assert plan_b.trick_lethal is False

    # 4) Attacking-only / blocking-only scopes are respected.
    blk_only = _instant(
        40, "Defensive Stance", "{W}", "Target blocking creature gets +3/+3 until end of turn.", seat=1
    )
    atk_only = _instant(
        41, "Furious Charge", "{R}", "Target attacking creature gets +3/+3 until end of turn.", seat=1
    )
    plains = _land(42, "Plains", seat=1)
    st_blk = _state(battlefield=[bear_a, plains], hand=[blk_only], opp_life=5)
    t_blk = own_combat_tricks(st_blk)
    assert len(t_blk) == 1 and t_blk[0].only_blocking is True and t_blk[0].only_attacking is False
    # Blocking-only pump must NOT make an attack lethal!
    assert evaluate_attack([bear_a], [], [], 5, 20, [], own_tricks=t_blk).trick_lethal is False

    st_atk = _state(battlefield=[bear_a, mtn], hand=[atk_only], opp_life=5)
    t_atk = own_combat_tricks(st_atk)
    assert len(t_atk) == 1 and t_atk[0].only_attacking is True and t_atk[0].only_blocking is False
    assert evaluate_attack([bear_a], [], [], 5, 20, [], own_tricks=t_atk).trick_lethal is True
    # Attacking-only pump must NOT be used on blocks!
    opp_44 = _creature(50, "Beast", 4, 4, seat=2)
    blk_plan = optimal_blocks([opp_44], [bear_a], your_life=10, own_tricks=t_atk)
    assert blk_plan is not None and blk_plan.own_trick_used == ""

    # 5) Aura with "Flashback" (not "Flash") in hand must NOT be treated as an instant-speed trick.
    flashback_aura = {
        "instance_id": 60,
        "name": "Slow Aura",
        "type_line": "Enchantment — Aura",
        "card_types": ["CardType_Enchantment"],
        "mana_cost": "{G}",
        "oracle_text": "Enchanted creature gets +3/+3. Flashback {3}{G}",
        "controller_seat_id": 1,
        "owner_seat_id": 1,
    }
    assert (
        own_combat_tricks(_state(battlefield=[bear_a, _land(61, "Forest", seat=1)], hand=[flashback_aura]))
        == ()
    )
