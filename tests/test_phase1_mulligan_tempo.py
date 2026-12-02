"""Phase 1 tests: mulligan auto-keep tightening, land-bluff removal, tempo decay, and X-token payoffs."""

from __future__ import annotations

import json

from arenamcp.action_planner import ActionPlanner
from arenamcp.decisions import DecisionOption, PendingDecision
from arenamcp.mulligan_policy import MulliganSituation, hand_card, mulligan_verdict


class _CaptureBackend:
    def __init__(self, reply: str):
        self.reply = reply
        self.calls: list[dict] = []

    def complete(self, system, user, max_tokens, **kwargs):
        self.calls.append({"system": system, "user": user, "kwargs": kwargs})
        return self.reply


class _FailBackend:
    def complete(self, *args, **kwargs):
        raise AssertionError("LLM should not have been called")


def _land_card(name: str = "Plains", produces: str = "{W}") -> dict:
    return {
        "name": name,
        "type_line": f"Basic Land — {name}",
        "oracle_text": f"{{T}}: Add {produces}.",
        "card_types": ["CardType_Land"],
        "subtypes": [name],
    }


def _spell_card(
    name: str,
    *,
    cost: str,
    type_line: str = "Creature — Human",
    oracle: str = "",
) -> dict:
    return {
        "name": name,
        "mana_cost": cost,
        "type_line": type_line,
        "oracle_text": oracle,
    }


def _evidence(
    cards: list[dict],
    *,
    mulligans: int | None = 0,
    on_play: bool | None = True,
    free_mulligans: int = 0,
) -> MulliganSituation:
    return MulliganSituation(
        cards=[hand_card(c) for c in cards],
        mulligans=mulligans,
        on_play=on_play,
        free_mulligans=free_mulligans,
    )


# --- 1. Mulligan auto-keep tightening (Brawl free mulligan & Standard 7s) -------------


def test_brawl_free_mulligan_defers_mediocre_hands_and_keeps_only_strong_hands():
    """Reported case (26/35 Brawl free-mull auto-keeps): defer mediocre free-mull 7s to pivotal LLM."""
    plains = _land_card("Plains", "{W}")
    forest = _land_card("Forest", "{G}")
    slow_3 = _spell_card("Centaur Courser", cost="{2}{G}", type_line="Creature — Centaur")
    slow_4 = _spell_card("Hill Giant", cost="{3}{W}", type_line="Creature — Giant")
    slow_5 = _spell_card("Serra Angel", cost="{3}{W}{W}", type_line="Creature — Angel")
    removal_2 = _spell_card(
        "Journey to Nowhere",
        cost="{1}{W}",
        type_line="Enchantment",
        oracle="When this enters, exile target creature.",
    )
    ramp_1 = _spell_card(
        "Llanowar Elves", cost="{G}", type_line="Creature — Elf Druid", oracle="{T}: Add {G}."
    )
    early_2 = _spell_card("Grizzly Bears", cost="{1}{G}", type_line="Creature — Bear")

    # Mediocre 3-lander with no MV<=2 play -> deferred to LLM (None).
    mediocre_3 = _evidence([plains, forest, forest, slow_3, slow_3, slow_4, slow_5], free_mulligans=1)
    assert mulligan_verdict(mediocre_3) is None

    # 4-lander with free mulligan and no ramp/early curve -> deferred to LLM (None).
    mediocre_4 = _evidence([plains, plains, forest, forest, removal_2, slow_4, slow_5], free_mulligans=1)
    assert mulligan_verdict(mediocre_4) is None

    # 2-lander without MV<=2 ramp on free mulligan -> deferred to LLM (None).
    two_land_no_ramp = _evidence([plains, forest, early_2, early_2, slow_3, slow_4, slow_5], free_mulligans=1)
    assert mulligan_verdict(two_land_no_ramp) is None

    # Opposite control 1: truly strong free-mulligan hand (3 lands + ramp + early plays + coverage) auto-keeps.
    strong_brawl = _evidence([plains, forest, forest, ramp_1, early_2, slow_3, slow_4], free_mulligans=1)
    verdict = mulligan_verdict(strong_brawl)
    assert verdict is not None and verdict[0] == "keep"

    # Opposite control 2: 1-lander on free mulligan still auto-mulls cleanly.
    one_land = _evidence([forest, ramp_1, early_2, slow_3, slow_3, slow_4, slow_5], free_mulligans=1)
    mull = mulligan_verdict(one_land)
    assert mull is not None and mull[0] == "mulligan"
    assert "7-card hand" in mull[1]


