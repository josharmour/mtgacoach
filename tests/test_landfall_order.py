"""A planned landfall permanent is cast before the land drop that would trigger it.

Live 2026-10-12 22:32:39-49 (Mac, turn 11, our Main 1, empty stack): the GRE
offered Cast Evolution Sage [OK] (grpId 69610, iid 496) and Play Land: Ba Sing
Se (grpId 97547, iid 513). The model answered idx:4 — "Ba Sing Se is a free
land drop ... keeping my 5 mana intact to cast Evolution Sage or Michelangelo,
Improviser afterward" — and cast Sage four seconds later, so "Landfall —
Whenever a land you control enters, proliferate" (and the Terrasymbiosis draw
it feeds) missed the land drop. The game plan's T11 step was "cast Evolution
Sage + Michelangelo, Improviser".
"""

from __future__ import annotations

from arenamcp.action_planner import ActionPlanner, ActionType, board_math_option_pick
from arenamcp.decisions import build_pending_decision
from arenamcp.landfall_order import landfall_cast_pending, landfall_first, landfall_trigger

ME, THEM = 2, 1

SAGE = {
    "instance_id": 496,
    "grp_id": 69610,
    "name": "Evolution Sage",
    "owner_seat_id": ME,
    "type_line": "Creature — Elf Druid",
    "card_types": ["Creature"],
    "mana_cost": "{2}{G}",
    "power": 3,
    "toughness": 2,
    "oracle_text": "Landfall — Whenever a land you control enters, proliferate.",
}
IMPROVISER = {
    "instance_id": 505,
    "grp_id": 70001,
    "name": "Michelangelo, Improviser",
    "owner_seat_id": ME,
    "type_line": "Legendary Creature — Mutant Ninja Turtle",
    "card_types": ["Creature"],
    "mana_cost": "{3}{G}",
    "power": 3,
    "toughness": 3,
    "oracle_text": "Whenever Michelangelo deals combat damage to a player, draw a card.",
}
BA_SING_SE = {
    "instance_id": 513,
    "grp_id": 97547,
    "name": "Ba Sing Se",
    "owner_seat_id": ME,
    "type_line": "Land",
    "card_types": ["Land"],
    "oracle_text": "This land enters tapped unless you control a basic land.\n{T}: Add {G}.",
}

THIS_TURN = (
    "  THIS TURN (T11, now): play Ba Sing Se; cast Evolution Sage + Michelangelo, Improviser; "
    "attack: Michelangelo, Weirdness to 11; hold: ~2 mana spare [game plan T10]"
)
LIVE_REASONING = (
    "Ba Sing Se is a free land drop that develops mana without spending castable resources, "
    "keeping my 5 mana intact to cast Evolution Sage or Michelangelo, Improviser afterward."
)


def _state(*, hand=None, active=ME, phase="Phase_Main1", stack=None) -> dict:
    return {
        "match_id": "landfall-t11",
        "local_seat_id": ME,
        "turn": {"turn_number": 11, "active_player": active, "priority_player": ME, "phase": phase},
        "players": [
            {"seat_id": THEM, "life_total": 20, "is_local": False, "lands_played": 0},
            {"seat_id": ME, "life_total": 20, "is_local": True, "lands_played": 0},
        ],
        "battlefield": [],
        "hand": list(hand if hand is not None else [SAGE, IMPROVISER, BA_SING_SE]),
        "stack": list(stack or []),
        "graveyard": [],
        "exile": [],
        "command": [],
        "decision_context": {},
    }


def _decision(*, sage_payable: bool = True):
    """Cast Sage (idx:0), Cast Improviser (idx:1), Play Ba Sing Se (idx:2), Pass."""
    actions = [
        {"actionType": "ActionType_Cast", "grpId": 69610, "instanceId": 496, "hasAutoTap": sage_payable},
        {"actionType": "ActionType_Cast", "grpId": 70001, "instanceId": 505, "hasAutoTap": True},
        {"actionType": "ActionType_Play", "grpId": 97547, "instanceId": 513},
        {"actionType": "ActionType_Pass"},
    ]
    names = {69610: "Evolution Sage", 70001: "Michelangelo, Improviser", 97547: "Ba Sing Se"}
    return build_pending_decision(
        {"has_pending": True, "request_type": "ActionsAvailable", "actions": actions, "can_pass": True},
        resolve_name=lambda grp: names.get(grp, f"Card {grp}"),
    )


