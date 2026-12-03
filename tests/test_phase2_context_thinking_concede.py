"""Phase 2 tests: adversarial tactical context, stack thinking budgets, guard profile, and auto-concede.

Covers reported cases and opposite controls for:
1. Compact remaining library outs summary wired into volatile tactical context while preserving
   byte-identical match system prompt (KV-cache prefix stability).
2. Compact OpponentRead / threat posture (<= 2 lines) wired into tactical context only when
   opponent has public played cards (never leaking hidden zones).
3. Zone transfer formatting preserving source -> destination (and category), replacing "moved zones".
4. Stack spell X-values and chosen modes (string, numeric indices -> bulleted oracle text, GRE annotations).
5. Stack/combat/mulligan/pivotal bounded thinking budgets + ARENAMCP_THINKING_ROWS kill-switch
   + background.game_plan staying cap_low.
6. Guard settings opt-in promoted profile (attack_line + mode -> "on") with env precedence.
7. Auto-concede confirmed-lethal gate: projected pre-combat capped <= 0.85 (never auto-concedes),
   confirmed declared attackers & lethal stack spells with zero outs still fire cleanly (>= 0.95),
   and counterspells / instant outs block stack-spell concedes.
"""

from __future__ import annotations

import json
from copy import deepcopy
from types import SimpleNamespace
from typing import Any

from tests.concede_fakes import Harness
from tests.test_concede import FLYING, basic, board, creature, spell

from arenamcp.coach import CoachEngine
from arenamcp.concede import (
    DEFAULT_THRESHOLD,
    estimate_loss,
)
from arenamcp.guard_settings import (
    GUARD_DEFAULTS,
    GUARD_PROFILE_ENV,
    PROMOTED_GUARD_DEFAULTS,
    active_guard_profile,
    guard_mode,
    guard_source,
)
from arenamcp.match_context import (
    compact_library_outs_summary,
    prepare_match_context,
    reset_seen_rules,
    shared_match_system_prompt,
)
from arenamcp.model_call_settings import (
    BOUNDED_LOW_THINKING_BUDGET,
    GLM_ROW,
    PIVOTAL_AMPLE_CLOCK_BUDGET,
    alias_effort,
    decision_thinking_budget,
    effort_for_backend,
)

LOCAL_SEAT = 1
OPP_SEAT = 2


def _fmt() -> CoachEngine:
    return CoachEngine.__new__(CoachEngine)


def _base_state(**overrides: Any) -> dict[str, Any]:
    st: dict[str, Any] = {
        "match_id": "phase2-match-1",
        "game_number": 1,
        "local_seat_id": LOCAL_SEAT,
        "opponent_seat_id": OPP_SEAT,
        "turn": {
            "turn_number": 5,
            "phase": "Phase_Main1",
            "step": "",
            "active_player": LOCAL_SEAT,
            "priority_player": LOCAL_SEAT,
        },
        "players": [
            {"seat_id": LOCAL_SEAT, "is_local": True, "life_total": 16, "lands_played": 0, "hand_size": 3},
            {"seat_id": OPP_SEAT, "is_local": False, "life_total": 18, "lands_played": 1, "hand_size": 3},
        ],
        "battlefield": [],
        "hand": [],
        "stack": [],
        "graveyard": [],
        "exile": [],
        "command": [],
        "recent_events": [],
        "legal_actions": ["Pass"],
    }
    st.update(overrides)
    return st


# ── 1. Compact library outs summary & KV-cache preservation ───────────────


def test_compact_library_outs_certain_uncertain_and_empty_control():
    catalog = {
        1001: {
            "name": "Plains",
            "type_line": "Basic Land — Plains",
            "oracle_text": "({T}: Add {W}.)",
            "cmc": 0,
        },
        1002: {
            "name": "Swords to Plowshares",
            "type_line": "Instant",
            "oracle_text": "Exile target creature.",
            "mana_cost": "{W}",
            "cmc": 1,
        },
        1003: {
            "name": "Wrath of God",
            "type_line": "Sorcery",
            "oracle_text": "Destroy all creatures. They can't be regenerated.",
            "mana_cost": "{2}{W}{W}",
            "cmc": 4,
        },
        1004: {
            "name": "Savannah Lions",
            "type_line": "Creature — Cat",
            "oracle_text": "",
            "mana_cost": "{W}",
            "cmc": 1,
            "power": 2,
            "toughness": 1,
        },
        1005: {
            "name": "Baneslayer Angel",
            "type_line": "Creature — Angel",
            "oracle_text": "Flying, first strike, lifelink",
            "mana_cost": "{3}{W}{W}",
            "cmc": 5,
            "power": 5,
            "toughness": 5,
        },
    }
    deck = [1001] * 10 + [1002] * 4 + [1003] * 2 + [1004] * 3 + [1005] * 1  # 20 cards total
    st = _base_state(deck_cards=deck, zones={"library_count": 20})

    summary = compact_library_outs_summary(st, card_lookup=lambda gid: catalog.get(gid))
    lines = summary.splitlines()
    assert 1 <= len(lines) <= 2
    assert lines[0].startswith("Library outs (20 left):")
    assert "lands 10 (50%)" in lines[0]
    assert "removal/interaction 4 (20%)" in lines[0]
    assert "sweepers 2 (10%)" in lines[0]
    assert "creatures 4 (20%)" in lines[0]
    assert "finishers 1 (5%)" in lines[0]

    # Uncertain library (e.g. extra card unaccounted for) omits exact % draw odds.
    st_uncertain = _base_state(
        deck_cards=deck,
        zones={"library_count": 23},
    )
    unc = compact_library_outs_summary(st_uncertain, card_lookup=lambda gid: catalog.get(gid))
    assert unc.startswith("Library outs (~20 est., uncertain):")
    assert "%" not in unc

    # Opposite control: no deck/library knowledge emits nothing.
    assert compact_library_outs_summary(_base_state()) == ""