def test_standard_seven_card_mulligan_defers_four_landers_slow_draw_and_carrierless_auras():
    """Reported cases: defer 4-landers, slow on-draw 3-landers, and creature-less aura/removal hands."""
    plains = _land_card("Plains", "{W}")
    mountain = _land_card("Mountain", "{R}")
    one_drop = _spell_card("Savannah Lions", cost="{W}", type_line="Creature — Cat")
    two_drop = _spell_card("Grizzly Bears", cost="{1}{W}", type_line="Creature — Bear")
    three_drop = _spell_card("Blade Splicer", cost="{2}{W}", type_line="Creature — Human")
    four_drop = _spell_card("Serra Angel", cost="{2}{W}{W}", type_line="Creature — Angel")
    sheltered = _spell_card(
        "Sheltered by Ghosts",
        cost="{1}{W}",
        type_line="Enchantment — Aura",
        oracle="Enchant creature you control\nWhen this Aura enters, exile target nonland permanent an opponent controls until this Aura leaves the battlefield.\nEnchanted creature gets +1/+0 and has lifelink and ward {2}.",
    )
    seam_rip = _spell_card(
        "Seam Rip",
        cost="{W}",
        type_line="Enchantment",
        oracle="When Seam Rip enters, exile target nonland permanent an opponent controls with mana value 2 or less until Seam Rip leaves the battlefield.",
    )
    rescue = _spell_card(
        "Shardmage's Rescue",
        cost="{W}",
        type_line="Enchantment — Aura",
        oracle="Flash\nEnchant creature you control\nWhen this Aura enters, enchanted creature gains hexproof until end of turn.\nEnchanted creature gets +1/+1.",
    )

    # 1. 4-land 7-card hand (only 3 spells) -> deferred to LLM (None), even on the play.
    four_lander = _evidence(
        [plains, plains, mountain, mountain, one_drop, two_drop, three_drop], on_play=True
    )
    assert mulligan_verdict(four_lander) is None

    # 2. On-the-draw 3-lander lacking MV<=2 play -> deferred to LLM (None).
    slow_draw = _evidence(
        [plains, plains, mountain, three_drop, three_drop, four_drop, four_drop], on_play=False
    )
    assert mulligan_verdict(slow_draw) is None

    # 3. Zero-creature hand with Sheltered by Ghosts + Shardmage's Rescue + Seam Rip -> deferred to LLM (None).
    aura_only = _evidence([plains, plains, mountain, sheltered, rescue, seam_rip, four_drop], on_play=True)
    assert mulligan_verdict(aura_only) is None

    # 4. 3-lander with ONLY reactive Seam Rip + high MV spells -> deferred to LLM (None).
    reactive_only = _evidence(
        [plains, plains, plains, seam_rip, seam_rip, four_drop, four_drop], on_play=True
    )
    assert mulligan_verdict(reactive_only) is None

    # Opposite control 1: on-the-play 3-lander with 2+ real proactive early plays auto-keeps.
    good_play = _evidence([plains, plains, mountain, one_drop, two_drop, three_drop, four_drop], on_play=True)
    kept_play = mulligan_verdict(good_play)
    assert kept_play is not None and kept_play[0] == "keep"

    # Opposite control 2: on-the-draw 3-lander WITH a castable MV<=2 proactive play auto-keeps.
    good_draw = _evidence(
        [plains, plains, mountain, two_drop, three_drop, four_drop, four_drop], on_play=False
    )
    kept_draw = mulligan_verdict(good_draw)
    assert kept_draw is not None and kept_draw[0] == "keep"

    # Opposite control 3: 6-land flood still auto-mulls at 0ms.
    six_lands = _evidence([plains, plains, plains, plains, mountain, mountain, two_drop], on_play=True)
    mull = mulligan_verdict(six_lands)
    assert mull is not None and mull[0] == "mulligan"


# --- 2. Land-bluff hold disabled in aggro / behind / Brawl / sinks -------------------


def _bf_land(iid: int, name: str = "Mountain", seat: int = 1) -> dict:
    return {
        "instance_id": iid,
        "name": name,
        "type_line": f"Basic Land — {name}",
        "oracle_text": "{T}: Add {R}." if name == "Mountain" else "{T}: Add {U}.",
        "card_types": ["CardType_Land"],
        "subtypes": [name],
        "controller_seat_id": seat,
        "owner_seat_id": seat,
        "is_tapped": False,
    }