class _Backend:
    def __init__(self, answer: str):
        self.answer = answer

    def complete(self, system, user, *args, **kwargs):
        return self.answer


def _land_answer(reasoning: str = LIVE_REASONING) -> str:
    return '{"option_ids": ["idx:2"], "reasoning": "%s"}' % reasoning


# --- recognition ---------------------------------------------------------------


def test_landfall_wordings_are_recognised():
    assert landfall_trigger(SAGE)
    cobra = {
        "type_line": "Creature — Snake",
        "oracle_text": "Landfall — Whenever a land enters the battlefield under your control, add one "
        "mana of any color.",
    }
    assert landfall_trigger(cobra)
    plural = {
        "type_line": "Enchantment",
        "oracle_text": "Whenever one or more lands you control enter, create a 1/1 Insect token.",
    }
    assert landfall_trigger(plural)


def test_non_triggers_and_land_first_payoffs_are_not_landfall():
    blaze = {
        "type_line": "Instant",
        "oracle_text": "Landfall — If you had a land enter the battlefield under your control this turn, "
        "Searing Blaze deals 3 damage instead.",
    }
    assert not landfall_trigger(blaze)
    punisher = {
        "type_line": "Enchantment",
        "oracle_text": "Whenever a land an opponent controls enters, that player loses 1 life.",
    }
    assert not landfall_trigger(punisher)
    bloodghast = {
        "type_line": "Creature — Vampire Spirit",
        "oracle_text": "Bloodghast can't block.\nLandfall — Whenever a land you control enters, you may "
        "return Bloodghast from your graveyard to the battlefield.",
    }
    assert not landfall_trigger(bloodghast)
    assert not landfall_trigger(IMPROVISER)


# --- the live turn ----------------------------------------------------------------


def test_live_turn_11_casts_sage_before_ba_sing_se():
    planner = ActionPlanner(backend=_Backend(_land_answer()))
    chosen = planner.plan_decision_options(_decision(), _state())
    assert chosen == ["idx:0"]
    assert "Evolution Sage" in planner._last_decision_reasoning
    assert "Ba Sing Se" in planner._last_decision_reasoning
    assert planner._last_decision_trace["landfall_order"]["replaced"] == "idx:2"


def test_this_turn_plan_line_is_enough_intent():
    decision = _decision()
    first = landfall_first(decision, _state(), "idx:2", reasoning="Free land drop.", plan_block=THIS_TURN)
    assert first is not None and first.option_id == "idx:0"


def test_board_math_line_casts_count_as_intent():
    first = landfall_first(_decision(), _state(), "idx:2", planned_names={"Evolution Sage"})
    assert first is not None and first.card_name == "Evolution Sage"


# --- when the land stays first ------------------------------------------------------


def test_no_plan_to_cast_it_keeps_the_land():
    planner = ActionPlanner(backend=_Backend(_land_answer("Free land drop, then Michelangelo, Improviser.")))
    assert planner.plan_decision_options(_decision(), _state()) == ["idx:2"]


def test_holding_the_landfall_card_keeps_the_land():
    first = landfall_first(
        _decision(), _state(), "idx:2", reasoning="Play the land and hold Evolution Sage for next turn."
    )
    assert first is None


def test_unpayable_landfall_card_keeps_the_land():
    # It needs the land's mana: land first is the only way to cast it.
    first = landfall_first(_decision(sage_payable=False), _state(), "idx:2", planned_names={"Evolution Sage"})
    assert first is None


def test_x_cost_landfall_card_is_left_to_the_model():
    hydra = dict(SAGE, mana_cost="{X}{G}{G}")
    first = landfall_first(
        _decision(), _state(hand=[hydra, IMPROVISER, BA_SING_SE]), "idx:2", planned_names={"Evolution Sage"}
    )
    assert first is None


def test_only_on_our_main_phase_with_an_empty_stack():
    planned = {"Evolution Sage"}
    assert landfall_first(_decision(), _state(active=THEM), "idx:2", planned_names=planned) is None
    assert landfall_first(_decision(), _state(stack=[IMPROVISER]), "idx:2", planned_names=planned) is None