def test_library_outs_wired_to_user_context_and_system_prompt_stays_immutable():
    reset_seen_rules()
    catalog = {
        101: {
            "name": "Forest",
            "type_line": "Basic Land — Forest",
            "oracle_text": "({T}: Add {G}.)",
            "cmc": 0,
        },
        102: {
            "name": "Beast Within",
            "type_line": "Instant",
            "oracle_text": "Destroy target permanent. Its controller creates a 3/3 green Beast creature token.",
            "mana_cost": "{2}{G}",
            "cmc": 3,
        },
        103: {
            "name": "Grizzly Bears",
            "type_line": "Creature — Bear",
            "oracle_text": "",
            "mana_cost": "{1}{G}",
            "cmc": 2,
            "power": 2,
            "toughness": 2,
        },
    }
    deck = [101] * 8 + [102] * 4 + [103] * 8

    s1 = prepare_match_context(
        _base_state(deck_cards=deck, zones={"library_count": 20}),
        card_lookup=lambda g: catalog.get(g),
    )
    sys1 = shared_match_system_prompt(s1, reference_head=s1["deck_reference_stable"])
    ctx1 = _fmt()._format_game_context(s1, for_planner=True)
    assert "Library outs (20 left):" in ctx1
    assert "Library outs" not in sys1

    # Turn 6: draw a Beast Within — volatile user context updates, system prompt stays byte-identical!
    drawn_state = deepcopy(_base_state(deck_cards=deck, zones={"library_count": 19}))
    drawn_state["turn"]["turn_number"] = 6
    drawn_state["hand"] = [{"instance_id": 500, "grp_id": 102, "owner_seat_id": LOCAL_SEAT, **catalog[102]}]
    s2 = prepare_match_context(drawn_state, card_lookup=lambda g: catalog.get(g))
    sys2 = shared_match_system_prompt(s2, reference_head=s2["deck_reference_stable"])
    ctx2 = _fmt()._format_game_context(s2, for_planner=True)
    # Strip the RULES section (which grows in user prompt); the match-immutable head + system prompt stay byte-identical.
    from arenamcp.match_context import split_deck_reference

    head1, _ = split_deck_reference(s1["deck_reference_stable"])
    head2, _ = split_deck_reference(s2["deck_reference_stable"])
    assert shared_match_system_prompt(s1, reference_head=head1) == shared_match_system_prompt(
        s2, reference_head=head2
    )
    assert "Library outs" not in sys2
    assert "Library outs (19 left):" in ctx2
    assert "removal/interaction 3" in ctx2


# ── 2. OpponentRead / threat posture in tactical context ──────────────────


def test_opponent_read_lines_emitted_when_public_cards_seen_and_omitted_otherwise():
    # Opposite control: Turn 1, opponent has played no public cards -> zero Opp read lines.
    empty_ctx = _fmt()._format_game_context(_base_state(), for_planner=True)
    assert "Opp read:" not in empty_ctx

    # Hidden-zone safety: even if a synthetic hidden key exists, no public cards -> no Opp read.
    hidden_only = _base_state(
        opponent_hand=[
            {"name": "Counterspell", "type_line": "Instant", "oracle_text": "Counter target spell."}
        ]
    )
    hidden_ctx = _fmt()._format_game_context(hidden_only, for_planner=True)
    assert "Opp read:" not in hidden_ctx
    assert "Counterspell" not in hidden_ctx

    # Public cards seen: opponent has untapped Islands, a flying creature on board, and Counterspell in GY.
    opp_seen = _base_state(
        battlefield=[
            {
                "instance_id": 201,
                "name": "Island",
                "owner_seat_id": OPP_SEAT,
                "controller_seat_id": OPP_SEAT,
                "type_line": "Basic Land — Island",
                "oracle_text": "({T}: Add {U}.)",
                "is_tapped": False,
            },
            {
                "instance_id": 202,
                "name": "Island",
                "owner_seat_id": OPP_SEAT,
                "controller_seat_id": OPP_SEAT,
                "type_line": "Basic Land — Island",
                "oracle_text": "({T}: Add {U}.)",
                "is_tapped": False,
            },
            {
                "instance_id": 203,
                "name": "Cloudkin Seer",
                "owner_seat_id": OPP_SEAT,
                "controller_seat_id": OPP_SEAT,
                "type_line": "Creature — Elemental Wizard",
                "mana_cost": "{2}{U}",
                "power": 2,
                "toughness": 1,
                "keywords": ["flying"],
                "oracle_text": "Flying",
                "is_tapped": False,
            },
        ],
        graveyard=[
            {
                "instance_id": 204,
                "name": "Counterspell",
                "owner_seat_id": OPP_SEAT,
                "controller_seat_id": OPP_SEAT,
                "type_line": "Instant",
                "mana_cost": "{U}{U}",
                "oracle_text": "Counter target spell.",
            }
        ],
    )
    lines = _fmt()._format_opponent_read_lines(opp_seen, LOCAL_SEAT, OPP_SEAT)
    assert 1 <= len(lines) <= 2
    joined = "\n".join(lines)
    assert "Opp read:" in joined
    assert "2 open mana" in joined
    assert "counterspells" in joined
    assert "flyers" in joined

    ctx = _fmt()._format_game_context(opp_seen, for_planner=True)
    assert "Opp read:" in ctx