def _bf_creature(
    iid: int, name: str, *, power: int, toughness: int, seat: int, oracle: str = "", turn_entered: int = 1
) -> dict:
    return {
        "instance_id": iid,
        "name": name,
        "type_line": "Creature — Human",
        "mana_cost": "{1}{R}",
        "oracle_text": oracle,
        "card_types": ["CardType_Creature"],
        "power": power,
        "toughness": toughness,
        "controller_seat_id": seat,
        "owner_seat_id": seat,
        "is_tapped": False,
        "turn_entered_battlefield": turn_entered,
    }


def _bluff_state(
    *,
    n_lands: int = 6,
    land_name: str = "Mountain",
    extra_bf: list[dict] | None = None,
    our_life: int = 18,
    opp_life: int = 14,
    extra_fields: dict | None = None,
) -> tuple[dict, PendingDecision, DecisionOption]:
    sole = _bf_land(99, land_name, seat=1)
    state = {
        "match_id": "bluff-test",
        "local_seat_id": 1,
        "turn": {
            "turn_number": 8,
            "active_player": 1,
            "priority_player": 1,
            "phase": "Phase_Main1",
            "step": "",
        },
        "players": [
            {"seat_id": 1, "is_local": True, "life_total": our_life, "lands_played": 0},
            {"seat_id": 2, "is_local": False, "life_total": opp_life, "lands_played": 0},
        ],
        "hand": [sole],
        "battlefield": [*(_bf_land(10 + i, land_name, seat=1) for i in range(n_lands)), *(extra_bf or [])],
        "stack": [],
        "graveyard": [],
        "exile": [],
        **(extra_fields or {}),
    }
    play_opt = DecisionOption(
        "idx:0",
        f"Play {land_name}",
        payable=True,
        meta={"actionType": "ActionType_Play", "instanceId": 99},
    )
    dec = PendingDecision((1, 1), "ActionsAvailable", (play_opt, DecisionOption("pass", "Pass")))
    return state, dec, play_opt


def test_bluff_land_hold_disabled_when_aggro_behind_brawl_or_sinks():
    """Reported case (land_flood_hold 0W-53L): never bluff-hold in aggro, behind, Brawl, or with X/sinks."""
    planner = ActionPlanner(_FailBackend())

    # 1. Behind on board -> DO NOT hold land.
    st_behind, _dec, opt = _bluff_state(
        extra_bf=[_bf_creature(50, "Opp Threat", power=4, toughness=4, seat=2)]
    )
    assert planner._should_hold_bluff_land(opt, st_behind) is False

    # 2. Brawl / Commander format -> DO NOT hold land (commander tax).
    st_brawl, _dec, opt = _bluff_state(extra_fields={"format_name": "Brawl"})
    assert planner._should_hold_bluff_land(opt, st_brawl) is False

    # 3. Deck catalog has an X-spell -> DO NOT hold land.
    st_x, _dec, opt = _bluff_state(
        extra_fields={
            "deck_catalog": {
                1: {
                    "name": "Song of Totentanz",
                    "type_line": "Sorcery",
                    "mana_cost": "{X}{R}",
                    "oracle_text": "Create X 1/1 black Rat creature tokens.",
                },
                2: {
                    "name": "Counterspell",
                    "type_line": "Instant",
                    "mana_cost": "{U}{U}",
                    "oracle_text": "Counter target spell.",
                },
            }
        }
    )
    assert planner._should_hold_bluff_land(opt, st_x) is False

    # 4. Aggro creature-heavy deck catalog -> DO NOT hold land.
    aggro_catalog = {
        i: {
            "name": f"Aggro Creature {i}",
            "type_line": "Creature — Mouse",
            "mana_cost": "{R}",
            "oracle_text": "Haste",
        }
        for i in range(1, 9)
    }
    aggro_catalog[9] = {
        "name": "Lightning Strike",
        "type_line": "Instant",
        "mana_cost": "{1}{R}",
        "oracle_text": "Deals 3 damage to any target.",
    }
    st_aggro, _dec, opt = _bluff_state(extra_fields={"deck_catalog": aggro_catalog})
    assert planner._should_hold_bluff_land(opt, st_aggro) is False

    # 5. Game plan says aggressor/aggro -> DO NOT hold land.
    planner_aggro = ActionPlanner(_FailBackend())
    planner_aggro.set_game_plan("ROLE: aggressor\nCurve out with aggro creatures.")
    st_plain, _dec, opt = _bluff_state()
    assert planner_aggro._should_hold_bluff_land(opt, st_plain) is False

    # 6. Opposite control: narrow control deck, >=6 lands, ahead/even on board & life, instant interaction, no sinks -> holds.
    control_catalog = {
        1: {
            "name": "Counterspell",
            "type_line": "Instant",
            "mana_cost": "{U}{U}",
            "oracle_text": "Counter target spell.",
        },
        2: {
            "name": "Three Steps Ahead",
            "type_line": "Instant",
            "mana_cost": "{1}{U}{U}",
            "oracle_text": "Counter target spell.",
        },
        3: {
            "name": "Get Lost",
            "type_line": "Instant",
            "mana_cost": "{1}{W}",
            "oracle_text": "Destroy target creature, enchantment, or planeswalker.",
        },
        4: {
            "name": "No More Lies",
            "type_line": "Instant",
            "mana_cost": "{W}{U}",
            "oracle_text": "Counter target spell unless its controller pays {3}.",
        },
        5: {
            "name": "Stock Up",
            "type_line": "Sorcery",
            "mana_cost": "{2}{U}",
            "oracle_text": "Look at the top five cards of your library.",
        },
        6: {
            "name": "Day of Judgment",
            "type_line": "Sorcery",
            "mana_cost": "{2}{W}{W}",
            "oracle_text": "Destroy all creatures.",
        },
    }
    st_ctrl, dec_ctrl, opt_ctrl = _bluff_state(
        land_name="Island", extra_fields={"deck_catalog": control_catalog}
    )
    planner_ctrl = ActionPlanner(_FailBackend())
    assert planner_ctrl._should_hold_bluff_land(opt_ctrl, st_ctrl) is True
    assert planner_ctrl.plan_decision_options(dec_ctrl, st_ctrl) == ["pass"]