def test_a_cast_pick_is_never_rewritten():
    assert landfall_first(_decision(), _state(), "idx:1", planned_names={"Evolution Sage"}) is None


# --- the land-first defaults ----------------------------------------------------------


def test_legacy_preflight_defers_to_the_model_with_a_landfall_cast_pending():
    legal = ["Cast Evolution Sage [OK]", "Play Land: Ba Sing Se", "Pass"]
    assert landfall_cast_pending(_state(), legal) == "Evolution Sage"
    state = dict(
        _state(), _bridge_request_type="ActionsAvailable", _bridge_request_class="ActionsAvailableRequest"
    )
    planner = ActionPlanner(backend=_Backend(""), land_drop_first=True)
    assert planner._should_force_land_drop(state, legal, {"type": "actions_available"}) is None
    no_landfall = ["Cast Michelangelo, Improviser [OK]", "Play Land: Ba Sing Se", "Pass"]
    assert planner._should_force_land_drop(state, no_landfall, {"type": "actions_available"}) == (
        "Play Land: Ba Sing Se"
    )


def test_board_math_fallback_casts_a_scheduled_landfall_card_first(monkeypatch):
    from types import SimpleNamespace

    import arenamcp.board_assessment as board_assessment

    step = SimpleNamespace(land="Ba Sing Se", casts=("Evolution Sage", "Michelangelo, Improviser"))
    assessment = SimpleNamespace(our_turn=True, lookahead=[step], line_search=None)
    monkeypatch.setattr(board_assessment, "assess", lambda state: assessment)
    picked, why = board_math_option_pick(_decision(), _state())
    assert picked == ["idx:0"]
    assert "landfall" in why


def test_preflight_plan_type_is_still_land_without_landfall():
    legal = ["Cast Michelangelo, Improviser [OK]", "Play Land: Ba Sing Se", "Pass"]
    state = dict(
        _state(hand=[IMPROVISER, BA_SING_SE]),
        _bridge_request_type="ActionsAvailable",
        _bridge_request_class="ActionsAvailableRequest",
    )
    planner = ActionPlanner(backend=_Backend(""), land_drop_first=True)
    plan = planner.plan_actions(state, "decision_required", legal, {"type": "actions_available"})
    assert plan.actions and plan.actions[0].action_type == ActionType.PLAY_LAND


def test_fetch_for_missing_color_cracks_fabled_passage_on_opp_end_step_with_zero_green():
    from arenamcp.decisions import DecisionOption, PendingDecision
    from arenamcp.landfall_order import fetch_for_missing_color

    fabled = {
        "instance_id": 501,
        "name": "Fabled Passage",
        "controller_seat_id": 1,
        "type_line": "Land",
        "oracle_text": "{T}, Sacrifice Fabled Passage: Search your library for a basic land card, put it onto the battlefield tapped, then shuffle.",
    }
    chocobo = {
        "instance_id": 502,
        "name": "Sazh's Chocobo",
        "mana_cost": "{G}",
        "type_line": "Creature — Bird",
    }
    state = {
        "local_seat_id": 1,
        "turn": {"turn_number": 2, "active_player": 2, "phase": "Phase_Ending", "step": "Step_End"},
        "players": [{"seat_id": 1, "life_total": 20, "is_local": True}],
        "battlefield": [fabled],
        "hand": [chocobo],
        "stack": [],
    }
    decision = PendingDecision(
        (2, 1),
        "ActionsAvailable",
        (
            DecisionOption(
                "idx:0",
                "Activate Fabled Passage",
                payable=True,
                meta={"actionType": "ActionType_Activate", "instanceId": 501},
            ),
            DecisionOption("pass", "Pass", payable=True, meta={"actionType": "ActionType_Pass"}),
        ),
    )

    # Reported case (match 4b572bfd): 0 green sources on opp end step -> must crack Fabled Passage.
    verdict = fetch_for_missing_color(decision, state, "pass")
    assert verdict is not None
    assert verdict.option_id == "idx:0"
    assert "G" in verdict.missing_colors

    # Opposite control 1: Forest already on board -> do not override Pass.
    with_forest = dict(
        state,
        battlefield=[
            fabled,
            {
                "instance_id": 503,
                "name": "Forest",
                "controller_seat_id": 1,
                "type_line": "Basic Land — Forest",
            },
        ],
    )
    assert fetch_for_missing_color(decision, with_forest, "pass") is None

    # Opposite control 2: opponent's Main 1 (not end step) -> wait for end step.
    opp_main = dict(
        state,
        turn={"turn_number": 2, "active_player": 2, "phase": "Phase_Main1", "step": ""},
    )
    assert fetch_for_missing_color(decision, opp_main, "pass") is None

    # Opposite control 3: paid fetchland ({2}, {T}, Sacrifice ...) is never forced.
    paid_fetch = dict(
        fabled,
        name="Shire Terrace",
        oracle_text="{2}, {T}, Sacrifice Shire Terrace: Search your library for a basic land card, put it onto the battlefield tapped, then shuffle.",
    )
    assert fetch_for_missing_color(decision, dict(state, battlefield=[paid_fetch]), "pass") is None