# ── 3. Zone transfer formatting ───────────────────────────────────────────


def test_zone_transfer_preserves_source_destination_and_category():
    st = _base_state(
        hand=[{"instance_id": 10, "name": "Opt", "zone_id": 31, "owner_seat_id": LOCAL_SEAT}],
        graveyard=[{"instance_id": 11, "name": "Shock", "zone_id": 33, "owner_seat_id": LOCAL_SEAT}],
        recent_events=[
            {
                "type": "zone_transfer",
                "card": "Thoughtseize Victim",
                "from_zone": "ZoneType_Hand",
                "to_zone": "ZoneType_Graveyard",
                "category": "Discard",
            },
            {
                "type": "zone_transfer",
                "card": "Sheoldred",
                "from_zone": "Battlefield",
                "to_zone": "Exile",
                "category": "Exile",
            },
            {
                "type": "zone_transfer",
                "card": "Numeric Card",
                "from_zone": 31,
                "to_zone": 33,
                "category": "Discard",
            },
            {
                "type": "zone_transfer",
                "card": "Milled Card",
                "from_zone": 999,
                "to_zone": 998,
                "category": "Mill",
            },
        ],
    )
    ctx = _fmt()._format_game_context(st, for_planner=True)
    assert "moved zones" not in ctx
    assert "Thoughtseize Victim: Hand -> Graveyard (Discard)" in ctx
    assert "Sheoldred: Battlefield -> Exile" in ctx
    assert "Numeric Card: Hand -> Graveyard (Discard)" in ctx
    assert "Milled Card: Library -> Graveyard (Mill)" in ctx


# ── 4. Stack spell modes and X-values ─────────────────────────────────────


def test_stack_section_preserves_x_values_and_chosen_modes():
    charm_oracle = (
        "Choose two —\n"
        "• Counter target spell.\n"
        "• Return target permanent to its owner's hand.\n"
        "• Draw a card."
    )
    st = _base_state(
        stack=[
            {
                "instance_id": 401,
                "name": "Fireball",
                "controller_seat_id": OPP_SEAT,
                "targeting": [LOCAL_SEAT],
                "x_value": 5,
                "oracle_text": "Fireball deals X damage to any target.",
            },
            {
                "instance_id": 402,
                "name": "Cryptic Command",
                "controller_seat_id": LOCAL_SEAT,
                "chosenModes": [1, 3],
                "oracle_text": charm_oracle,
            },
            {
                "instance_id": 403,
                "name": "March of Otherworldly Light",
                "controller_seat_id": OPP_SEAT,
                "annotations": [
                    {
                        "type": ["AnnotationType_ValueX"],
                        "details": [{"key": "value", "valueInt32": [3]}],
                    }
                ],
                "oracle_text": "Exile target artifact, creature, or enchantment with mana value X or less.",
            },
            {
                "instance_id": 404,
                "name": "Lightning Bolt",
                "controller_seat_id": OPP_SEAT,
                "targeting": [LOCAL_SEAT],
                "oracle_text": "Lightning Bolt deals 3 damage to any target.",
            },
        ]
    )
    lines = _fmt()._format_stack_section(st, LOCAL_SEAT)
    blob = "\n".join(lines)
    assert "1. OPP Fireball -> targets: #1 [X=5]  <- resolves next" in blob
    assert "2. YOU Cryptic Command [mode: Counter target spell.; Draw a card.]" in blob
    assert "3. OPP March of Otherworldly Light [X=3]" in blob
    # Opposite control: plain Lightning Bolt has no [X=...] or [mode: ...].
    bolt_line = next(ln for ln in lines if "Lightning Bolt" in ln)
    assert "[X=" not in bolt_line
    assert "[mode:" not in bolt_line


# ── 5. Bounded stack/opponent-turn thinking & pivotal budget ──────────────


def _fake_backend(alias: str = "current", served: str = "glm-5-flash") -> Any:
    return SimpleNamespace(model=alias, last_served_model=served, last_served_alias=alias)


