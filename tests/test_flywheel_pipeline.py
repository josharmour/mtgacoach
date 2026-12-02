"""Comprehensive unit & integration tests for the MTGA Coach Autonomous Flywheel."""

from __future__ import annotations

import datetime
import gzip
import json
from pathlib import Path
from typing import Any

import pytest
from tools.decision_benchmark import load_cases_file, load_labels, score
from tools.flywheel import (
    canary_gate,
    card_facts_daemon,
    empirical_studies,
    harvester,
    hindsight_labeler,
    meta_ranges,
    pipeline,
)
from tools.flywheel._common import assert_no_pii, infer_deck_colors_from_cards, is_mulligan_away


def _write_gz(path: Path, payload: dict[str, Any]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(path, "wt", encoding="utf-8") as fh:
        json.dump(payload, fh)
    return path


def _card(
    iid: int,
    name: str,
    *,
    seat: int = 1,
    type_line: str = "Creature — Human",
    card_types: list[str] | None = None,
    mana_cost: str = "{1}{R}",
    oracle_text: str = "",
    power: int | None = 2,
    toughness: int | None = 2,
    color_production: list[str] | None = None,
    tapped: bool = False,
) -> dict[str, Any]:
    ct = card_types or (["Land"] if "Land" in type_line else ["Creature"])
    return {
        "instance_id": iid,
        "grp_id": 5000 + iid,
        "name": name,
        "type_line": type_line,
        "card_types": ct,
        "mana_cost": mana_cost,
        "oracle_text": oracle_text,
        "power": power if "Creature" in ct else None,
        "toughness": toughness if "Creature" in ct else None,
        "owner_seat_id": seat,
        "controller_seat_id": seat,
        "is_tapped": tapped,
        "color_production": color_production or [],
        "counters": {},
    }


def _build_realistic_bundle(
    match_id: str,
    *,
    result: str = "loss",
    format_name: str = "Ladder",
    deck_strategy: str = "DECK PLAYBOOK v4: RW aggro tokens",
    deck_cards: list[int] | None = None,
    final_turn: int = 6,
    final_hero_life: int = 0,
    final_opp_life: int = 4,
    on_play: bool = True,
    mulligan_lands: int = 3,
    coach_lines: list[str] | None = None,
    takeover_events: list[dict[str, Any]] | None = None,
    decision_trace: dict[str, Any] | None = None,
    opp_extra_cards: list[dict[str, Any]] | None = None,
    include_pii: bool = False,
) -> dict[str, Any]:
    active_t0 = 1 if on_play else 2
    open_hand = [
        _card(
            10 + i,
            "Mountain",
            seat=1,
            type_line="Basic Land — Mountain",
            card_types=["Land"],
            mana_cost="",
            color_production=["Red"],
        )
        for i in range(mulligan_lands)
    ] + [
        _card(20 + i, "Monastery Swiftspear", seat=1, mana_cost="{R}", power=1, toughness=2)
        for i in range(max(0, 7 - mulligan_lands))
    ]

    opp_bf_t4 = [
        _card(
            201,
            "Plains",
            seat=2,
            type_line="Basic Land — Plains",
            card_types=["Land"],
            mana_cost="",
            color_production=["White"],
        ),
        _card(
            202,
            "Island",
            seat=2,
            type_line="Basic Land — Island",
            card_types=["Land"],
            mana_cost="",
            color_production=["Blue"],
        ),
        _card(203, "Raffine's Informant", seat=2, mana_cost="{1}{W}", power=2, toughness=1),
    ]
    opp_gy_t5 = list(
        opp_extra_cards
        or [
            _card(
                250,
                "No More Lies",
                seat=2,
                type_line="Instant",
                card_types=["Instant"],
                mana_cost="{W}{U}",
                oracle_text="Counter target spell unless its controller pays {3}.",
            ),
            _card(
                251,
                "Sunfall",
                seat=2,
                type_line="Sorcery",
                card_types=["Sorcery"],
                mana_cost="{3}{W}{W}",
                oracle_text="Exile all creatures. Incubate X.",
            ),
        ]
    )

    deck_list = deck_cards or [75553, 75553, 75553, 75553, 87078, 87078, 93940, 93940]

    decs = [
        {
            "turn": 0,
            "timestamp": 1000.0,
            "pending_decision": {
                "request_type": "Mulligan",
                "options": [
                    {"option_id": "keep", "label": "Keep 7"},
                    {"option_id": "mulligan", "label": "Mulligan"},
                ],
            },
            "chosen_options": ["keep"],
            "trace": {},
            "state_snapshot": {
                "version": 1,
                "state": {
                    "format_name": format_name,
                    "local_seat_id": 1,
                    "opponent_seat_id": 2,
                    "deck_cards": deck_list,
                    "turn": {"turn_number": 0, "active_player": active_t0, "phase": "", "step": ""},
                    "players": [
                        {"seat_id": 1, "life_total": 20, "is_local": True, "mulligan_count": 0},
                        {"seat_id": 2, "life_total": 20, "is_local": False, "mulligan_count": 0},
                    ],
                    "battlefield": [],
                    "hand": open_hand,
                    "hand_count": len(open_hand),
                    "graveyard": [],
                    "stack": [],
                    "exile": [],
                    "command": [],
                    "zones": {"opponent_hand_count": 7},
                    "decision_context": {"mulligan_count": 0},
                },
            },
        },
        {
            "turn": 4,
            "timestamp": 1040.0,
            "pending_decision": {
                "request_type": "DeclareAttackers",
                "options": [
                    {"option_id": "attack:101:player:2", "label": "Attack with Swiftspear"},
                    {"option_id": "pass", "label": "No attacks"},
                ],
            },
            "chosen_options": ["attack:101:player:2"],
            "trace": dict(decision_trace or {}),
            "explanation": "Alice (alice@example.com) attacking SecretOpp99 at /Users/alice/replay.json"
            if include_pii
            else "Attack into open mana",
            "state_snapshot": {
                "version": 1,
                "state": {
                    "format_name": format_name,
                    "local_seat_id": 1,
                    "opponent_seat_id": 2,
                    "deck_cards": deck_list,
                    "turn": {
                        "turn_number": 4,
                        "active_player": 1,
                        "phase": "Phase_Combat",
                        "step": "Step_DeclareAttack",
                    },
                    "players": [
                        {"seat_id": 1, "life_total": 11, "is_local": True, "name": "SecretHero88"}
                        if include_pii
                        else {"seat_id": 1, "life_total": 11, "is_local": True},
                        {"seat_id": 2, "life_total": 6, "is_local": False, "name": "SecretOpp99"}
                        if include_pii
                        else {"seat_id": 2, "life_total": 6, "is_local": False},
                    ],
                    "battlefield": [
                        _card(
                            100,
                            "Mountain",
                            seat=1,
                            type_line="Basic Land — Mountain",
                            card_types=["Land"],
                            mana_cost="",
                            color_production=["Red"],
                        ),
                        _card(101, "Monastery Swiftspear", seat=1, mana_cost="{R}", power=2, toughness=2),
                        *opp_bf_t4,
                    ],
                    "hand": [
                        _card(
                            105,
                            "Lightning Strike",
                            seat=1,
                            type_line="Instant",
                            card_types=["Instant"],
                            mana_cost="{1}{R}",
                            oracle_text="Deals 3 damage to any target.",
                        )
                    ],
                    "hand_count": 1,
                    "graveyard": [],
                    "stack": [],
                    "exile": [],
                    "command": [],
                    "zones": {"opponent_hand_count": 3},
                },
            },
        },
        {
            "turn": 5,
            "timestamp": 1070.0,
            "pending_decision": {
                "request_type": "ActionsAvailable",
                "options": [
                    {"option_id": "cast:105", "label": "Cast Lightning Strike"},
                    {"option_id": "pass", "label": "Pass"},
                ],
            },
            "chosen_options": ["pass"],
            "trace": {},
            "state_snapshot": {
                "version": 1,
                "state": {
                    "format_name": format_name,
                    "local_seat_id": 1,
                    "opponent_seat_id": 2,
                    "deck_cards": deck_list,
                    "turn": {"turn_number": 5, "active_player": 1, "phase": "Phase_Main1", "step": ""},
                    "players": [
                        {"seat_id": 1, "life_total": max(1, final_hero_life + 2), "is_local": True},
                        {"seat_id": 2, "life_total": final_opp_life, "is_local": False},
                    ],
                    "battlefield": [*opp_bf_t4],
                    "hand": [],
                    "hand_count": 0,
                    "graveyard": opp_gy_t5,
                    "stack": [],
                    "exile": [],
                    "command": [],
                    "zones": {"opponent_hand_count": 2},
                },
            },
        },
    ]

    bundle: dict[str, Any] = {
        "schema": 1,
        "match_id": match_id,
        "arena_match_id": f"arena-{match_id}",
        "install_id": "inst-secret-99999" if include_pii else "inst-001",
        "started_at": 1764500000.0,
        "result": result,
        "final_state": {
            "format_name": format_name,
            "local_seat_id": 1,
            "opponent_seat_id": 2,
            "deck_cards": deck_list,
            "turn_info": {"turn_number": final_turn},
            "players": [
                {"seat_id": 1, "life_total": final_hero_life, "is_local": True},
                {"seat_id": 2, "life_total": final_opp_life, "is_local": False},
            ],
            "zones": {},
        },
        "packet": {
            "match_id": match_id,
            "result": result,
            "deck_strategy": deck_strategy,
            "opponent_name": "SecretOpp99" if include_pii else "opponent",
            "replay_path": "/Users/alice/.arenamcp/replays/secret.json" if include_pii else "",
            "decisions": decs,
        },
        "coach_log": {"lines": list(coach_lines or [])},
        "bug_reports": [],
    }
    if include_pii:
        bundle["email"] = "alice@example.com"
        bundle["player_name"] = "SecretHero88"
        bundle["license_key"] = "sk-supersecretapikey123456"
    if takeover_events:
        bundle["takeover_events"] = takeover_events
    return bundle


# ---------------------------------------------------------------------------
# Harvester Tests: all 6 triggers, non-trigger control, PII redaction, watermarks
# ---------------------------------------------------------------------------


def test_harvester_all_six_triggers_hindsight_and_pii_redaction(tmp_path: Path) -> None:
    bundle = _build_realistic_bundle(
        "match-all-triggers",
        result="loss",
        final_turn=5,
        final_hero_life=0,
        final_opp_life=3,
        coach_lines=[
            "2026-11-30 10:00:00 | WARNING | Mulligan guard: KEEP (mulligans taken: 0): 3 lands",
            "2026-11-30 10:02:00 | WARNING | GamePlan validation (turn 4): rejected contradicts_board",
            "2026-11-30 10:03:00 | ERROR   | FirstTokenTimeout: no first token within 8.0s",
        ],
        takeover_events=[{"turn": 4, "reason_tag": "human_override_combat", "timestamp": 1040.0}],
        decision_trace={"contradicts_board": True, "model_unavailable": True},
        include_pii=True,
    )
    candidates = harvester.harvest_bundle(bundle)
    assert len(candidates) >= 2

    all_tags = {tag for c in candidates for tag in c["trigger_tags"]}
    assert {
        "outcome_cliff",
        "human_takeover",
        "board_contradiction",
        "infra_fallback",
        "close_combat_loss",
        "mulligan_disagreement",
    }.issubset(all_tags)

    # Check hindsight_next_turns captured opponent cards played on Turn 5 after Turn 4 decision
    t4_cand = next(c for c in candidates if c["turn"] == 4)
    revealed_names = {r["name"] for r in t4_cand["hindsight_next_turns"]["opponent_cards_revealed"]}
    assert "No More Lies" in revealed_names
    assert "Sunfall" in revealed_names
    assert t4_cand["hindsight_next_turns"]["final_match_result"] == "loss"

    # Strict PII assertions
    serialized = json.dumps(candidates)
    for forbidden in (
        "match-all-triggers",
        "SecretHero88",
        "SecretOpp99",
        "alice@example.com",
        "inst-secret-99999",
        "sk-supersecretapikey123456",
        "/Users/alice",
        "replay_path",
        "license_key",
    ):
        assert forbidden not in serialized
    for cand in candidates:
        assert_no_pii(cand)


def test_harvester_clean_win_control_emits_zero_candidates() -> None:
    clean_win = _build_realistic_bundle(
        "match-clean-win",
        result="win",
        final_turn=6,
        final_hero_life=18,
        final_opp_life=0,
        coach_lines=["2026-11-30 10:00:00 | INFO | Normal decision completed"],
    )
    candidates = harvester.harvest_bundle(clean_win)
    assert candidates == []


def test_harvester_reads_ws3_takeover_schema_and_skips_unknown_expirations() -> None:
    """P1-1: Harvester maps WS-3 decision_seq, trigger_reason, and attribution cleanly."""
    # Clean win so ONLY takeover_events could trigger harvesting.
    ws3_events = [
        {
            "timestamp": 1020.0,
            "turn": 2,
            "decision_seq": 0,
            "trigger_reason": "plan_expired_idle",
            "attribution": "unknown",
            "human_observed_action": None,
        },
        {
            "timestamp": 1040.0,
            "turn": 4,
            "decision_seq": 1,
            "trigger_reason": "user_clicked_different_spell",
            "attribution": "human_override",
            "human_observed_action": {"action_type": "cast_spell", "card_name": "Lightning Bolt"},
        },
    ]
    bundle = _build_realistic_bundle(
        "match-ws3-takeover",
        result="win",
        final_turn=6,
        final_hero_life=18,
        final_opp_life=0,
        takeover_events=ws3_events,
    )
    candidates = harvester.harvest_bundle(bundle)
    # Only decision_seq=1 (human_override) should be harvested; benign unknown expiration at seq=0 skipped.
    assert len(candidates) == 1
    cand = candidates[0]
    assert cand["decision_index"] == 1
    assert "human_takeover" in cand["trigger_tags"]
    assert any("user_clicked_different_spell" in r for r in cand["trigger_evidence"])


@pytest.mark.parametrize("wm_name", ["watermark.sqlite", "watermark.json"])
def test_harvester_incremental_watermark_and_benchmark_export(tmp_path: Path, wm_name: str) -> None:
    bdir = tmp_path / "bundles"
    _write_gz(bdir / "m1.json.gz", _build_realistic_bundle("m1", result="loss", final_opp_life=3))
    out_jsonl = tmp_path / "candidates.jsonl"
    wm_path = tmp_path / wm_name

    s1 = harvester.harvest_directory(bdir, output_jsonl=out_jsonl, watermark_path=wm_path)
    assert s1["bundles_scanned"] == 1
    assert s1["candidates_emitted"] >= 1

    # Re-running with unchanged directory scans 0 bundles and adds 0 lines
    s2 = harvester.harvest_directory(bdir, output_jsonl=out_jsonl, watermark_path=wm_path)
    assert s2["bundles_scanned"] == 0
    assert s2["bundles_skipped_watermark"] == 1
    assert s2["candidates_emitted"] == 0

    # Adding one new bundle processes only the new bundle
    _write_gz(bdir / "m2.json.gz", _build_realistic_bundle("m2", result="loss", final_opp_life=2))
    s3 = harvester.harvest_directory(bdir, output_jsonl=out_jsonl, watermark_path=wm_path)
    assert s3["bundles_scanned"] == 1
    assert s3["bundles_skipped_watermark"] == 1
    assert s3["candidates_emitted"] >= 1

    # Export to decision_benchmark.py compatible cases JSON and verify load_cases_file succeeds
    bench_json = tmp_path / "benchmark_cases.json"
    count = harvester.export_benchmark_cases_json(out_jsonl, bench_json)
    assert count == s1["candidates_emitted"] + s3["candidates_emitted"]
    loaded_cases, sha = load_cases_file(bench_json)
    assert len(loaded_cases) == count
    assert len(sha) == 64
    assert all("snapshot" in c and "pending_decision" in c for c in loaded_cases)


# ---------------------------------------------------------------------------
# Loop 1: Empirical Deck Studies Tests
# ---------------------------------------------------------------------------


def test_empirical_studies_min_sample_guard_and_merge() -> None:
    # Small sample deck (n=5) MUST be suppressed
    small_bundles = [
        (
            f"small-{i}",
            _build_realistic_bundle(
                f"small-{i}", result="win" if i < 3 else "loss", deck_cards=[101, 102, 103]
            ),
        )
        for i in range(5)
    ]
    # Large sample deck (n=24) MUST emit addendum
    large_bundles = [
        (
            f"large-{i}",
            _build_realistic_bundle(
                f"large-{i}",
                result="win" if i < 15 else "loss",
                final_turn=5 if i < 15 else 9,
                on_play=(i % 2 == 0),
                mulligan_lands=3 if i < 14 else 1,
                deck_strategy="DECK PLAYBOOK v4: Mono-red prowess aggro",
                deck_cards=[201, 202, 203, 204],
                coach_lines=["Mulligan guard: KEEP (mulligans taken: 0): 3 lands"] if i < 14 else [],
            ),
        )
        for i in range(24)
    ]

    report = empirical_studies.aggregate_empirical_studies(
        small_bundles + large_bundles,
        config=empirical_studies.EmpiricalConfig(min_deck_matches=15, min_bucket_samples=8),
    )
    assert report["decks_total"] == 2
    assert report["addenda_emitted"] == 1
    assert report["addenda_suppressed"] == 1

    by_name = {v["deck_name"]: v for v in report["studies"].values()}
    small_entry = by_name["RW aggro tokens"]
    large_entry = by_name["Mono-red prowess aggro"]

    assert small_entry["addendum_emitted"] is False
    assert small_entry["addendum_block"] == ""
    assert empirical_studies.merge_empirical_into_deck_study(None, small_entry) is None

    assert large_entry["addendum_emitted"] is True
    assert "95% Wilson" in large_entry["addendum_block"]
    assert "Play vs. Draw" in large_entry["addendum_block"]
    assert large_entry["turn_length"]["avg_turn_to_kill"] == pytest.approx(5.0)

    merged = empirical_studies.merge_empirical_into_deck_study(
        {"cards": [], "interactions": []},
        large_entry,
        study_version=2,
    )
    assert merged is not None
    assert merged["deck_hash"] == large_entry["deck_identity"]
    assert merged["study_version"] == 2
    assert "empirical_fleet_addendum" in merged["study"]["chapters"]
    assert_no_pii(merged)


# ---------------------------------------------------------------------------
# Loop 1: Meta Ranges Tests
# ---------------------------------------------------------------------------


def test_meta_ranges_bayesian_posteriors_and_zero_ms_lookup(tmp_path: Path) -> None:
    uw_bundles = [
        (
            f"uw-{i}",
            _build_realistic_bundle(
                f"uw-{i}",
                format_name="Standard",
                opp_extra_cards=[
                    _card(
                        301,
                        "No More Lies",
                        seat=2,
                        type_line="Instant",
                        card_types=["Instant"],
                        mana_cost="{W}{U}",
                        oracle_text="Counter target spell unless its controller pays {3}.",
                    ),
                    _card(
                        302,
                        "Sunfall",
                        seat=2,
                        type_line="Sorcery",
                        card_types=["Sorcery"],
                        mana_cost="{3}{W}{W}",
                        oracle_text="Exile all creatures.",
                    ),
                    _card(
                        303,
                        "Get Lost",
                        seat=2,
                        type_line="Instant",
                        card_types=["Instant"],
                        mana_cost="{1}{W}",
                        oracle_text="Destroy target creature, enchantment, or planeswalker.",
                    ),
                ],
            ),
        )
        for i in range(12)
    ]
    red_bundles = []
    for i in range(12):
        b = _build_realistic_bundle(
            f"r-{i}",
            format_name="Standard",
            opp_extra_cards=[
                _card(
                    401,
                    "Shock",
                    seat=2,
                    type_line="Instant",
                    card_types=["Instant"],
                    mana_cost="{R}",
                    oracle_text="Shock deals 2 damage to any target.",
                ),
                _card(
                    402,
                    "Monstrous Rage",
                    seat=2,
                    type_line="Instant",
                    card_types=["Instant"],
                    mana_cost="{R}",
                    oracle_text="Target creature gets +2/+0 until end of turn.",
                ),
            ],
        )
        # Swap opp lands to Mountain so opp_colors == "R"
        for dec in b["packet"]["decisions"]:
            st = dec["state_snapshot"]["state"]
            st["battlefield"] = [c for c in st["battlefield"] if c.get("controller_seat_id") == 1] + [
                _card(
                    410,
                    "Mountain",
                    seat=2,
                    type_line="Basic Land — Mountain",
                    card_types=["Land"],
                    mana_cost="",
                    color_production=["Red"],
                ),
            ]
        red_bundles.append((f"r-{i}", b))

    table_dict = meta_ranges.build_meta_ranges(uw_bundles + red_bundles)
    out_path = tmp_path / "meta_ranges_v1.json"
    out_path.write_text(json.dumps(table_dict), encoding="utf-8")

    table = meta_ranges.MetaRangeTable.load(out_path)
    uw_res = table.lookup("Standard", ("W", "U"), open_mana=2, turn=5)
    red_res = table.lookup("Standard", ("R",), open_mana=1, turn=5)
    tapped_res = table.lookup("Standard", ("W", "U"), open_mana=0, turn=5)
    unseen_res = table.lookup("Timeless", ("B", "G"), open_mana=2, turn=4)

    assert uw_res["source"] == "exact"
    assert uw_res["p_counterspell"] > red_res["p_counterspell"] + 0.4
    assert uw_res["p_sweeper"] > red_res["p_sweeper"] + 0.3
    assert red_res["p_instant_removal"] > 0.5
    assert tapped_res["p_instant_removal"] == 0.0
    assert tapped_res["p_counterspell"] == 0.0
    assert unseen_res["source"] == "color_pie_prior"


# ---------------------------------------------------------------------------
# Loop 1: CardFacts Daemon Tests
# ---------------------------------------------------------------------------


def test_card_facts_daemon_throttling_and_dry_run_and_upsert(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Off-peak window parsing & wrap-around check
    start_h, end_h = card_facts_daemon.parse_off_peak_window("22:00-06:00")
    policy = card_facts_daemon.ThrottlePolicy(
        allow_anytime=False, off_peak_start_utc=start_h, off_peak_end_utc=end_h, max_gpu_util_pct=70.0
    )
    assert (
        card_facts_daemon.is_within_off_peak(
            policy, datetime.datetime(2026, 12, 1, 23, 0, tzinfo=datetime.timezone.utc)
        )
        is True
    )
    assert (
        card_facts_daemon.is_within_off_peak(
            policy, datetime.datetime(2026, 12, 1, 14, 0, tzinfo=datetime.timezone.utc)
        )
        is False
    )

    # GPU throttling pauses cycle
    cfg_throttled = card_facts_daemon.DaemonConfig(
        out_dir=tmp_path / "cf",
        dry_run=True,
        once=True,
        state_path=tmp_path / "cf_state.json",
        throttle=card_facts_daemon.ThrottlePolicy(allow_anytime=True, max_gpu_util_pct=60.0),
    )
    res_throttled = card_facts_daemon.run_cycle(cfg_throttled, gpu_probe=lambda: 88.5)
    assert res_throttled["status"] == "throttled"
    assert "gpu_busy" in res_throttled["reason"]
    assert (tmp_path / "cf_state.json").exists()

    # Demand ordering + ingest_card_facts delegation
    captured: dict[str, Any] = {}

    class _FakeServer:
        def wanted(self, limit: int) -> list[dict[str, Any]]:
            # Intentionally unsorted to verify daemon sorts by wanted_count DESC
            return [
                {"rules_hash": "a" * 64, "wanted_count": 5, "last_requested_at": 100.0},
                {"rules_hash": "b" * 64, "wanted_count": 42, "last_requested_at": 90.0},
            ][:limit]

        def statuses(self, hashes: Any) -> dict[str, str]:
            return {}

        def upsert(self, records: list[dict[str, Any]]) -> dict[str, Any]:
            captured["upserted"] = records
            return {"stored": len(records), "rejected": []}

    class _FakeIngest:
        @staticmethod
        def run_job(**kwargs: Any) -> dict[str, Any]:
            captured["wanted_order"] = [r["rules_hash"] for r in kwargs["server"].wanted(10)]
            captured["dry_run"] = kwargs["dry_run"]
            return {"work_list": 2, "compiled_ok": 0 if kwargs["dry_run"] else 2, "upload_failures": 0}

    monkeypatch.setattr(card_facts_daemon, "_load_ingest_module", lambda: _FakeIngest)
    cfg_ok = card_facts_daemon.DaemonConfig(
        out_dir=tmp_path / "cf",
        dry_run=True,
        once=True,
        throttle=card_facts_daemon.ThrottlePolicy(allow_anytime=True, max_gpu_util_pct=80.0),
    )
    res_ok = card_facts_daemon.run_cycle(
        cfg_ok,
        server=_FakeServer(),
        scryfall=object(),
        backend_factory=lambda: None,
        gpu_probe=lambda: 15.0,
    )
    assert res_ok["status"] == "dry_run_ok"
    assert captured["wanted_order"] == ["b" * 64, "a" * 64]
    assert res_ok["top_wanted_preview"][0]["wanted_count"] == 42


# ---------------------------------------------------------------------------
# Loop 2: Hindsight Auto-Labeler Tests (Consensus, Symbolic Legality, Self-Harm)
# ---------------------------------------------------------------------------


def test_hindsight_labeler_consensus_self_harm_and_decision_benchmark_compat(tmp_path: Path) -> None:
    target_candidate = {
        "case_id": "1" * 64,
        "turn": 4,
        "format_name": "Standard",
        "archetype": "Mono-black midrange",
        "play_or_draw": "play",
        "match_result": "loss",
        "trigger_tags": ["outcome_cliff"],
        "trigger_evidence": ["lost with opponent at 3 life"],
        "chosen_options": ["tgt:901"],
        "state_snapshot": {
            "version": 1,
            "state": {
                "local_seat_id": 1,
                "opponent_seat_id": 2,
                "turn": {"turn_number": 4, "active_player": 1, "phase": "Phase_Main1", "step": ""},
                "players": [
                    {"seat_id": 1, "life_total": 10, "is_local": True},
                    {"seat_id": 2, "life_total": 3, "is_local": False},
                ],
                "battlefield": [
                    _card(901, "Hero Creature", seat=1, power=3, toughness=3),
                    _card(902, "Opponent Threat", seat=2, power=5, toughness=5),
                ],
                "hand": [],
                "stack": [
                    _card(
                        910,
                        "Murder",
                        seat=1,
                        type_line="Instant",
                        card_types=["Instant"],
                        mana_cost="{1}{B}{B}",
                        oracle_text="Destroy target creature.",
                    )
                ],
                "zones": {"opponent_hand_count": 2},
            },
        },
        "pending_decision": {
            "request_type": "SelectTargets",
            "source_oracle_text": "Destroy target creature.",
            "min_targets": 1,
            "max_targets": 1,
            "options": [
                {"option_id": "tgt:901", "label": "Hero Creature", "metadata": {"instance_id": 901}},
                {"option_id": "tgt:902", "label": "Opponent Threat", "metadata": {"instance_id": 902}},
            ],
        },
        "hindsight_next_turns": {
            "from_turn": 4,
            "to_turn": 5,
            "final_match_result": "loss",
            "hero_life_before": 10,
            "hero_life_after": 0,
            "hero_life_delta": -10,
            "opp_life_before": 3,
            "opp_life_after": 3,
            "opp_life_delta": 0,
            "opponent_cards_revealed": [{"turn": 5, "zone": "battlefield", "name": "Sheoldred"}],
        },
    }

    # 1. Symbolic self-harm check rejects aiming Murder at Hero's own creature
    harmful, reason = hindsight_labeler.is_symbolic_self_harm(
        target_candidate["state_snapshot"]["state"],
        target_candidate["pending_decision"],
        ["tgt:901"],
    )
    assert harmful is True
    assert "symbolic_self_harm" in reason

    class _SelfHarmTeacher:
        model_name = "bad-teacher"

        def complete(self, system_prompt: str, user_prompt: str, *, temperature: float = 0.0) -> str:
            return json.dumps(
                {
                    "status": "labelled",
                    "pivotal": True,
                    "acceptable": [["tgt:901"]],
                    "blunders": [["tgt:902"]],
                    "reason": "wrongly destroys own creature",
                }
            )

    bad_row = hindsight_labeler.label_candidate(target_candidate, _SelfHarmTeacher())
    assert bad_row["status"] == "abstain"
    assert any("symbolic_self_harm" in s for s in bad_row["symbolic_rejections"])

    # 2. Consensus majority voting (2 of 3 agree -> labelled; compatible with decision_benchmark.load_labels & score)
    class _ConsensusTeacher:
        model_name = "mock-consensus-v1"

        def __init__(self) -> None:
            self.calls = 0

        def complete(self, system_prompt: str, user_prompt: str, *, temperature: float = 0.0) -> str:
            self.calls += 1
            if self.calls in (1, 2):
                return json.dumps(
                    {
                        "status": "labelled",
                        "pivotal": True,
                        "acceptable": [["tgt:902"]],
                        "blunders": [["tgt:901"]],
                        "reason": "Must remove Opponent Threat.",
                    }
                )
            return json.dumps(
                {"status": "abstain", "pivotal": True, "acceptable": [], "blunders": [], "reason": "unsure"}
            )

    doc = hindsight_labeler.label_candidates(
        [target_candidate],
        _ConsensusTeacher(),
        config=hindsight_labeler.LabelerConfig(n_samples=3, consensus_ratio=0.6),
    )
    assert doc["benchmark"] == "B3-Auto"
    assert doc["counts"]["labelled"] == 1

    labels_path = tmp_path / "b3_auto_labels.json"
    labels_path.write_text(json.dumps(doc), encoding="utf-8")
    loaded_labels, _ = load_labels(labels_path)
    assert "1" * 64 in loaded_labels
    assert score(["tgt:902"], loaded_labels["1" * 64]) == "acceptable"
    assert score(["tgt:901"], loaded_labels["1" * 64]) == "blunder"


# ---------------------------------------------------------------------------
# Loop 4: Canary Promotion & Rollback Gate Tests
# ---------------------------------------------------------------------------


def test_canary_gate_promote_hold_and_rollback_controls() -> None:
    champion = canary_gate.ArmMetrics(
        name="champion-v4",
        wins=110,
        losses=90,  # 55.0%
        b3_auto_blunder_rate=0.05,
        b3_v2_blunder_rate=0.03,
        mean_delta_v=-0.01,
        p95_latency_ms=2200.0,
        fallback_timeout_rate=0.015,
        contradictions_rate=0.01,
    )

    # 1. PROMOTE: meets min_canary_games, beats WR, all safety checks clean
    cand_promote = canary_gate.ArmMetrics(
        name="cand-promote",
        wins=124,
        losses=76,  # 62.0%, Wilson 95% low ~ 55.1% > 48%
        b3_auto_blunder_rate=0.04,
        b3_v2_blunder_rate=0.025,
        mean_delta_v=-0.005,
        p95_latency_ms=2100.0,
        fallback_timeout_rate=0.012,
        contradictions_rate=0.008,
    )
    v_promote = canary_gate.evaluate_canary_gate(cand_promote, champion)
    assert v_promote["verdict"] == canary_gate.VERDICT_PROMOTE
    assert v_promote["power_analysis"]["required_games_per_arm_for_mde"] > 0

    # 2. HOLD_NEED_MORE_GAMES: healthy metrics, but only 25 games (< 100)
    cand_hold = canary_gate.ArmMetrics(
        name="cand-hold",
        wins=15,
        losses=10,
        b3_auto_blunder_rate=0.045,
        b3_v2_blunder_rate=0.025,
        mean_delta_v=-0.008,
        p95_latency_ms=2250.0,
        fallback_timeout_rate=0.015,
        contradictions_rate=0.01,
    )
    v_hold = canary_gate.evaluate_canary_gate(cand_hold, champion)
    assert v_hold["verdict"] == canary_gate.VERDICT_HOLD
    assert v_hold["power_analysis"]["additional_canary_games_to_min_gate"] == 75

    # 3. ROLLBACK: B3-v2 blunder spike
    cand_blunder = canary_gate.ArmMetrics(
        name="cand-blunder",
        wins=60,
        losses=40,
        b3_v2_blunder_rate=0.09,
    )
    v_blunder = canary_gate.evaluate_canary_gate(cand_blunder, champion)
    assert v_blunder["verdict"] == canary_gate.VERDICT_ROLLBACK
    assert any("b3_v2_blunder_rate" in r for r in v_blunder["rollback_triggers"])

    # 4. ROLLBACK: statistically worse fleet WR
    cand_wr_drop = canary_gate.ArmMetrics(
        name="cand-wr-drop",
        wins=35,
        losses=85,  # 29.2% vs 55.0%
        b3_v2_blunder_rate=0.03,
    )
    v_wr_drop = canary_gate.evaluate_canary_gate(cand_wr_drop, champion)
    assert v_wr_drop["verdict"] == canary_gate.VERDICT_ROLLBACK
    assert any("fleet WR" in r for r in v_wr_drop["rollback_triggers"])

    # 5. ROLLBACK: latency + fallback + contradiction + Delta-V regression
    cand_infra = canary_gate.ArmMetrics(
        name="cand-infra",
        wins=60,
        losses=40,
        mean_delta_v=-0.08,
        p95_latency_ms=5200.0,
        fallback_timeout_rate=0.12,
        contradictions_rate=0.09,
    )
    v_infra = canary_gate.evaluate_canary_gate(cand_infra, champion)
    assert v_infra["verdict"] == canary_gate.VERDICT_ROLLBACK
    assert len(v_infra["rollback_triggers"]) >= 4


# ---------------------------------------------------------------------------
# End-to-End Unified Pipeline CLI Integration Test
# ---------------------------------------------------------------------------


def test_unified_pipeline_run_cycle_end_to_end(tmp_path: Path) -> None:
    bdir = tmp_path / "bundles"
    for i in range(18):
        is_win = i % 2 == 0
        _write_gz(
            bdir / f"match_{i:02d}.json.gz",
            _build_realistic_bundle(
                f"match-{i:02d}",
                result="win" if is_win else "loss",
                final_turn=5 if is_win else 6,
                final_hero_life=15 if is_win else 0,
                final_opp_life=0 if is_win else 3,
                on_play=(i % 3 != 0),
                coach_lines=["Mulligan guard: KEEP: 3 lands"] if not is_win else [],
            ),
        )

    cand_metrics = tmp_path / "cand.json"
    champ_metrics = tmp_path / "champ.json"
    cand_metrics.write_text(
        json.dumps({"name": "cand", "wins": 118, "losses": 82, "b3_v2_blunder_rate": 0.03}), encoding="utf-8"
    )
    champ_metrics.write_text(
        json.dumps({"name": "champ", "wins": 108, "losses": 92, "b3_v2_blunder_rate": 0.035}),
        encoding="utf-8",
    )

    out_dir = tmp_path / "flywheel_out"
    rc = pipeline.main(
        [
            "run-cycle",
            "--bundles",
            str(bdir),
            "--out-dir",
            str(out_dir),
            "--min-deck-matches",
            "10",
            "--min-bucket-samples",
            "4",
            "--folds",
            "3",
            "--trees",
            "10",
            "--dry-run-label",
            "--candidate-metrics",
            str(cand_metrics),
            "--champion-metrics",
            str(champ_metrics),
        ]
    )
    assert rc == 0

    for expected in (
        "value_model_v1.json",
        "empirical_studies_v1.json",
        "meta_ranges_v1.json",
        "watermark.sqlite",
        "candidates.jsonl",
        "benchmark_cases.json",
        "b3_auto_labels.json",
        "canary_verdict.json",
        "cycle_summary.json",
    ):
        assert (out_dir / expected).exists(), f"Missing artifact: {expected}"

    summary = json.loads((out_dir / "cycle_summary.json").read_text(encoding="utf-8"))
    assert summary["stages"]["train_value"]["status"] == "ok"
    assert summary["stages"]["empirical_studies"]["addenda_emitted"] == 1
    assert summary["stages"]["harvest"]["candidates_emitted"] > 0
    assert summary["stages"]["canary_gate"]["verdict"] == canary_gate.VERDICT_PROMOTE


def test_arena_mulligan_option_ids_and_rainbow_land_color_inference() -> None:
    assert is_mulligan_away(["mull:keep"]) is False
    assert is_mulligan_away(["ActionType_MulliganKeep"]) is False
    assert is_mulligan_away(["keep"]) is False
    assert is_mulligan_away(["mull:mull"]) is True
    assert is_mulligan_away(["mulligan"]) is True

    # Starting Town + Mountain + Red spell should infer {'R'}, NOT 'WUBRG'
    cards = [
        _card(
            1,
            "Starting Town",
            type_line="Land — Town",
            card_types=["Land"],
            mana_cost="",
            color_production=["White", "Blue", "Black", "Red", "Green", "Colorless"],
        ),
        _card(
            2,
            "Mountain",
            type_line="Basic Land — Mountain",
            card_types=["Land"],
            mana_cost="",
            color_production=["4"],
        ),
        _card(3, "Shock", type_line="Instant", card_types=["Instant"], mana_cost="{R}"),
    ]
    assert infer_deck_colors_from_cards(cards) == {"R"}