def test_colored_land_over_colorless_prefers_green_or_fetch_on_t1_with_elves():
    from arenamcp.decisions import DecisionOption, PendingDecision
    from arenamcp.landfall_order import colored_land_over_colorless

    demo = {
        "instance_id": 601,
        "name": "Demolition Field",
        "type_line": "Land",
        "oracle_text": "{T}: Add {C}.\n{2}, {T}, Sacrifice Demolition Field: Destroy target nonbasic land.",
    }
    elven = {
        "instance_id": 602,
        "name": "Elven Passage",
        "type_line": "Land",
        "oracle_text": "{T}, Pay 1 life, Sacrifice Elven Passage: Search your library for a basic land card, put it onto the battlefield tapped, then shuffle.",
    }
    elves = {
        "instance_id": 603,
        "name": "Llanowar Elves",
        "mana_cost": "{G}",
        "type_line": "Creature — Elf Druid",
    }
    state = {
        "local_seat_id": 1,
        "turn": {"turn_number": 1, "active_player": 1, "phase": "Phase_Main1", "step": ""},
        "players": [{"seat_id": 1, "life_total": 20, "is_local": True}],
        "battlefield": [],
        "hand": [demo, elven, elves],
        "stack": [],
    }
    decision = PendingDecision(
        (1, 1),
        "ActionsAvailable",
        (
            DecisionOption(
                "idx:0",
                "Play Demolition Field",
                payable=True,
                meta={"actionType": "ActionType_Play", "instanceId": 601},
            ),
            DecisionOption(
                "idx:1",
                "Play Elven Passage",
                payable=True,
                meta={"actionType": "ActionType_Play", "instanceId": 602},
            ),
            DecisionOption("pass", "Pass", payable=True, meta={"actionType": "ActionType_Pass"}),
        ),
    )

    # Reported case (match 905effb6 T1): Demolition Field chosen over Elven Passage with Llanowar Elves.
    verdict = colored_land_over_colorless(decision, state, "idx:0")
    assert verdict is not None
    assert verdict.option_id == "idx:1"

    # Opposite control: Forest already on battlefield -> Demolition Field is allowed.
    with_forest = dict(
        state,
        battlefield=[
            {
                "instance_id": 604,
                "name": "Forest",
                "controller_seat_id": 1,
                "type_line": "Basic Land — Forest",
            }
        ],
    )
    assert colored_land_over_colorless(decision, with_forest, "idx:0") is None