def test_bounded_thinking_for_stack_combat_mulligan_and_pivotal_clock(monkeypatch):
    monkeypatch.delenv("ARENAMCP_THINKING_ROWS", raising=False)
    monkeypatch.delenv("ARENAMCP_DECISION_THINKING_BUDGET", raising=False)
    monkeypatch.delenv("ARENAMCP_PIVOTAL_THINKING_BUDGET", raising=False)
    monkeypatch.delenv("ARENAMCP_BOUNDED_THINKING_BUDGET", raising=False)

    glm = _fake_backend("current", "glm-5-flash")
    deepseek = _fake_backend("deepseek", "deepseek-chat")
    or_test = _fake_backend("or-gemma", "or-gemma")

    assert GLM_ROW["decision"] == "cap_low"
    assert GLM_ROW["plan"] == "cap_low"

    # Stack / combat / mulligan / stack-active typed windows get bounded "low" + 128 budget on GLM.
    for cc in ("decision.stack", "decision.combat", "decision.mulligan"):
        eff = effort_for_backend(glm, cc, None)
        assert eff == "low", cc
        assert alias_effort("current", cc, None) == "low"
        budget = decision_thinking_budget(glm, cc, requested_effort=None, effective_effort=eff)
        assert budget == BOUNDED_LOW_THINKING_BUDGET == 128

    eff_typed_stack = effort_for_backend(glm, "decision.typed", None, stack_active=True)
    assert eff_typed_stack == "low"
    assert (
        decision_thinking_budget(
            glm, "decision.typed", requested_effort=None, effective_effort=eff_typed_stack, stack_active=True
        )
        == 128
    )

    # Opposite control: routine decision.typed with no stack/pivotal stays unthinking (None).
    assert effort_for_backend(glm, "decision.typed", None) is None
    assert (
        decision_thinking_budget(glm, "decision.typed", requested_effort=None, effective_effort=None) is None
    )

    # Pivotal with ample clock (>= 10s) expands up to 384; without ample clock stays 256.
    eff_piv = effort_for_backend(glm, "decision.typed", "high", pivotal=True)
    assert eff_piv == "low"
    assert (
        decision_thinking_budget(
            glm,
            "decision.typed",
            requested_effort="high",
            effective_effort=eff_piv,
            pivotal=True,
            remaining_clock_s=15.0,
        )
        == PIVOTAL_AMPLE_CLOCK_BUDGET
        == 384
    )
    assert (
        decision_thinking_budget(
            glm,
            "decision.typed",
            requested_effort="high",
            effective_effort=eff_piv,
            pivotal=True,
            remaining_clock_s=5.0,
        )
        == 256
    )

    # background.game_plan stays strictly cap_low (None -> None, high -> low, decision budget None).
    assert effort_for_backend(glm, "background.game_plan", None) is None
    assert effort_for_backend(glm, "background.game_plan", "high") == "low"
    assert (
        decision_thinking_budget(glm, "background.game_plan", requested_effort="high", effective_effort="low")
        is None
    )

    # DeepSeek and OpenRouter keep decision="none" even on decision.stack.
    assert effort_for_backend(deepseek, "decision.stack", None) == "none"
    assert effort_for_backend(or_test, "decision.stack", None) == "none"

    # Instant kill-switch via ARENAMCP_THINKING_ROWS disables thinking & budget completely.
    monkeypatch.setenv("ARENAMCP_THINKING_ROWS", json.dumps({"glm": {"decision": "none"}}))
    for cc in ("decision.stack", "decision.combat", "decision.mulligan", "decision.typed"):
        killed_eff = effort_for_backend(glm, cc, "high", stack_active=True, pivotal=True)
        assert killed_eff == "none"
        assert (
            decision_thinking_budget(
                glm, cc, requested_effort="high", effective_effort=killed_eff, stack_active=True, pivotal=True
            )
            is None
        )


# ── 6. Guard settings opt-in promotion profile ────────────────────────────


def test_guard_settings_profile_promotes_attack_line_and_mode_with_env_precedence(monkeypatch):
    for env_name in (
        GUARD_PROFILE_ENV,
        "ARENAMCP_ATTACK_LINE_GUARD",
        "ARENAMCP_MODE_GUARD",
        "ARENAMCP_LINE_GUARD",
    ):
        monkeypatch.delenv(env_name, raising=False)

    # Default profile now has attack_line and mode promoted to "on".
    assert active_guard_profile() == "default"
    assert GUARD_DEFAULTS["attack_line"] == "on"
    assert GUARD_DEFAULTS["mode"] == "on"
    assert guard_mode("attack_line") == "on"
    assert guard_mode("mode") == "on"
    assert guard_source("attack_line") == "default"

    # Opt-in promoted profile activates attack_line and mode guards.
    monkeypatch.setenv(GUARD_PROFILE_ENV, "promoted")
    assert active_guard_profile() == "promoted"
    assert PROMOTED_GUARD_DEFAULTS["attack_line"] == "on"
    assert PROMOTED_GUARD_DEFAULTS["mode"] == "on"
    assert guard_mode("attack_line") == "on"
    assert guard_mode("mode") == "on"
    assert guard_source("attack_line") in ("default", "profile")
    assert guard_source("mode") in ("default", "profile")

    # Per-guard env override still wins over profile.
    monkeypatch.setenv("ARENAMCP_ATTACK_LINE_GUARD", "off")
    monkeypatch.setenv("ARENAMCP_MODE_GUARD", "shadow")
    assert guard_mode("attack_line") == "off"
    assert guard_source("attack_line") == "env"
    assert guard_mode("mode") == "shadow"
    assert guard_source("mode") == "env"


# ── 7. Tightened auto-concede (confirmed lethal only) ─────────────────────