# --- 3. Tempo decay on held spells & proactive X-token payoff notes ------------------


def test_tempo_decay_releases_hoarded_aura_and_injects_prompt_warning():
    """Reported case: do not hold Sheltered by Ghosts / Shardmage's Rescue for 3+ consecutive turns."""
    our_body = _bf_creature(10, "Loom Scout", power=1, toughness=1, seat=1, turn_entered=1)
    sheltered = {
        "instance_id": 20,
        "name": "Sheltered by Ghosts",
        "type_line": "Enchantment — Aura",
        "mana_cost": "{1}{W}",
        "oracle_text": (
            "Enchant creature you control\n"
            "When this Aura enters, exile target nonland permanent an opponent controls until this Aura leaves the battlefield.\n"
            "Enchanted creature gets +1/+0 and has lifelink and ward {2}."
        ),
        "card_types": ["CardType_Enchantment"],
        "controller_seat_id": 1,
        "owner_seat_id": 1,
    }
    dec = PendingDecision(
        (1, 1),
        "ActionsAvailable",
        (
            DecisionOption(
                "idx:0",
                "Cast Sheltered by Ghosts",
                payable=True,
                meta={"actionType": "ActionType_Cast", "instanceId": 20},
            ),
            DecisionOption("pass", "Pass"),
        ),
    )

    def _state(turn: int, *, our_life: int = 20, opp_life: int = 20) -> dict:
        return {
            "match_id": "tempo-decay-match",
            "local_seat_id": 1,
            "turn": {
                "turn_number": turn,
                "active_player": 1,
                "priority_player": 1,
                "phase": "Phase_Main1",
                "step": "",
            },
            "players": [
                {"seat_id": 1, "is_local": True, "life_total": our_life, "lands_played": 1},
                {"seat_id": 2, "is_local": False, "life_total": opp_life, "lands_played": 0},
            ],
            "hand": [sheltered],
            "battlefield": [
                _bf_land(1, "Plains"),
                _bf_land(2, "Plains"),
                our_body,
                _bf_land(3, "Plains", seat=2),
            ],
            "stack": [],
            "graveyard": [],
            "exile": [],
        }

    backend = _CaptureBackend(
        json.dumps({"option_ids": ["idx:0"], "reasoning": "Deploy aura for lifelink pressure."})
    )
    planner = ActionPlanner(backend)

    # Opposite control (Turn 1 of holding, even life/board): legitimately held deterministically without LLM.
    assert planner.plan_decision_options(dec, _state(3)) == ["pass"]
    assert backend.calls == []

    # Turn 2 of holding while still even: still held deterministically.
    assert planner.plan_decision_options(dec, _state(5)) == ["pass"]
    assert backend.calls == []

    # Turn 3 of holding (2 prior turns held): tempo-decay releases the hold and warns the LLM!
    assert planner.plan_decision_options(dec, _state(7)) == ["idx:0"]
    assert len(backend.calls) >= 1
    assert any("TEMPO DECAY: Sheltered by Ghosts" in c["user"] for c in backend.calls)

    # After casting it, the hold counter resets cleanly.
    assert planner._prior_held_turn_count(_state(9), "Sheltered by Ghosts") == 0

    # Critically low life with lifelink aura + live creature releases immediately even on first turn.
    backend_low = _CaptureBackend(json.dumps({"option_ids": ["idx:0"], "reasoning": "Need lifelink now."}))
    planner_low = ActionPlanner(backend_low)
    assert planner_low.plan_decision_options(dec, _state(3, our_life=8, opp_life=20)) == ["idx:0"]
    assert len(backend_low.calls) >= 1

    # Passing on an instant trick (Shardmage's Rescue) across turns triggers TEMPO DECAY warning
    # and casting it clears the counter.
    rescue = {
        "instance_id": 21,
        "name": "Shardmage's Rescue",
        "type_line": "Enchantment — Aura",
        "mana_cost": "{W}",
        "oracle_text": (
            "Flash\nEnchant creature you control\n"
            "When this Aura enters, enchanted creature gains hexproof until end of turn.\n"
            "Enchanted creature gets +1/+1."
        ),
        "card_types": ["CardType_Enchantment"],
        "controller_seat_id": 1,
        "owner_seat_id": 1,
    }
    rescue_dec = PendingDecision(
        (1, 3),
        "ActionsAvailable",
        (
            DecisionOption(
                "idx:0",
                "Cast Shardmage's Rescue",
                payable=True,
                meta={"actionType": "ActionType_Cast", "instanceId": 21},
            ),
            DecisionOption("pass", "Pass"),
        ),
    )

    def _rescue_state(turn: int) -> dict:
        return {
            **_state(turn),
            "match_id": "rescue-hoard-match",
            "hand": [rescue],
        }

    pass_backend = _CaptureBackend(
        json.dumps({"option_ids": ["pass"], "reasoning": "Hold trick for protection."})
    )
    planner_trick = ActionPlanner(pass_backend)
    assert planner_trick.plan_decision_options(rescue_dec, _rescue_state(3)) == ["pass"]
    assert planner_trick.plan_decision_options(rescue_dec, _rescue_state(5)) == ["pass"]
    pass_backend.reply = json.dumps({"option_ids": ["idx:0"], "reasoning": "Deploy now for tempo."})
    assert planner_trick.plan_decision_options(rescue_dec, _rescue_state(7)) == ["idx:0"]
    assert "TEMPO DECAY: Shardmage's Rescue" in pass_backend.calls[-1]["user"]
    assert planner_trick._prior_held_turn_count(_rescue_state(9), "Shardmage's Rescue") == 0

    # Opposite control: legitimate pre-block combat pump hold is still preserved.
    pumper = _bf_creature(
        30,
        "Firebreathing Lizard",
        power=2,
        toughness=2,
        seat=1,
        oracle="{R}: Firebreathing Lizard gets +1/+0 until end of turn.",
        turn_entered=1,
    )
    pumper["is_attacking"] = True
    opp_blocker = _bf_creature(31, "Grizzly Bears", power=2, toughness=2, seat=2, turn_entered=1)
    combat_state = {
        "match_id": "combat-pump-control",
        "local_seat_id": 1,
        "turn": {
            "turn_number": 4,
            "active_player": 1,
            "priority_player": 1,
            "phase": "Phase_Combat",
            "step": "Step_DeclareAttack",
        },
        "players": [
            {"seat_id": 1, "is_local": True, "life_total": 20, "lands_played": 1},
            {"seat_id": 2, "is_local": False, "life_total": 20, "lands_played": 0},
        ],
        "hand": [],
        "battlefield": [_bf_land(1, "Mountain"), pumper, opp_blocker],
        "stack": [],
        "graveyard": [],
        "exile": [],
    }
    combat_dec = PendingDecision(
        (1, 4),
        "ActionsAvailable",
        (
            DecisionOption(
                "idx:0",
                "Activate: Firebreathing Lizard",
                payable=True,
                meta={"actionType": "ActionType_Activate", "instanceId": 30},
            ),
            DecisionOption("pass", "Pass"),
        ),
    )
    assert ActionPlanner(_FailBackend()).plan_decision_options(combat_dec, combat_state) == ["pass"]