def test_opponent_turn_lethal_keeps_bounded_thinking_under_e4(monkeypatch):
    import arenamcp.selective_thinking as st
    from arenamcp.decisions import DecisionOption, PendingDecision

    monkeypatch.setattr(st, "pivotal_evidence", lambda *a, **kw: ("lethal opportunity or threat",))

    calls = []

    class _CapBackend:
        model = "current"

        def complete(
            self,
            system,
            user,
            max_tokens=None,
            *,
            reasoning_effort=None,
            thinking_token_budget=None,
            **kwargs,
        ):
            calls.append(
                {
                    "reasoning_effort": reasoning_effort,
                    "thinking_token_budget": thinking_token_budget,
                }
            )
            return '{"option_ids": ["pass"], "reasoning": "checked lethal"}'

    planner = ActionPlanner(backend=_CapBackend())
    planner.pivotal_thinking = True
    state = {
        "local_seat_id": 1,
        "turn": {"turn_number": 12, "active_player": 2, "phase": "Phase_Main1", "step": ""},
        "players": [
            {"seat_id": 1, "life_total": 12, "is_local": True},
            {"seat_id": 2, "life_total": 6, "is_local": False},
        ],
        "battlefield": [],
        "hand": [],
        "stack": [],
    }
    decision = PendingDecision(
        (12, 1),
        "ActionsAvailable",
        (
            DecisionOption(
                "idx:0",
                "Activate Elven Passage",
                payable=True,
                meta={"actionType": "ActionType_Activate", "instanceId": 999},
            ),
            DecisionOption("pass", "Pass", payable=True, meta={"actionType": "ActionType_Pass"}),
        ),
    )
    planner._llm_decision_options(decision, state)
    assert calls
    assert calls[0].get("reasoning_effort") == "high"
    assert calls[0].get("thinking_token_budget") == 128

    # Opposite control: non-lethal opponent turn stays routine (no thinking).
    calls.clear()
    monkeypatch.setattr(st, "pivotal_evidence", lambda *a, **kw: ("commander or engine cast",))
    planner._llm_decision_options(decision, state)
    assert calls
    assert calls[0].get("reasoning_effort") is None
    assert calls[0].get("thinking_token_budget") is None


def test_commander_return_guard_handles_bridge_prompt_when_log_context_lags():
    from arenamcp.decisions import DecisionOption, PendingDecision

    called = []

    class _NoCallBackend:
        def complete(self, *args, **kwargs):
            called.append(True)
            return '{"option_ids": ["optional:decline"], "reasoning": "should not be called"}'

    decision = PendingDecision(
        (205, 266),
        "OptionalAction",
        (
            DecisionOption(
                "optional:accept",
                "Accept the optional effect",
                meta={
                    "sourceId": 0,
                    "recipients": [],
                    "promptCardIds": [507],
                    "promptCards": ["Crucias, Titan of the Waves"],
                    "promptText": "Move your commander to the command zone?",
                },
            ),
            DecisionOption(
                "optional:decline",
                "Decline the optional effect",
                meta={"promptText": "Move your commander to the command zone?"},
            ),
        ),
        source_label="Crucias, Titan of the Waves",
        prompt_text="Move your commander to the command zone?",
    )

    # Reported case (match e29d2396): bridge delivers OptionalAction before log decision_context matches.
    state = {
        "local_seat_id": 2,
        "decision_context": {},
        "exile": [{"instance_id": 507, "name": "Crucias, Titan of the Waves"}],
    }
    planner = ActionPlanner(backend=_NoCallBackend())
    assert planner.plan_decision_options(decision, state) == ["optional:accept"]
    assert not called

    # Opposite control: a normal optional ETB prompt (not moving commander) still asks the LLM.
    other = PendingDecision(
        (205, 267),
        "OptionalAction",
        (
            DecisionOption("optional:accept", "Accept", meta={"promptText": "Draw a card?"}),
            DecisionOption("optional:decline", "Decline", meta={"promptText": "Draw a card?"}),
        ),
        source_label="Some Trigger",
        prompt_text="Draw a card?",
    )
    assert planner.plan_decision_options(other, state) == ["optional:decline"]
    assert called == [True]