def test_projected_pre_combat_lethal_is_capped_advisory_and_never_auto_concedes():
    from arenamcp.settings import DEFAULTS

    assert DEFAULTS["concede_require_confirmed_lethal"] is True

    fliers = [
        creature(10, "Dragon A", 2, 6, 6, keywords=FLYING),
        creature(11, "Dragon B", 2, 6, 6, keywords=FLYING),
    ]
    # Opponent's Main1 (attackers NOT declared)
    opp_main1 = board(fliers, life=3, active=2, phase="Phase_Main1", step="")
    est_m1 = estimate_loss(opp_main1, require_confirmed_lethal=True)
    assert est_m1.confidence <= 0.85
    assert est_m1.confidence < DEFAULT_THRESHOLD
    assert est_m1.facts["projected_only"] is True
    assert est_m1.facts["confirmed_lethal"] is False

    # Opposite control: legacy mode (require_confirmed_lethal=False) still flags pre-combat lethal
    est_legacy = estimate_loss(opp_main1, require_confirmed_lethal=False)
    assert est_legacy.confidence >= DEFAULT_THRESHOLD

    # Our Main2 (projected opponent next attack)
    our_main2 = board(fliers, life=3, active=1, phase="Phase_Main2", step="")
    est_m2 = estimate_loss(our_main2, require_confirmed_lethal=True)
    assert est_m2.confidence <= 0.85
    assert est_m2.facts["projected_only"] is True

    # Opponent's BeginCombat (attackers still NOT declared)
    begin_combat = board(fliers, life=3, active=2, phase="Phase_Combat", step="Step_BeginCombat")
    est_bc = estimate_loss(begin_combat, require_confirmed_lethal=True)
    assert est_bc.confidence <= 0.85

    # ConcedeController with concede_require_confirmed_lethal=True never arms or concedes pre-combat.
    harness = Harness(opp_main1)
    harness.settings["concede_require_confirmed_lethal"] = True
    harness.observe(times=3)
    assert harness.states == []
    assert harness.concedes == []


def test_confirmed_declared_lethal_attackers_auto_concedes_cleanly():
    declared_fliers = [
        creature(
            10, "Dragon A", 2, 6, 6, keywords=FLYING, is_attacking=True, tapped=True, attack_target_id=1
        ),
        creature(
            11, "Dragon B", 2, 6, 6, keywords=FLYING, is_attacking=True, tapped=True, attack_target_id=1
        ),
    ]
    for step in ("Step_DeclareBlock", "Step_DeclareBlockers"):
        state = board(declared_fliers, life=5, active=2, phase="Phase_Combat", step=step)
        est = estimate_loss(state, require_confirmed_lethal=True)
        assert est.confidence >= DEFAULT_THRESHOLD, (step, est.blockers)
        assert est.facts["confirmed_lethal"] is True
        assert est.facts["projected_only"] is False
    # Step_CombatDamage stays capped below DEFAULT_THRESHOLD while damage resolves (#148).
    dmg_est = estimate_loss(
        board(declared_fliers, life=5, active=2, phase="Phase_Combat", step="Step_CombatDamage"),
        require_confirmed_lethal=True,
    )
    assert dmg_est.confidence < DEFAULT_THRESHOLD

    # End-to-end ConcedeController arms and sends concede cleanly on confirmed DeclareBlockers lethal.
    declared_state = board(declared_fliers, life=5, active=2, phase="Phase_Combat", step="Step_DeclareBlock")
    harness = Harness(declared_state)
    harness.settings["concede_require_confirmed_lethal"] = True
    harness.observe()
    assert harness.states == ["offering"]
    harness.run_countdown()
    assert len(harness.concedes) == 1
    assert "sent" in harness.states

    # Opposite control: Step_CombatDamage WITHOUT declared attackers stays capped below threshold.
    undeclared_fliers = [
        creature(10, "Dragon A", 2, 6, 6, keywords=FLYING, is_attacking=False),
    ]
    undeclared_dmg = board(
        undeclared_fliers, life=5, active=2, phase="Phase_Combat", step="Step_CombatDamage"
    )
    assert estimate_loss(undeclared_dmg, require_confirmed_lethal=True).confidence < DEFAULT_THRESHOLD


def test_confirmed_declared_attackers_with_castable_out_does_not_concede(monkeypatch):
    declared_flier = creature(
        10, "Dragon", 2, 6, 6, keywords=FLYING, is_attacking=True, tapped=True, attack_target_id=1
    )
    plains = basic(20, 1, "Plains")
    swords = spell(
        30,
        "Swords to Plowshares",
        "Instant",
        "{W}",
        "Exile target creature. Its controller gains life equal to its power.",
    )
    state = board(
        [declared_flier, plains],
        hand=[swords],
        life=5,
        active=2,
        phase="Phase_Combat",
        step="Step_DeclareBlock",
    )
    # With line search enabled: Swords saves us directly (confidence == 0.0).
    est = estimate_loss(state)
    assert est.confidence < DEFAULT_THRESHOLD
    # Without line search: concede's own out scanner still blocks and names Swords to Plowshares.
    monkeypatch.setenv("ARENAMCP_LINE_SEARCH", "0")
    est_no_search = estimate_loss(state)
    assert est_no_search.confidence < DEFAULT_THRESHOLD
    assert any("Swords to Plowshares" in out for out in est_no_search.facts["outs"])


