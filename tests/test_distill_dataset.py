"""Unit tests and opposite controls for Stage 3B distillation, LoRA configs, and 100x serving stack."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_module(name: str, rel_path: str):
    path = REPO_ROOT / rel_path
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


distill = _load_module("distill_dataset_mod", "tools/flywheel/distill_dataset.py")
lora_cfg = _load_module("lora_train_config_mod", "tools/flywheel/lora_train_config.py")
bench = _load_module("benchmark_concurrency_mod", "gateway/vllm-dp2-small-model/benchmark_concurrency.py")


# ---------------------------------------------------------------------------
# Realistic Synthetic MTGA Decision Fixtures (No Simulator Dependency)
# ---------------------------------------------------------------------------


def _sample_snapshot(
    *,
    fmt: str = "Brawl",
    turn: int = 4,
    step: str = "Step_Main1",
    with_stack: bool = False,
    with_aura: bool = False,
    extra_pii: bool = False,
) -> dict[str, Any]:
    battlefield: list[dict[str, Any]] = [
        {
            "instance_id": 201,
            "grp_id": 10001,
            "name": "Llanowar Elves",
            "type_line": "Creature — Elf Druid",
            "card_types": ["CardType_Creature"],
            "oracle_text": "{T}: Add {G}.",
            "power": 1,
            "toughness": 1,
            "controller_seat_id": 1,
            "owner_seat_id": 1,
            "is_tapped": False,
        },
        {
            "instance_id": 287,
            "grp_id": 10002,
            "name": "Slickshot Show-Off",
            "type_line": "Creature — Bird Wizard",
            "card_types": ["CardType_Creature"],
            "oracle_text": "Flying, haste. Whenever you cast a noncreature spell, +2/+0.",
            "power": 5,
            "toughness": 2,
            "controller_seat_id": 1,
            "owner_seat_id": 1,
            "is_tapped": False,
        },
        {
            "instance_id": 310,
            "grp_id": 10003,
            "name": "Sheoldred, the Apocalypse",
            "type_line": "Legendary Creature — Phyrexian Praetor",
            "card_types": ["CardType_Creature"],
            "oracle_text": "Deathtouch. Whenever you draw a card, you gain 2 life.",
            "power": 4,
            "toughness": 5,
            "controller_seat_id": 2,
            "owner_seat_id": 2,
            "is_tapped": False,
        },
    ]
    if with_aura:
        battlefield.append(
            {
                "instance_id": 311,
                "grp_id": 10009,
                "name": "Swiftfoot Boots",
                "type_line": "Artifact — Equipment",
                "card_types": ["CardType_Artifact"],
                "oracle_text": "Equipped creature has hexproof and haste. Equip {1}.",
                "controller_seat_id": 1,
                "owner_seat_id": 1,
                "is_tapped": False,
            }
        )

    hand = [
        {
            "instance_id": 401,
            "grp_id": 20001,
            "name": "Swords to Plowshares",
            "type_line": "Instant",
            "card_types": ["CardType_Instant"],
            "mana_cost": "{W}",
            "cmc": 1,
            "oracle_text": "Exile target creature. Its controller gains life equal to its power.",
            "controller_seat_id": 1,
            "owner_seat_id": 1,
        },
        {
            "instance_id": 402,
            "grp_id": 20002,
            "name": "Counterspell",
            "type_line": "Instant",
            "card_types": ["CardType_Instant"],
            "mana_cost": "{U}{U}",
            "cmc": 2,
            "oracle_text": "Counter target spell.",
            "controller_seat_id": 1,
            "owner_seat_id": 1,
        },
        {
            "instance_id": 403,
            "grp_id": 20003,
            "name": "Cultivate",
            "type_line": "Sorcery",
            "card_types": ["CardType_Sorcery"],
            "mana_cost": "{2}{G}",
            "cmc": 3,
            "oracle_text": "Search your library for up to two basic land cards.",
            "controller_seat_id": 1,
            "owner_seat_id": 1,
        },
    ]

    stack = (
        [
            {
                "instance_id": 501,
                "grp_id": 30001,
                "name": "Fatal Push",
                "type_line": "Instant",
                "card_types": ["CardType_Instant"],
                "oracle_text": "Destroy target creature if it has mana value 2 or less.",
                "controller_seat_id": 2,
                "owner_seat_id": 2,
            }
        ]
        if with_stack
        else []
    )

    players: list[dict[str, Any]] = [
        {"seat_id": 1, "life": 20, "mana_pool": {}},
        {"seat_id": 2, "life": 18, "mana_pool": {}},
    ]
    if extra_pii:
        players[0]["name"] = "SecretUser#98765"
        players[1]["name"] = "OpponentHandle#12345"

    state: dict[str, Any] = {
        "format_name": fmt,
        "local_seat_id": 1,
        "opponent_seat_id": 2,
        "turn": {"turn_number": turn, "active_player": 1, "step": step, "phase": "Phase_Main1"},
        "players": players,
        "battlefield": battlefield,
        "hand": hand,
        "graveyard": [],
        "stack": stack,
        "exile": [],
        "command": [],
        "hand_count": len(hand),
    }
    if extra_pii:
        state["account_id"] = "ACCT-SUPER-SECRET-999"
        state["email"] = "customer.private@example.com"
        state["player_name"] = "SecretUser#98765"
    return {"version": 1, "state": state}


def _sample_actions_decision() -> dict[str, Any]:
    return {
        "request_type": "ActionsAvailable",
        "min_select": 1,
        "max_select": 1,
        "can_pass": True,
        "can_cancel": False,
        "options": [
            {
                "option_id": "idx:0",
                "label": "Cast Swords to Plowshares [OK]",
                "payable": True,
                "meta": {
                    "actionType": "ActionType_Cast",
                    "instanceId": 401,
                    "grpId": 20001,
                    "source_oracle_text": "Exile target creature.",
                },
            },
            {
                "option_id": "idx:1",
                "label": "Cast Cultivate [OK]",
                "payable": True,
                "meta": {
                    "actionType": "ActionType_Cast",
                    "instanceId": 403,
                    "grpId": 20003,
                    "source_oracle_text": "Search your library for up to two basic land cards.",
                },
            },
            {
                "option_id": "pass",
                "label": "Pass priority",
                "payable": True,
                "meta": {"actionType": "ActionType_Pass"},
            },
        ],
    }


def _sample_target_decision() -> dict[str, Any]:
    return {
        "request_type": "SelectTargets",
        "source_label": "Burst Lightning (deals 2 damage to any target)",
        "min_select": 1,
        "max_select": 1,
        "can_pass": False,
        "can_cancel": False,
        "options": [
            {
                "option_id": "tgt:310",
                "label": "Sheoldred, the Apocalypse (Opponent, 4/5)",
                "payable": True,
                "meta": {
                    "controller_seat_id": 2,
                    "source_oracle_text": "Burst Lightning deals 2 damage to any target.",
                },
            },
            {
                "option_id": "tgt:287",
                "label": "Slickshot Show-Off (Yours, 5/2)",
                "payable": True,
                "meta": {
                    "controller_seat_id": 1,
                    "arena_marks": "bad target for you",
                    "source_oracle_text": "Burst Lightning deals 2 damage to any target.",
                },
            },
        ],
    }


def _make_case(
    *,
    case_id: str,
    match_id: str,
    fmt: str = "Brawl",
    fallback: bool = False,
    source: str = "match_bundle",
    decision: dict[str, Any] | None = None,
    snapshot: dict[str, Any] | None = None,
    candidates: list[dict[str, Any]] | None = None,
    pre_rendered: dict[str, str] | None = None,
) -> dict[str, Any]:
    dec = decision if decision is not None else _sample_actions_decision()
    snap = snapshot if snapshot is not None else _sample_snapshot(fmt=fmt)
    cands = (
        candidates
        if candidates is not None
        else [
            {
                "model_id": "glm-5.3-flash-high",
                "reasoning_effort": "high",
                "quantization": "fp8",
                "option_ids": ["idx:0"],
                "reasoning": "Exile Sheoldred before opponent gains draw value.",
                "thinking": "Opponent controls Sheoldred 4/5 which drains us on every draw. Swords to Plowshares exiles it cleanly for 1 white mana.",
                "score": 1.0,
                "label": "optimal",
            },
            {
                "model_id": "gemma-4-26b-zero-shot",
                "reasoning_effort": "none",
                "quantization": "fp8",
                "option_ids": ["pass"],
                "reasoning": "Hold mana for later.",
                "score": 0.1,
                "label": "blunder",
            },
        ]
    )
    case: dict[str, Any] = {
        "case_id": case_id,
        "match_id": match_id,
        "format": fmt,
        "source": source,
        "fallback": fallback,
        "decision": dec,
        "snapshot": snap,
        "candidates": cands,
    }
    if pre_rendered is not None:
        case["rendered_prompt"] = pre_rendered
    return case


# ---------------------------------------------------------------------------
# 1. Byte-Identical ActionPlanner Prompt Contract Tests
# ---------------------------------------------------------------------------


def test_production_prompt_renders_through_real_action_planner():
    from arenamcp.action_planner import ActionPlanner
    from arenamcp.match_context import STRATEGIC_POLICY_CORE

    dec = _sample_actions_decision()
    snap = _sample_snapshot()
    r1 = distill.render_production_prompt(dec, snap)
    r2 = distill.render_production_prompt(dec, snap)

    assert not r1.code_settled
    assert r1.renderer == "ActionPlanner.plan_decision_options"
    # E2/E3 prefix-cache layout: STRATEGIC_POLICY_CORE leads system_prompt;
    # _DECISION_OUTPUT_FORMAT is embedded cleanly in the prompt pair.
    assert r1.system_prompt.startswith(STRATEGIC_POLICY_CORE[:120])
    assert ActionPlanner._DECISION_OUTPUT_FORMAT in (r1.system_prompt + "\n" + r1.user_message)
    assert distill.verify_prompt_matches_production(r1.system_prompt, r1.user_message)
    assert "PENDING DECISION: ActionsAvailable" in r1.user_message
    assert "Swords to Plowshares" in r1.user_message
    assert r1.prompt_sha256 == r2.prompt_sha256


def test_non_production_hand_rolled_prompt_is_rejected():
    bad_case = _make_case(
        case_id="c-bad-prompt",
        match_id="m-1",
        pre_rendered={
            "system_prompt": "Hey model, play magic pls.",
            "user_message": "Hand: bolt. Pick one.",
        },
    )
    with pytest.raises(distill.PromptContractError):
        distill.build_distillation_datasets([bad_case])


# ---------------------------------------------------------------------------
# 2. Fallback > 10% Gate & Simulator Rejection (Anti-MageZero)
# ---------------------------------------------------------------------------


def test_batch_fallback_rate_above_10_percent_aborts_fail_closed():
    cases = [
        _make_case(case_id=f"c-{i}", match_id=f"m-{i}", fallback=(i < 2))
        for i in range(10)  # 2/10 = 20% > 10%
    ]
    with pytest.raises(distill.FallbackRateExceededError):
        distill.build_distillation_datasets(cases)


def test_per_match_fallback_over_10_percent_dropped_while_clean_matches_kept():
    # Batch fallback = 1/12 (8.3% <= 10%), but match-bad has 1/2 = 50% fallback -> dropped wholesale!
    cases = [
        _make_case(case_id="bad-1", match_id="match-bad", fallback=True),
        _make_case(case_id="bad-2", match_id="match-bad", fallback=False),
        *[_make_case(case_id=f"ok-{i}", match_id=f"match-ok-{i}", fallback=False) for i in range(10)],
    ]
    result = distill.build_distillation_datasets(cases)
    all_sft = result.sft_splits["train"] + result.sft_splits["val"] + result.sft_splits["test"]
    emitted_ids = {row["meta"]["case_id"] for row in all_sft}
    assert "bad-1" not in emitted_ids
    assert "bad-2" not in emitted_ids
    assert len(emitted_ids) == 10
    assert result.report["rejected_reasons"]["match_fallback_rate_exceeded"] == 2


@pytest.mark.parametrize("sim_source", ["magezero", "forge", "forge_shim", "synthetic_selfplay"])
def test_simulator_sources_are_hard_rejected(sim_source: str):
    case = _make_case(case_id="sim-1", match_id="m-sim", source=sim_source)
    with pytest.raises(distill.SimulatorDataRejectedError):
        distill.build_distillation_datasets([case])


# ---------------------------------------------------------------------------
# 3. Non-Decisions (<2 options), Reflex Skew Caps, and All-In Reflex Guard
# ---------------------------------------------------------------------------


def test_fewer_than_two_payable_options_are_filtered_out():
    single_opt_dec = {
        "request_type": "ActionsAvailable",
        "min_select": 1,
        "max_select": 1,
        "can_pass": True,
        "options": [{"option_id": "pass", "label": "Pass", "payable": True}],
    }
    one_payable_dec = {
        "request_type": "ActionsAvailable",
        "min_select": 1,
        "max_select": 1,
        "can_pass": True,
        "options": [
            {"option_id": "idx:0", "label": "Cast Emrakul [NEED:10]", "payable": False},
            {"option_id": "pass", "label": "Pass", "payable": True},
        ],
    }
    cases = [
        _make_case(case_id="one-opt", match_id="m-1", decision=single_opt_dec),
        _make_case(case_id="one-payable", match_id="m-2", decision=one_payable_dec),
        _make_case(case_id="two-payable", match_id="m-3"),
    ]
    res = distill.build_distillation_datasets(cases)
    all_sft = res.sft_splits["train"] + res.sft_splits["val"] + res.sft_splits["test"]
    assert [r["meta"]["case_id"] for r in all_sft] == ["two-payable"]
    assert res.report["rejected_reasons"]["fewer_than_two_options"] == 2


def test_pass_reflex_and_land_drop_skew_are_capped():
    # Build 20 PASS-optimal cases + 4 CAST-optimal cases (83% pass raw -> must cap to <= 35%!).
    cases: list[dict[str, Any]] = []
    for i in range(20):
        cases.append(
            _make_case(
                case_id=f"pass-{i:02d}",
                match_id=f"mp-{i}",
                candidates=[
                    {
                        "model_id": "glm-5.3-flash-high",
                        "option_ids": ["pass"],
                        "reasoning": "Hold up instant interaction.",
                        "score": 1.0,
                    }
                ],
            )
        )
    for i in range(4):
        cases.append(_make_case(case_id=f"cast-{i:02d}", match_id=f"mc-{i}"))

    res = distill.build_distillation_datasets(cases)
    all_sft = res.sft_splits["train"] + res.sft_splits["val"] + res.sft_splits["test"]
    pass_count = sum(1 for r in all_sft if r["meta"]["action_kind"] == "PASS")
    cast_count = sum(1 for r in all_sft if r["meta"]["action_kind"] == "CAST_SPELL")
    assert cast_count == 4
    assert pass_count / len(all_sft) <= distill.DEFAULT_MAX_PASS_SHARE + 1e-6
    assert res.report["skew_trimmed"]["pass_trimmed"] > 0


def test_hardcoded_always_all_in_attack_batch_aborts():
    attack_dec = {
        "request_type": "DeclareAttackers",
        "min_select": 0,
        "max_select": 2,
        "options": [
            {"option_id": "atk:201", "label": "Attack with Llanowar Elves", "payable": True},
            {"option_id": "atk:287", "label": "Attack with Slickshot Show-Off", "payable": True},
        ],
    }
    cases = [
        _make_case(
            case_id=f"atk-{i}",
            match_id=f"ma-{i}",
            decision=attack_dec,
            candidates=[
                {
                    "model_id": "bad-shim",
                    "option_ids": ["atk:201", "atk:287"],
                    "reasoning": "Attack with everything.",
                    "score": 1.0,
                }
            ],
        )
        for i in range(10)
    ]
    with pytest.raises(distill.HardcodedReflexDetectedError):
        distill.build_distillation_datasets(cases)


# ---------------------------------------------------------------------------
# 4. Symbolic Verification (Legality, Non-Self-Harm, Board Consistency, Opposite Control)
# ---------------------------------------------------------------------------


def test_symbolic_verifier_catches_self_harm_and_allows_opposite_control():
    dec = _sample_target_decision()
    snap = _sample_snapshot()

    # Exact Slickshot + Burst Lightning failure mode from thinking-experiment-2026-11-03.md!
    self_harm_cand = {
        "model_id": "dsv41-none",
        "option_ids": ["tgt:287"],
        "reasoning": "Targeting our own Slickshot pumps it to 7/2 so it survives Shock.",
    }
    ver_bad = distill.verify_candidate_rollout(dec, snap, self_harm_cand)
    assert not ver_bad.is_valid
    assert ver_bad.failure_kind == "self_harm"

    # Opposite control: aiming Burst Lightning at opponent Sheoldred passes cleanly.
    good_cand = {
        "model_id": "glm-5.3-flash-high",
        "option_ids": ["tgt:310"],
        "reasoning": "Deal 2 damage to opposing Sheoldred.",
    }
    ver_good = distill.verify_candidate_rollout(dec, snap, good_cand)
    assert ver_good.is_valid
    assert ver_good.failure_kind == "none"

    # Illegal option ID rejected.
    illegal_cand = {"model_id": "bad", "option_ids": ["tgt:9999"], "reasoning": "Hallucinated target."}
    ver_ill = distill.verify_candidate_rollout(dec, snap, illegal_cand)
    assert not ver_ill.is_valid
    assert ver_ill.failure_kind == "illegal"


def test_symbolic_verifier_catches_x_tutor_cmc_violation_and_unclosed_think():
    snap = _sample_snapshot()
    snap["state"]["decision_context"] = {"x_value": 4, "max_cmc": 4}
    tutor_dec = {
        "request_type": "Search",
        "min_select": 1,
        "max_select": 1,
        "options": [
            {"option_id": "lib:1", "label": "Questing Beast", "payable": True, "meta": {"cmc": 4}},
            {"option_id": "lib:2", "label": "Vorinclex", "payable": True, "meta": {"cmc": 6}},
        ],
    }
    bad_cmc = {"model_id": "m", "option_ids": ["lib:2"], "reasoning": "Fetch Vorinclex for X=4."}
    assert distill.verify_candidate_rollout(tutor_dec, snap, bad_cmc).failure_kind == "board_contradiction"

    ok_cmc = {"model_id": "m", "option_ids": ["lib:1"], "reasoning": "Fetch CMC 4 creature for X=4."}
    assert distill.verify_candidate_rollout(tutor_dec, snap, ok_cmc).is_valid

    unclosed = {
        "model_id": "m",
        "option_ids": ["lib:1"],
        "reasoning": "Fetch Questing Beast.",
        "raw_response": "<think>Let me analyze the entire deck...",
    }
    assert distill.verify_candidate_rollout(tutor_dec, snap, unclosed).failure_kind == "format_error"


# ---------------------------------------------------------------------------
# 5. Fast-Thinking Compression (<= 256 tokens + Strict JSON)
# ---------------------------------------------------------------------------


def test_fast_thinking_compression_caps_at_256_tokens_and_emits_strict_json():
    # Simulate Gemma 4's observed rambling reasoning trace (>1,000 tokens).
    rambling = " ".join(
        [
            "First we evaluate the opponent's mana and life total carefully.",
            *(
                f"Branch {i}: if we tap Forest and cast Cultivate we ramp by one land but Sheoldred stays alive."
                for i in range(60)
            ),
            "Therefore exiling Sheoldred with Swords to Plowshares is strictly optimal.",
        ]
    )
    assert distill.estimate_token_count(rambling) > 600

    compressed, tok_count = distill.compress_reasoning_trace(rambling, max_reasoning_tokens=256)
    assert 0 < tok_count <= 256
    assert "Swords to Plowshares" in compressed

    case = _make_case(
        case_id="fast-think-1",
        match_id="m-ft-1",
        candidates=[
            {
                "model_id": "glm-5.3-flash-high",
                "option_ids": ["idx:0"],
                "reasoning": "Exile Sheoldred immediately.",
                "thinking": rambling,
                "score": 1.0,
            }
        ],
    )
    res = distill.build_distillation_datasets([case])
    all_sft = res.sft_splits["train"] + res.sft_splits["val"] + res.sft_splits["test"]
    assert len(all_sft) == 1
    row = all_sft[0]
    assert row["meta"]["reasoning_tokens"] <= 256
    parsed = json.loads(row["strict_json"])
    assert parsed == {"option_ids": ["idx:0"], "reasoning": "Exile Sheoldred immediately."}


# ---------------------------------------------------------------------------
# 6. Same-State DPO Integrity vs. Cross-Game DPO Rejection
# ---------------------------------------------------------------------------


def test_same_state_dpo_integrity_and_cross_game_dpo_hard_rejection():
    dec = _sample_target_decision()
    snap = _sample_snapshot()
    case = _make_case(
        case_id="dpo-same-1",
        match_id="m-dpo-1",
        decision=dec,
        snapshot=snap,
        candidates=[
            {
                "model_id": "glm-5.3-flash-high",
                "option_ids": ["tgt:310"],
                "reasoning": "Target opposing Sheoldred.",
                "score": 1.0,
            },
            {
                "model_id": "dsv41-none",
                "option_ids": ["tgt:287"],
                "reasoning": "Target our Slickshot to pump it so it survives Shock.",
                "score": 0.9,  # Even with high nominal score, symbolic verifier forces negative score!
            },
        ],
    )
    res = distill.build_distillation_datasets([case])
    all_dpo = res.dpo_splits["train"] + res.dpo_splits["val"] + res.dpo_splits["test"]
    assert len(all_dpo) == 1
    pair = all_dpo[0]
    assert pair["meta"]["same_state_verified"] is True
    assert pair["meta"]["chosen_option_ids"] == ["tgt:310"]
    assert pair["meta"]["rejected_option_ids"] == ["tgt:287"]
    assert pair["meta"]["rejected_failure_kind"] == "self_harm"

    # Hard opposite control: attempting cross-game DPO pair MUST raise CrossGameDPOError!
    prompt = [{"role": "system", "content": "sys"}, {"role": "user", "content": "usr"}]
    chosen_game_a = {
        "case_id": "game-A-turn-3",
        "match_id_hash": "hashA",
        "state_sha256": "stateA",
        "prompt_sha256": "promptA",
        "option_ids": ["idx:0"],
        "reasoning": "Won game A.",
        "verified": True,
        "score": 1.0,
    }
    rejected_game_b = {
        "case_id": "game-B-turn-5",
        "match_id_hash": "hashB",
        "state_sha256": "stateB",
        "prompt_sha256": "promptB",
        "option_ids": ["pass"],
        "reasoning": "Lost game B.",
        "verified": False,
        "score": -1.0,
    }
    with pytest.raises(distill.CrossGameDPOError):
        distill.build_same_state_dpo_pair(
            prompt_messages=prompt,
            chosen_record=chosen_game_a,
            rejected_record=rejected_game_b,
        )


# ---------------------------------------------------------------------------
# 7. Strict Train/Val/Test Match-ID Isolation, Held-Out Exclusion, & PII Fail-Closed Gate
# ---------------------------------------------------------------------------


def test_match_id_split_isolation_and_held_out_benchmark_exclusion():
    cases = []
    # 30 matches, 2 decisions per match -> every pair of decisions from a match must land in SAME split.
    for m in range(30):
        for turn_i in range(2):
            cases.append(
                _make_case(
                    case_id=f"m{m:02d}-d{turn_i}",
                    match_id=f"match-uuid-{m:02d}",
                )
            )
    cfg = distill.DistillConfig(
        held_out_case_ids=frozenset({"m00-d0"}),
        held_out_match_ids=frozenset({"match-uuid-01"}),
    )
    res = distill.build_distillation_datasets(cases, config=cfg)

    split_matches = {
        name: {row["meta"]["match_id_hash"] for row in rows} for name, rows in res.sft_splits.items()
    }
    # Pairwise disjointness across all splits.
    assert split_matches["train"].isdisjoint(split_matches["val"])
    assert split_matches["train"].isdisjoint(split_matches["test"])
    assert split_matches["val"].isdisjoint(split_matches["test"])
    assert len(split_matches["train"]) > 0
    assert len(split_matches["val"]) + len(split_matches["test"]) > 0

    all_case_ids = {row["meta"]["case_id"] for rows in res.sft_splits.values() for row in rows}
    assert "m00-d0" not in all_case_ids
    assert "m01-d0" not in all_case_ids
    assert "m01-d1" not in all_case_ids


def test_pii_redaction_and_fail_closed_secret_scanner():
    # Source case packed with PII fields is scrubbed cleanly before output.
    pii_snap = _sample_snapshot(extra_pii=True)
    case = _make_case(case_id="pii-clean-1", match_id="raw-match-secret-777", snapshot=pii_snap)
    res = distill.build_distillation_datasets([case])
    all_sft = res.sft_splits["train"] + res.sft_splits["val"] + res.sft_splits["test"]
    assert len(all_sft) == 1
    dumped = json.dumps(all_sft[0])
    assert "SecretUser#98765" not in dumped
    assert "ACCT-SUPER-SECRET-999" not in dumped
    assert "customer.private@example.com" not in dumped
    assert "raw-match-secret-777" not in dumped

    # Fail-closed opposite controls: leaked secrets/emails/handles/paths MUST raise PIILeakDetectedError!
    leaks = [
        {"messages": [{"role": "user", "content": "Contact me at player@domain.com"}]},
        {"messages": [{"role": "user", "content": "Key is sk-or-v1-1234567890abcdef1234567890"}]},
        {"messages": [{"role": "user", "content": "Playing against SpikePro#48291"}]},
        {"messages": [{"role": "user", "content": "Log file /Users/alice/private/log.txt"}]},
        {"meta": {"account_id": "abc123456"}},
    ]
    for leaky in leaks:
        with pytest.raises(distill.PIILeakDetectedError):
            distill.assert_no_pii_or_secrets(leaky)


def test_format_filtering_and_functional_role_classification():
    snap = _sample_snapshot(fmt="Brawl", with_stack=True, with_aura=True)
    roles = distill.classify_functional_roles(_sample_actions_decision(), snap["state"])
    assert "STACK" in roles
    assert "REMOVAL" in roles
    assert "COUNTER" in roles
    assert "AURA" in roles

    # Out-of-distribution Marvel Commander format is rejected when enforce_mtga_formats=True.
    ood_case = _make_case(case_id="ood-1", match_id="m-ood", fmt="Commander_Marvel_4xSolRing")
    res = distill.build_distillation_datasets([ood_case])
    assert sum(res.report["sft_counts"].values()) == 0
    assert res.report["rejected_reasons"]["disallowed_format:Commander_Marvel_4xSolRing"] == 1


# ---------------------------------------------------------------------------
# 8. Blackwell LoRA Training Config & Quantization-Consistency Tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("model_key", ["gemma-4-26b-a4b", "qwen3.6-35b-a3b", "gemma-4-31b"])
@pytest.mark.parametrize("framework", ["trl", "axolotl", "unsloth"])
def test_blackwell_lora_manifest_generation_and_vram_fits(model_key: str, framework: str):
    precision = "qlora_nf4" if model_key == "qwen3.6-35b-a3b" else "bf16"
    manifest = lora_cfg.build_training_manifest(
        model_key,
        stage="sft",
        framework=framework,
        precision=precision,
        serving_quant="fp8",
        num_gpus=1,
    )
    assert manifest["hardware"]["compute_arch"] == "sm_120"
    assert manifest["hardware"]["split_mode_safe"] is True
    assert manifest["hardware"]["cuda_visible_devices"] == "1"
    assert manifest["vram_budget"]["fits_in_vram"] is True
    assert manifest["quantization_consistency"]["consistent"] is True
    assert manifest["eval_hooks"]["promotion_gates"]["b3_min_acceptable_rate"] == 0.95
    assert manifest["eval_hooks"]["promotion_gates"]["b3_v2_max_blunder_rate"] == 0.12
    assert "decision_benchmark.py" in manifest["eval_hooks"]["commands"]["b3_eval"]
    assert "decision_benchmark.py" in manifest["eval_hooks"]["commands"]["b3_v2_eval"]


def test_gemma4_26b_dpo_uses_peft_zero_extra_ref_vram():
    manifest = lora_cfg.build_training_manifest(
        "gemma-4-26b-a4b",
        stage="dpo",
        framework="trl",
        precision="bf16",
        serving_quant="fp8",
        num_gpus=1,
    )
    assert manifest["vram_budget"]["reference_model_gb"] == 0.0
    assert manifest["vram_budget"]["fits_in_vram"] is True
    assert manifest["anti_magezero_contract"]["require_same_state_verified"] is True


def test_vram_overflow_and_quantization_inconsistency_fail_closed():
    # Overflowing 96GB single GPU must raise VRAMBudgetExceededError.
    with pytest.raises(lora_cfg.VRAMBudgetExceededError):
        lora_cfg.build_training_manifest(
            "qwen3.6-35b-a3b",
            stage="dpo",
            precision="bf16",
            max_seq_len=16384,
            micro_batch_size=4,
            num_gpus=1,
        )

    # Addendum 6 §N: Ollama GGUF tag rejected.
    with pytest.raises(lora_cfg.QuantizationConsistencyError):
        lora_cfg.check_quantization_consistency(
            hf_model_id="gemma4:31b",
            stage="sft",
            train_precision="bf16",
            baseline_eval_quant="fp8",
            candidate_eval_quant="fp8",
        )

    # Addendum 6 §N: Mismatched baseline vs candidate quantization rejected.
    with pytest.raises(lora_cfg.QuantizationConsistencyError):
        lora_cfg.check_quantization_consistency(
            hf_model_id="google/gemma-4-26b-a4b-it",
            stage="sft",
            train_precision="bf16",
            baseline_eval_quant="gguf",
            candidate_eval_quant="fp8",
        )

    # Rank > vLLM max_lora_rank rejected.
    with pytest.raises(lora_cfg.QuantizationConsistencyError):
        lora_cfg.check_quantization_consistency(
            hf_model_id="google/gemma-4-26b-a4b-it",
            stage="sft",
            train_precision="bf16",
            baseline_eval_quant="fp8",
            candidate_eval_quant="fp8",
            lora_rank=128,
            vllm_max_lora_rank=64,
        )

    # GRPO off-policy rollout quant mismatch rejected.
    with pytest.raises(lora_cfg.QuantizationConsistencyError):
        lora_cfg.check_quantization_consistency(
            hf_model_id="google/gemma-4-26b-a4b-it",
            stage="grpo",
            train_precision="bf16",
            baseline_eval_quant="fp8",
            candidate_eval_quant="fp8",
            rollout_quant="nvfp4",
        )


# ---------------------------------------------------------------------------
# 9. DP=2 vLLM Compose, LiteLLM Canary YAML, & Concurrency Load-Tester Tests
# ---------------------------------------------------------------------------


def test_dp2_docker_compose_and_litellm_canary_configs_are_valid():
    compose_path = REPO_ROOT / "gateway/vllm-dp2-small-model/docker-compose.yml"
    compose = yaml.safe_load(compose_path.read_text(encoding="utf-8"))
    services = compose["services"]
    assert {"vllm-gemma4-gpu0", "vllm-gemma4-gpu1", "flywheel-worker-gpu1"}.issubset(services.keys())

    # GPU 0 runs in both dp2 and split profiles; GPU 1 serving in dp2; worker in split.
    assert set(services["vllm-gemma4-gpu0"]["profiles"]) == {"dp2", "split"}
    assert set(services["vllm-gemma4-gpu1"]["profiles"]) == {"dp2"}
    assert set(services["flywheel-worker-gpu1"]["profiles"]) == {"split"}

    cmd = services["vllm-gemma4-gpu0"]["command"]
    assert "--enable-prefix-caching" in cmd
    assert "--enable-lora" in cmd
    assert cmd[cmd.index("--max-loras") + 1] == "4"
    assert cmd[cmd.index("--max-lora-rank") + 1] == "64"
    assert "--max-num-seqs" in cmd
    assert "128" in cmd[cmd.index("--max-num-seqs") + 1]

    litellm_path = REPO_ROOT / "gateway/vllm-dp2-small-model/litellm_canary_example.yaml"
    litellm = yaml.safe_load(litellm_path.read_text(encoding="utf-8"))
    models = litellm["model_list"]
    current_entries = [m for m in models if m["model_name"] == "current"]
    assert len(current_entries) == 4  # champion gpu0/gpu1 + canary gpu0/gpu1
    champ_weight = sum(
        m["litellm_params"]["weight"]
        for m in current_entries
        if "coach-champion" in m["litellm_params"]["model"]
    )
    canary_weight = sum(
        m["litellm_params"]["weight"]
        for m in current_entries
        if "coach-canary" in m["litellm_params"]["model"]
    )
    assert champ_weight == 90
    assert canary_weight == 10

    # Strict isolation: auxiliary tenants never grant mtga-customer access.
    by_name = {m["model_name"]: m for m in models if m["model_name"] != "current"}
    assert "mtga-customer" not in by_name["aux-coding-tenant"]["model_info"]["access_groups"]
    assert "mtga-customer" not in by_name["aux-service-tenant"]["model_info"]["access_groups"]


def test_concurrency_benchmark_dry_run_and_production_safety_guard():
    report = asyncio.run(
        bench.run_benchmark_suite(
            concurrency_levels=[10, 50, 100],
            turns_per_player=3,
            dry_run=True,
            seed=42,
        )
    )
    assert report["mode"] == "dry_run"
    assert report["all_tiers_pass"] is True
    assert len(report["tiers"]) == 3
    tier100 = report["tiers"][2]
    assert tier100["concurrency"] == 100
    assert tier100["total_requests"] == 300
    assert tier100["error_rate"] == 0.0
    assert tier100["ttft_s"]["warm_p50"] < tier100["ttft_s"]["p95"]
    assert tier100["sla_verdict"] == "PASS"

    table = bench.render_table(report)
    assert "100" in table and "PASS" in table

    # Opposite control 1: GLM-sized bottleneck (capacity=8) MUST fail SLA at 100 concurrent players!
    glm_bottleneck = asyncio.run(
        bench.run_benchmark_suite(
            concurrency_levels=[100],
            turns_per_player=2,
            dry_run=True,
            simulated_capacity=8,
            seed=42,
        )
    )
    assert glm_bottleneck["all_tiers_pass"] is False
    assert glm_bottleneck["tiers"][0]["sla_verdict"] == "FAIL"

    # Opposite control 2: Refuses live production gateway URL unless explicitly opted in.
    with pytest.raises(ValueError, match="allow-production"):
        asyncio.run(
            bench.run_benchmark_suite(
                concurrency_levels=[10],
                base_url="https://api.mtgacoach.com/v1",
                dry_run=False,
                allow_production=False,
            )
        )


def test_harvester_schema_aliases_accepted_end_to_end():
    """P1-2: Harvester output keys (match_group, pending_decision, state_snapshot, format_name) work directly."""
    base_case = _make_case(case_id="harv-e2e-1", match_id="grp-match-42")
    harvester_case = {
        "case_id": base_case["case_id"],
        "match_group": base_case["match_id"],
        "pending_decision": base_case["decision"],
        "state_snapshot": base_case["snapshot"],
        "format_name": base_case["format"],
        "source": base_case["source"],
        "candidates": base_case["candidates"],
    }
    res = distill.build_distillation_datasets([harvester_case])
    assert sum(res.report["sft_counts"].values()) == 1
    assert not res.report["rejected_reasons"]