def test_landfall_fetch_guard_and_notes_trigger_before_combat_with_mossborn_hydra():
    from arenamcp.decisions import DecisionOption, PendingDecision
    from arenamcp.landfall_order import fetch_for_landfall_combat, landfall_fetch_notes

    elven = {
        "instance_id": 701,
        "name": "Elven Passage",
        "controller_seat_id": 1,
        "type_line": "Land",
        "oracle_text": "{T}, Pay 1 life, Sacrifice Elven Passage: Search your library for a basic land card, put it onto the battlefield tapped, then shuffle.",
    }
    hydra = {
        "instance_id": 702,
        "name": "Mossborn Hydra",
        "controller_seat_id": 1,
        "type_line": "Creature — Elemental Hydra",
        "power": 16,
        "toughness": 16,
        "is_tapped": False,
        "has_summoning_sickness": False,
        "oracle_text": "Trample\nLandfall — Whenever a land you control enters, double the number of +1/+1 counters on this creature.",
    }
    state = {
        "local_seat_id": 1,
        "turn": {"turn_number": 9, "active_player": 1, "phase": "Phase_Main1", "step": ""},
        "players": [{"seat_id": 1, "life_total": 18, "is_local": True}],
        "battlefield": [elven, hydra],
        "hand": [],
        "stack": [],
    }
    decision = PendingDecision(
        (9, 1),
        "ActionsAvailable",
        (
            DecisionOption(
                "idx:0",
                "Activate Elven Passage",
                payable=True,
                meta={"actionType": "ActionType_Activate", "instanceId": 701},
            ),
            DecisionOption("pass", "Pass", payable=True, meta={"actionType": "ActionType_Pass"}),
        ),
    )

    notes = landfall_fetch_notes(decision, state)
    assert notes and "Mossborn Hydra" in notes[0] and "Elven Passage" in notes[0]

    # Reported case (2026-12-02 19:59:33): model picks Pass before combat -> guard cracks Elven Passage!
    verdict = fetch_for_landfall_combat(decision, state, "pass")
    assert verdict is not None
    assert verdict.option_id == "idx:0"

    # Opposite control 1: Hydra is summoning-sick -> do not force pre-combat crack.
    sick_hydra = dict(hydra, has_summoning_sickness=True)
    assert fetch_for_landfall_combat(decision, dict(state, battlefield=[elven, sick_hydra]), "pass") is None

    # Opposite control 2: Main 2 (combat already over) -> do not force.
    main2_state = dict(state, turn={"turn_number": 9, "active_player": 1, "phase": "Phase_Main2", "step": ""})
    assert fetch_for_landfall_combat(decision, main2_state, "pass") is None

    # Opposite control 3: Life is 2 and Elven Passage costs 1 life -> do not force.
    low_life = dict(state, players=[{"seat_id": 1, "life_total": 2, "is_local": True}])
    assert fetch_for_landfall_combat(decision, low_life, "pass") is None


def test_non_trivial_own_turn_choice_uses_96_token_bounded_thinking(monkeypatch):
    import arenamcp.selective_thinking as st
    from arenamcp.decisions import DecisionOption, PendingDecision

    monkeypatch.setattr(st, "pivotal_evidence", lambda *a, **kw: ())
    calls = []

    class _CapBackend:
        model = "current"

        def complete(
            self,
            system,
            user,
            max_tokens=None,
            *,
            reasoning_effort=None,
            thinking_token_budget=None,
            **kwargs,
        ):
            calls.append(
                {
                    "reasoning_effort": reasoning_effort,
                    "thinking_token_budget": thinking_token_budget,
                }
            )
            return '{"option_ids": ["pass"], "reasoning": "checked"}'

    planner = ActionPlanner(backend=_CapBackend())
    planner.pivotal_thinking = True
    state = {
        "local_seat_id": 1,
        "turn": {"turn_number": 3, "active_player": 1, "phase": "Phase_Main1", "step": ""},
        "players": [
            {"seat_id": 1, "life_total": 20, "is_local": True},
            {"seat_id": 2, "life_total": 20, "is_local": False},
        ],
        "battlefield": [],
        "hand": [],
        "stack": [],
    }
    multi_menu = PendingDecision(
        (3, 1),
        "ActionsAvailable",
        (
            DecisionOption("idx:0", "Play Forest", payable=True, meta={"actionType": "ActionType_Play"}),
            DecisionOption(
                "idx:1", "Cast Llanowar Elves", payable=True, meta={"actionType": "ActionType_Cast"}
            ),
            DecisionOption("pass", "Pass", payable=True, meta={"actionType": "ActionType_Pass"}),
        ),
    )
    planner._llm_decision_options(multi_menu, state)
    assert calls and calls[-1]["reasoning_effort"] == "high"
    assert calls[-1]["thinking_token_budget"] == 96

    # Opposite control: trivial Pass-only window keeps thinking OFF.
    calls.clear()
    pass_only = PendingDecision(
        (3, 2),
        "ActionsAvailable",
        (DecisionOption("pass", "Pass", payable=True, meta={"actionType": "ActionType_Pass"}),),
    )
    planner._llm_decision_options(pass_only, state)
    assert calls and calls[-1]["reasoning_effort"] is None
    assert calls[-1]["thinking_token_budget"] is None