def test_active_lethal_stack_spell_auto_concedes_without_outs_and_respects_counterspell():
    bolt_on_stack = {
        "instance_id": 500,
        "name": "Lightning Bolt",
        "controller_seat_id": 2,
        "owner_seat_id": 2,
        "type_line": "Instant",
        "oracle_text": "Lightning Bolt deals 3 damage to any target.",
        "targeting": [1],
    }
    # No outs -> confirmed lethal stack spell concedes (>= 0.95).
    dead_stack = board([], life=3, active=2, phase="Phase_Main1", step="")
    dead_stack["stack"] = [bolt_on_stack]
    est_dead = estimate_loss(dead_stack)
    assert est_dead.confidence >= DEFAULT_THRESHOLD, est_dead.blockers
    assert est_dead.facts["confirmed_lethal"] is True
    assert est_dead.facts["lethal_stack_spell"] == "Lightning Bolt"

    # Opposite control: Counterspell in hand with 2 untapped Islands IS a live out!
    islands = [basic(20, 1, "Island"), basic(21, 1, "Island")]
    counterspell = spell(30, "Counterspell", "Instant", "{U}{U}", "Counter target spell.")
    with_counter = board(
        islands,
        hand=[counterspell],
        life=3,
        active=2,
        phase="Phase_Main1",
        step="",
    )
    with_counter["stack"] = [bolt_on_stack]
    est_live = estimate_loss(with_counter)
    assert est_live.confidence < DEFAULT_THRESHOLD
    assert any("Counterspell" in out for out in est_live.facts["outs"])

    # Tapped out with Counterspell in hand -> cannot cast -> still concedes!
    tapped_islands = [basic(20, 1, "Island", tapped=True), basic(21, 1, "Island", tapped=True)]
    tapped_counter = board(
        tapped_islands,
        hand=[counterspell],
        life=3,
        active=2,
        phase="Phase_Main1",
        step="",
    )
    tapped_counter["stack"] = [bolt_on_stack]
    assert estimate_loss(tapped_counter).confidence >= DEFAULT_THRESHOLD

    # Lethal X-spell on stack (Fireball with x_value=5 targeting us at 5 life) concedes when no outs.
    fireball_on_stack = {
        "instance_id": 501,
        "name": "Fireball",
        "controller_seat_id": 2,
        "owner_seat_id": 2,
        "type_line": "Sorcery",
        "oracle_text": "Fireball deals X damage to any target.",
        "targeting": [1],
        "x_value": 5,
    }
    x_stack = board([], life=5, active=2, phase="Phase_Main1", step="")
    x_stack["stack"] = [fireball_on_stack]
    est_x = estimate_loss(x_stack)
    assert est_x.confidence >= DEFAULT_THRESHOLD, est_x.blockers
    assert est_x.facts["lethal_stack_damage"] == 5


def test_permanent_spells_abilities_and_conditional_stack_spells_do_not_false_concede():
    """P0-2: permanent spells, multi-ability stack objects, and conditional texts never auto-concede."""
    # 1) Unholy Annex (Enchantment — Room) on stack at 2 life with no Demon.
    unholy_annex = {
        "instance_id": 601,
        "name": "Unholy Annex",
        "controller_seat_id": 2,
        "owner_seat_id": 2,
        "type_line": "Enchantment — Room",
        "oracle_text": (
            "At the beginning of your end step, draw a card and you lose 2 life. "
            "If you control a Demon, instead each opponent loses 2 life and you gain 2 life."
        ),
        "targeting": [],
    }
    st_annex = board([], life=2, active=2, phase="Phase_Main1", step="")
    st_annex["stack"] = [unholy_annex]
    assert estimate_loss(st_annex).confidence < DEFAULT_THRESHOLD

    # 2) Chandra planeswalker permanent spell on stack at 2 life.
    chandra_spell = {
        "instance_id": 602,
        "name": "Chandra, Torch of Defiance",
        "controller_seat_id": 2,
        "owner_seat_id": 2,
        "type_line": "Legendary Planeswalker — Chandra",
        "oracle_text": (
            "+1: Exile the top card of your library. You may cast that card. "
            "If you don't, Chandra, Torch of Defiance deals 2 damage to each opponent."
        ),
        "targeting": [],
    }
    st_chandra = board([], life=2, active=2, phase="Phase_Main1", step="")
    st_chandra["stack"] = [chandra_spell]
    assert estimate_loss(st_chandra).confidence < DEFAULT_THRESHOLD

    # 3) Activated ability on stack whose object carries parent card's full oracle text.
    pw_ability = {
        "instance_id": 603,
        "name": "Chandra, Awakened Inferno",
        "controller_seat_id": 2,
        "owner_seat_id": 2,
        "object_type": "GameObjectType_Ability",
        "type_line": "Instant",  # Even if type metadata were noisy, object_type=Ability must be rejected.
        "oracle_text": "Chandra deals 5 damage to each opponent.",
        "targeting": [1],
    }
    st_ability = board([], life=5, active=2, phase="Phase_Main1", step="")
    st_ability["stack"] = [pw_ability]
    assert estimate_loss(st_ability).confidence < DEFAULT_THRESHOLD

    # 4) Conditional instant (if / instead / kicker / modal choose) must not false-concede.
    conditional_instant = {
        "instance_id": 604,
        "name": "Conditional Burn",
        "controller_seat_id": 2,
        "owner_seat_id": 2,
        "type_line": "Instant",
        "oracle_text": "If you control a Demon, Conditional Burn deals 4 damage to each opponent.",
        "targeting": [],
    }
    st_cond = board([], life=3, active=2, phase="Phase_Main1", step="")
    st_cond["stack"] = [conditional_instant]
    assert estimate_loss(st_cond).confidence < DEFAULT_THRESHOLD

    # Opposite control: unconditional Lightning Bolt Instant targeting us still auto-concedes.
    bolt = {
        "instance_id": 605,
        "name": "Lightning Bolt",
        "controller_seat_id": 2,
        "owner_seat_id": 2,
        "type_line": "Instant",
        "oracle_text": "Lightning Bolt deals 3 damage to any target.",
        "targeting": [1],
    }
    st_bolt = board([], life=3, active=2, phase="Phase_Main1", step="")
    st_bolt["stack"] = [bolt]
    assert estimate_loss(st_bolt).confidence >= DEFAULT_THRESHOLD