def test_proactive_x_token_payoff_notes_and_controls():
    """Reported case: Song of Totentanz with X>=1 and active payoff gets PROACTIVE X-TOKEN PAYOFF prompt note."""
    song = {
        "instance_id": 301,
        "name": "Song of Totentanz",
        "type_line": "Sorcery",
        "mana_cost": "{X}{R}",
        "oracle_text": (
            'Create X 1/1 black Rat creature tokens with "This token can\'t block." '
            "Creatures you control gain haste until end of turn."
        ),
        "card_types": ["CardType_Sorcery"],
        "controller_seat_id": 1,
        "owner_seat_id": 1,
    }
    warleaders_call = {
        "instance_id": 302,
        "name": "Warleader's Call",
        "type_line": "Enchantment",
        "mana_cost": "{1}{R}{W}",
        "oracle_text": (
            "Creatures you control get +1/+1.\n"
            "Whenever a creature you control enters, Warleader's Call deals 1 damage to each opponent."
        ),
        "card_types": ["CardType_Enchantment"],
        "controller_seat_id": 1,
        "owner_seat_id": 1,
    }
    dec = PendingDecision(
        (1, 2),
        "ActionsAvailable",
        (
            DecisionOption(
                "idx:0",
                "Cast Song of Totentanz",
                payable=True,
                meta={"actionType": "ActionType_Cast", "instanceId": 301},
            ),
            DecisionOption("pass", "Pass"),
        ),
    )

    def _x_state(*, n_lands: int, extra_bf: list[dict], active_player: int = 1) -> dict:
        return {
            "match_id": "x-token-test",
            "local_seat_id": 1,
            "turn": {
                "turn_number": 4,
                "active_player": active_player,
                "priority_player": 1,
                "phase": "Phase_Main1",
                "step": "",
            },
            "players": [
                {"seat_id": 1, "is_local": True, "life_total": 18, "lands_played": 1},
                {"seat_id": 2, "is_local": False, "life_total": 14, "lands_played": 0},
            ],
            "hand": [song],
            "battlefield": [*(_bf_land(10 + i, "Mountain") for i in range(n_lands)), *extra_bf],
            "stack": [],
            "graveyard": [],
            "exile": [],
        }

    # 1. X=2 affordable with Warleader's Call -> emits PROACTIVE X-TOKEN PAYOFF in prompt.
    backend = _CaptureBackend(
        json.dumps({"option_ids": ["idx:0"], "reasoning": "Cast Song for X=2 with Call."})
    )
    planner = ActionPlanner(backend)
    state_x2 = _x_state(n_lands=3, extra_bf=[warleaders_call])
    assert planner.plan_decision_options(dec, state_x2) == ["idx:0"]
    assert "PROACTIVE X-TOKEN PAYOFF: Song of Totentanz" in backend.calls[0]["user"]
    assert "Warleader's Call" in backend.calls[0]["user"]
    assert "X=2" in backend.calls[0]["user"]

    # 2. X=1 affordable with summoning-sick creature in Main 1 -> notes haste enablement.
    sick_cre = _bf_creature(303, "Arabella", power=1, toughness=3, seat=1, turn_entered=4)
    state_sick = _x_state(n_lands=2, extra_bf=[sick_cre])
    sick_notes = planner._proactive_x_token_notes(dec, state_sick)
    assert len(sick_notes) == 1
    assert "haste for Arabella" in sick_notes[0]

    # 3. Opposite control: only 1 land (max X=0) -> NO proactive X-token payoff note!
    state_x0 = _x_state(n_lands=1, extra_bf=[warleaders_call])
    assert planner._proactive_x_token_notes(dec, state_x0) == []

    # 4. Opposite control: no payoff permanent and no summoning-sick creature -> NO note!
    state_no_payoff = _x_state(n_lands=3, extra_bf=[])
    assert planner._proactive_x_token_notes(dec, state_no_payoff) == []

    # 5. Opposite control: opponent's turn -> NO note!
    state_opp = _x_state(n_lands=3, extra_bf=[warleaders_call], active_player=2)
    assert planner._proactive_x_token_notes(dec, state_opp) == []