def test_proxy_and_planner_wire_bounded_thinking_for_stack_combat_and_clock(monkeypatch):
    """P1-6: ProxyBackend.complete and ActionPlanner wire stack_active, combat_active, and remaining_clock_s."""
    from types import SimpleNamespace

    from arenamcp.action_planner import ActionPlanner
    from arenamcp.backends.proxy import ProxyBackend
    from arenamcp.decisions import DecisionOption, PendingDecision

    monkeypatch.delenv("ARENAMCP_THINKING_ROWS", raising=False)
    monkeypatch.delenv("ARENAMCP_DECISION_THINKING_BUDGET", raising=False)
    monkeypatch.delenv("ARENAMCP_PIVOTAL_THINKING_BUDGET", raising=False)
    monkeypatch.delenv("ARENAMCP_BOUNDED_THINKING_BUDGET", raising=False)

    captured: list[dict] = []

    class _FakeClient:
        def with_options(self, **kwargs):
            return self

        class chat:
            class completions:
                @staticmethod
                def create(**kwargs):
                    captured.append(dict(kwargs))
                    msg = SimpleNamespace(
                        content='{"option_ids": ["pass"], "reasoning": "ok"}',
                        reasoning_content=None,
                    )
                    return SimpleNamespace(
                        choices=[SimpleNamespace(message=msg, finish_reason="stop")],
                        model="glm-5.3-flash",
                        usage=None,
                    )

    backend = ProxyBackend(model="current", api_key="sk-test", base_url="http://127.0.0.1:4000/v1")
    backend._served_model = "glm-5.3-flash"
    monkeypatch.setattr(backend, "_get_client", lambda: _FakeClient())

    # 1) Non-empty stack typed decision -> stack_active=True -> bounded low thinking (128 tok).
    planner = ActionPlanner(backend, timeout=15.0, separate_strategy_planning=False, land_drop_first=False)
    stack_state = {
        "match_id": "m-p16",
        "local_seat_id": 1,
        "turn": {"turn_number": 4, "phase": "Phase_Main1", "active_player": 2},
        "players": [
            {"seat_id": 1, "is_local": True, "life": 20},
            {"seat_id": 2, "is_local": False, "life": 20},
        ],
        "battlefield": [],
        "hand": [],
        "stack": [{"instance_id": 99, "name": "Shock", "controller_seat_id": 2}],
    }
    dec = PendingDecision(
        (1, 1),
        "ActionsAvailable",
        (
            DecisionOption("opt_a", "Cast Opt", payable=True, meta={"actionType": "ActionType_Cast"}),
            DecisionOption("pass", "Pass"),
        ),
    )
    planner.plan_decision_options(dec, stack_state)
    assert captured
    stack_extra = captured[-1]["extra_body"]
    assert stack_extra["chat_template_kwargs"]["reasoning_effort"] == "low"
    assert stack_extra["thinking_token_budget"] == 128

    # 2) Opposite control: empty stack routine typed decision -> unthinking ("none"), no token budget.
    captured.clear()
    routine_state = {**stack_state, "stack": []}
    planner.plan_decision_options(dec, routine_state)
    assert captured
    routine_extra = captured[-1]["extra_body"]
    assert routine_extra["chat_template_kwargs"]["reasoning_effort"] == "none"
    assert "thinking_token_budget" not in routine_extra

    # 3) Combat declaration via plan_actions -> combat_active=True -> bounded low thinking (128 tok).
    captured.clear()
    combat_state = {
        **routine_state,
        "turn": {"turn_number": 4, "phase": "Phase_Combat", "step": "Step_DeclareAttack", "active_player": 1},
    }
    planner.plan_actions(combat_state, "decision_required", ["Attack with: Bear [id:10]"])
    assert captured
    combat_extra = captured[0]["extra_body"]
    assert combat_extra["chat_template_kwargs"]["reasoning_effort"] == "low"
    assert combat_extra["thinking_token_budget"] == 128

    # 4) Pivotal call with ample remaining_clock_s >= 10s -> 384-token budget.
    captured.clear()
    backend.complete(
        "sys",
        "usr",
        call_class="decision.typed",
        reasoning_effort="high",
        pivotal=True,
        remaining_clock_s=15.0,
    )
    assert captured[-1]["extra_body"]["thinking_token_budget"] == 384

    # 5) Kill-switch still wins even when stack_active=True.
    captured.clear()
    monkeypatch.setenv("ARENAMCP_THINKING_ROWS", '{"glm":{"decision":"none"}}')
    backend.complete("sys", "usr", call_class="decision.typed", stack_active=True)
    assert captured[-1]["extra_body"]["chat_template_kwargs"]["reasoning_effort"] == "none"
    assert "thinking_token_budget" not in captured[-1]["extra_body"]


def test_native_nemotron_and_gemma_model_family_settings_and_params(monkeypatch):
    """Native client config for Nemotron 3.5 Super VL, local Gemma 4, and coach-* LoRA adapters."""
    from arenamcp.backends.proxy import ProxyBackend
    from arenamcp.model_call_settings import (
        decision_thinking_budget,
        effort_for_backend,
        family_from_alias,
        family_from_served,
    )

    monkeypatch.delenv("ARENAMCP_THINKING_ROWS", raising=False)
    monkeypatch.delenv("ARENAMCP_DECISION_THINKING_BUDGET", raising=False)

    assert family_from_served("nemotron-3.5-super-vl") == "nemotron"
    assert family_from_served("gemma-4-26b-a4b-local") == "gemma"
    assert family_from_served("coach-champion") == "coach-lora"
    assert family_from_alias("gemma-4-26b-base-eval") == "gemma"
    assert family_from_alias("coach-canary") == "coach-lora"

    # Nemotron 3.5 Super VL: native enable_thinking + medium_effort mapping
    nem = ProxyBackend(model="current", api_key="sk-test", base_url="http://127.0.0.1:4000/v1")
    nem.last_served_model = "nemotron-3.5-super-vl"
    nem.last_served_alias = "current"
    assert effort_for_backend(nem, "decision.typed", None) is None
    assert effort_for_backend(nem, "decision.typed", None, stack_active=True) == "low"
    assert (
        decision_thinking_budget(
            nem, "decision.typed", requested_effort=None, effective_effort="low", stack_active=True
        )
        == 128
    )
    p_off = nem._build_params(
        "s",
        "u",
        max_tokens=128,
        temperature=0.0,
        response_format=None,
        thinking_enabled=False,
        reasoning_effort="none",
    )
    assert p_off["extra_body"]["chat_template_kwargs"] == {"enable_thinking": False}
    p_low = nem._build_params(
        "s",
        "u",
        max_tokens=128,
        temperature=0.0,
        response_format=None,
        thinking_enabled=True,
        reasoning_effort="low",
    )
    assert p_low["extra_body"]["chat_template_kwargs"] == {"enable_thinking": True, "medium_effort": True}
    p_high = nem._build_params(
        "s",
        "u",
        max_tokens=128,
        temperature=0.0,
        response_format=None,
        thinking_enabled=True,
        reasoning_effort="high",
    )
    assert p_high["extra_body"]["chat_template_kwargs"] == {"enable_thinking": True}

    # Base local Gemma 4 stays unthinking; fine-tuned coach-* LoRA uses bounded cap_low + enable_thinking.
    gem_base = ProxyBackend(
        model="gemma-4-26b-base-eval", api_key="sk-test", base_url="http://127.0.0.1:4000/v1"
    )
    assert effort_for_backend(gem_base, "decision.typed", "high") == "none"
    p_gem = gem_base._build_params(
        "s",
        "u",
        max_tokens=128,
        temperature=0.0,
        response_format=None,
        thinking_enabled=False,
        reasoning_effort="none",
    )
    assert p_gem["extra_body"]["chat_template_kwargs"] == {"enable_thinking": False}

    lora = ProxyBackend(model="coach-champion", api_key="sk-test", base_url="http://127.0.0.1:4000/v1")
    assert effort_for_backend(lora, "decision.typed", None, stack_active=True) == "low"
    p_lora = lora._build_params(
        "s",
        "u",
        max_tokens=128,
        temperature=0.0,
        response_format=None,
        thinking_enabled=True,
        reasoning_effort="low",
    )
    assert p_lora["extra_body"]["chat_template_kwargs"] == {"enable_thinking": True}


def test_dual_model_tactical_and_strategic_routing(monkeypatch):
    """Dual-model routing sends decision.* to GPU 0 LoRA and background.* to GPU 1 Nemotron."""
    from tests.proxy_fakes import make_backend

    # Control: without ARENAMCP_TACTICAL_MODEL, all calls stay on primary alias.
    monkeypatch.delenv("ARENAMCP_TACTICAL_MODEL", raising=False)
    single = make_backend(model="current")
    single.last_served_model = "nemotron-3.5-super-vl"
    single.last_served_alias = "current"
    single.complete("s", "u", call_class="decision.typed", enable_thinking=False)
    assert single._client.calls[0]["model"] == "current"
    assert single._client.calls[0]["extra_body"]["chat_template_kwargs"] == {"enable_thinking": False}

    # Dual-model enabled: decision.* -> coach-v1-eval (GPU 0 Gemma 4 LoRA), background.* -> current (GPU 1 Nemotron).
    monkeypatch.setenv("ARENAMCP_TACTICAL_MODEL", "coach-v1-eval")
    dual = make_backend(model="current")
    dual.last_served_model = "nemotron-3.5-super-vl"
    dual.last_served_alias = "current"
    dual.complete("s", "u", call_class="decision.typed", enable_thinking=False)
    dual.complete("s", "u", call_class="decision.stack", stack_active=True)
    dual.complete("s", "u", background=True, call_class="background.game_plan", reasoning_effort="low")

    c_typed, c_stack, c_plan = dual._client.calls
    assert c_typed["model"] == "coach-v1-eval"
    assert c_typed["extra_body"]["chat_template_kwargs"] == {"enable_thinking": False}
    assert c_stack["model"] == "coach-v1-eval"
    assert c_stack["extra_body"]["chat_template_kwargs"] == {"enable_thinking": True}
    assert c_plan["model"] == "current"
    assert c_plan["extra_body"]["chat_template_kwargs"] == {"enable_thinking": True, "medium_effort": True}
