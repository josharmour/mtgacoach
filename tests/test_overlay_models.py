"""Tests for src/arenamcp/overlay_models.py schema, serialization, and draft frame builder."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from arenamcp.overlay_models import (
    VALID_BANNER_ACCENTS,
    VALID_DECISION_KINDS,
    VALID_DECISION_PLACEMENTS,
    VALID_DECKBUILD_VARIANTS,
    VALID_STATUS_POSITIONS,
    VALID_STATUS_STATES,
    BoardArrow,
    DeckBuildBadge,
    DeckBuildSummary,
    DraftCardBadge,
    DraftPoolPulse,
    MatchCallout,
    MatchHighlight,
    OverlayBanner,
    OverlayDecisionChip,
    OverlayFrame,
    OverlayPoint,
    OverlayRect,
    OverlayStatusPill,
    build_draft_overlay_frame,
    build_draft_pool_pulse,
    empty_overlay_frame,
    normalize_cue_source,
)


def test_overlay_rect_and_point_clamping_and_validation():
    rect = OverlayRect(-0.1, 0.95, 0.25, 0.20)
    assert rect.nx == 0.0
    assert rect.ny == 0.95
    assert rect.nw == 0.25
    assert rect.nh == pytest.approx(0.05)
    assert rect.right == 0.25
    assert rect.bottom == 1.0
    assert rect.center == OverlayPoint(0.125, 0.975)
    assert not rect.is_empty

    bad_rect = OverlayRect(float("nan"), float("inf"), -1.0, 0.0)
    assert bad_rect.is_empty
    assert OverlayRect.from_dict(rect.to_dict()) == rect

    pt = OverlayPoint(1.5, -0.2)
    assert pt == OverlayPoint(1.0, 0.0)
    assert OverlayPoint.from_dict(pt.to_dict()) == pt


def test_cue_source_normalization_never_emits_pro_terms():
    assert normalize_cue_source("coach") == "coach"
    assert normalize_cue_source("auto") == "auto"
    assert normalize_cue_source("AUTO_ENGINE") == "auto"
    assert normalize_cue_source("unknown") == "coach"
    assert normalize_cue_source(None) == "coach"

    hl = MatchHighlight(
        instance_id=412,
        grp_id=106620,
        name="Lightning Strike",
        zone="Hand",
        role="play",
        label="CAST",
        source="auto_mode",
        hand_index=2,
        hand_total=5,
    )
    assert hl.source == "auto"


def test_overlay_frame_full_json_round_trip():
    frame = OverlayFrame(
        mode="match",
        seq=42,
        geometry_source="bridge",
        expires_at=1796890000.0,
        screen_size=(2560, 1440),
        banner=OverlayBanner(title="Combat · Declare Attackers", subtitle="Lethal on board", accent="gold"),
        draft_badges=(
            DraftCardBadge(
                grp_id=106701,
                slot_index=0,
                name="Cha'DIch Investigator",
                grade="B+",
                gih_wr=0.579,
                alsa=6.5,
                iwd=0.009,
                play_rate=0.88,
                role_tag="Removal",
                rank=1,
                is_recommended=True,
                pick_badge="BEST PICK",
                lane_fit="on_color",
                reason="Fits T1 BR Rakdos",
                rect=OverlayRect(0.44, 0.42, 0.095, 0.21),
            ),
        ),
        match_highlights=(
            MatchHighlight(
                instance_id=412,
                grp_id=106620,
                name="Lightning Strike",
                zone="Hand",
                role="play",
                label="CAST",
                source="coach",
                hand_index=2,
                hand_total=5,
                rect=OverlayRect(0.45, 0.82, 0.08, 0.14),
            ),
        ),
        match_arrows=(
            BoardArrow(
                kind="target",
                from_instance_id=412,
                to_instance_id=509,
                label="3 dmg",
                source="coach",
                from_rect=OverlayRect(0.45, 0.82, 0.08, 0.14),
                to_rect=OverlayRect(0.52, 0.30, 0.08, 0.12),
            ),
            BoardArrow(
                kind="attack",
                from_instance_id=600,
                to_anchor="opponent_face",
                label="LETHAL",
                source="auto",
                to_point=OverlayPoint(0.50, 0.11),
            ),
        ),
        match_callouts=(
            MatchCallout(kind="cast", card="Lightning Strike", target="Sheoldred", detail="3 dmg"),
        ),
        deckbuild_badges=(
            DeckBuildBadge(
                grp_id=106701,
                name="Cha'DIch Investigator",
                action="add",
                delta=1,
                zone="sideboard",
                grade="B+",
                gih_wr=0.579,
                reason="On-color bomb",
                rect=OverlayRect(0.20, 0.25, 0.07, 0.15),
            ),
        ),
        deckbuild_summary=DeckBuildSummary(
            event="QuickDraft_TRK",
            archetype="BR Rakdos",
            current_total=37,
            target_total=40,
            to_add=4,
            to_cut=1,
            land_deltas=({"name": "Mountain", "current": 7, "target": 9},),
            selected_option=0,
            option_labels=("Recommended: BR (17 lands)", "Alt: UR (17 lands)"),
        ),
    )

    payload = frame.to_dict()
    encoded = json.dumps(payload)
    decoded = json.loads(encoded)
    restored = OverlayFrame.from_dict(decoded)
    assert restored == frame
    assert not restored.is_empty()
    assert restored.is_expired(now=1796890001.0)
    assert not restored.is_expired(now=1796889999.0)


def test_empty_overlay_frame_and_invalid_enum_defaults():
    empty = empty_overlay_frame(seq=7)
    assert empty.mode == "none"
    assert empty.seq == 7
    assert empty.is_empty()
    assert OverlayFrame.from_dict("invalid") == empty_overlay_frame()

    frame = OverlayFrame(mode="bogus", geometry_source="weird", banner=OverlayBanner("Hi", accent="neon"))
    assert frame.mode == "none"
    assert frame.geometry_source == "callout"
    assert frame.banner is not None and frame.banner.accent == "gold"


def test_build_draft_overlay_frame_grid_fallback_and_pick_two():
    pack = [
        {
            "grp_id": 101,
            "name": "Cha'DIch Investigator",
            "colors": "BR",
            "grade": "B+",
            "gih_wr": 0.579,
            "alsa": 4.2,
        },
        {
            "grp_id": 102,
            "name": "Planetary Patrol",
            "colors": "B",
            "grade": "B-",
            "gih_wr": 0.562,
            "alsa": 6.1,
        },
        {
            "grp_id": 103,
            "name": "Offcolor Filler",
            "colors": "G",
            "grade": "D",
            "gih_wr": 0.495,
            "alsa": 10.5,
        },
        {"grp_id": 104, "name": "Splash Trick", "colors": "RU", "grade": "C+", "gih_wr": 0.548, "alsa": 7.0},
    ]
    frame = build_draft_overlay_frame(
        pack,
        recommended_ids=[101, 102],
        pick_two=False,
        lane_colors="BR",
        archetype_label="BR Rakdos",
        set_code="TRK",
        pack_number=1,
        pick_number=2,
        seq=9,
    )
    assert frame.mode == "draft"
    assert frame.geometry_source == "grid"
    assert len(frame.draft_badges) == 4
    assert all(b.rect is not None and not b.rect.is_empty for b in frame.draft_badges)

    b0, b1, b2, b3 = frame.draft_badges
    assert b0.rank == 1 and b0.is_recommended and b0.pick_badge == "BEST PICK" and b0.lane_fit == "on_color"
    assert b1.rank == 2 and not b1.is_recommended and b1.pick_badge == "#2" and b1.lane_fit == "on_color"
    assert b2.lane_fit == "off_color"
    assert b3.lane_fit == "splash"
    assert frame.banner is not None
    assert "TRK P1P2" in frame.banner.title
    assert "Cha'DIch Investigator (B+ · 57.9%)" in frame.banner.title
    assert "Alt: Planetary Patrol (B- · 56.2%)" in frame.banner.subtitle

    # PickTwoDraft mode marks both #1 and #2 as recommended with PICK #1 / PICK #2.
    p2_frame = build_draft_overlay_frame(pack, recommended_ids=[101, 102], pick_two=True)
    assert p2_frame.draft_badges[0].is_recommended and p2_frame.draft_badges[0].pick_badge == "PICK #1"
    assert p2_frame.draft_badges[1].is_recommended and p2_frame.draft_badges[1].pick_badge == "PICK #2"


def test_build_draft_overlay_frame_bridge_rects_with_duplicate_copies():
    stats = {
        201: SimpleNamespace(name="Duplicate Common", colors="U", gih_wr=0.565, grade="B-", alsa=5.0),
        202: SimpleNamespace(name="Other Card", colors="U", gih_wr=0.530, grade="C", alsa=8.0),
    }
    bridge_payload = {
        "ok": True,
        "screen_w": 1920,
        "screen_h": 1080,
        "cards": [
            {"grp_id": 201, "index": 0, "nx": 0.15, "ny": 0.22, "nw": 0.10, "nh": 0.20},
            {"grp_id": 201, "index": 1, "nx": 0.27, "ny": 0.22, "nw": 0.10, "nh": 0.20},
            {"grp_id": 202, "index": 2, "nx": 0.39, "ny": 0.22, "nw": 0.10, "nh": 0.20},
        ],
    }
    frame = build_draft_overlay_frame(
        [201, 201, 202],
        stats_by_card=stats,
        positions=bridge_payload,
        recommended_ids=[201, 201],
        pick_two=True,
    )
    assert frame.geometry_source == "bridge"
    assert frame.screen_size == (1920, 1080)
    assert frame.draft_badges[0].rect == OverlayRect(0.15, 0.22, 0.10, 0.20)
    assert frame.draft_badges[1].rect == OverlayRect(0.27, 0.22, 0.10, 0.20)
    assert frame.draft_badges[0].pick_badge == "PICK #1"
    assert frame.draft_badges[1].pick_badge == "PICK #2"


def test_build_draft_overlay_frame_missing_bridge_card_does_not_steal_other_grp_rect():
    # Card 301 is missing from the bridge response (e.g. PickTwo after 1st pick or lag),
    # while card 302 is at bridge index 0. Card 301 must NOT steal card 302's rect.
    bridge_payload = {
        "ok": True,
        "screen_w": 1920,
        "screen_h": 1080,
        "cards": [
            {"grp_id": 302, "index": 0, "nx": 0.40, "ny": 0.25, "nw": 0.10, "nh": 0.20},
        ],
    }
    pack = [
        {"grp_id": 301, "name": "Missing From Bridge", "gih_wr": 0.58},
        {"grp_id": 302, "name": "Present In Bridge", "gih_wr": 0.54},
    ]
    frame = build_draft_overlay_frame(pack, positions=bridge_payload)
    assert frame.geometry_source == "bridge"
    r_missing = frame.draft_badges[0].rect
    r_present = frame.draft_badges[1].rect
    assert r_present == OverlayRect(0.40, 0.25, 0.10, 0.20)
    assert r_missing is not None
    assert r_missing != r_present


def test_build_draft_overlay_frame_does_not_double_count_pack_in_distribution():
    # Full set distribution has 5 cards at 0.50 and 1 card at 0.62 -> mean=0.52, std=0.0447,
    # z(0.62) = +2.236 -> A+. Double-counting the 0.62 pack card would shift mean to 0.534
    # and std to 0.0542, dropping z(0.62) to +1.58 (A-).
    stats = {
        1: SimpleNamespace(name="Bomb", colors="R", gih_wr=0.62, grade=""),
        2: SimpleNamespace(name="Fill1", colors="W", gih_wr=0.50, grade=""),
        3: SimpleNamespace(name="Fill2", colors="U", gih_wr=0.50, grade=""),
        4: SimpleNamespace(name="Fill3", colors="B", gih_wr=0.50, grade=""),
        5: SimpleNamespace(name="Fill4", colors="G", gih_wr=0.50, grade=""),
        6: SimpleNamespace(name="Fill5", colors="C", gih_wr=0.50, grade=""),
    }
    frame = build_draft_overlay_frame([1], stats_by_card=stats)
    assert frame.draft_badges[0].grade == "A+"


def test_phase5_enum_constants_and_new_dataclasses_round_trip():
    assert frozenset({"gold", "cyan", "green", "amber", "crimson"}) == VALID_BANNER_ACCENTS
    assert frozenset({"thinking", "active", "paused", "idle", "warning"}) == VALID_STATUS_STATES
    assert frozenset({"top_left", "top_right", "bottom_left"}) == VALID_STATUS_POSITIONS
    assert (
        frozenset({"pass", "mulligan", "modal", "land_entry", "warning", "decision"}) == VALID_DECISION_KINDS
    )
    assert frozenset({"bottom_right", "top_center"}) == VALID_DECISION_PLACEMENTS
    assert frozenset({"limited", "sideboard", "constructed"}) == VALID_DECKBUILD_VARIANTS

    # OverlayBanner accepts crimson accent now
    crimson_banner = OverlayBanner(title="Danger", subtitle="Lethal crackback", accent="crimson")
    assert crimson_banner.accent == "crimson"
    assert OverlayBanner.from_dict(crimson_banner.to_dict()) == crimson_banner

    # OverlayStatusPill defaults, invalid enum fallback, round-trip
    pill = OverlayStatusPill(
        label=" Coach Thinking ",
        detail=" Evaluating combat ",
        accent="crimson",
        state="warning",
        position="bottom_left",
    )
    assert pill.label == "Coach Thinking"
    assert pill.detail == "Evaluating combat"
    assert OverlayStatusPill.from_dict(json.loads(json.dumps(pill.to_dict()))) == pill
    bad_pill = OverlayStatusPill(label="Hi", accent="neon", state="bogus", position="center")
    assert bad_pill.accent == "cyan"
    assert bad_pill.state == "thinking"
    assert bad_pill.position == "top_left"
    assert OverlayStatusPill.from_dict(None) is None
    assert OverlayStatusPill.from_dict({}) is None

    # OverlayDecisionChip defaults, invalid enum fallback, round-trip
    chip = OverlayDecisionChip(
        kind="mulligan",
        label="KEEP 7",
        detail="3 lands + curve",
        accent="green",
        placement="bottom_right",
    )
    assert OverlayDecisionChip.from_dict(json.loads(json.dumps(chip.to_dict()))) == chip
    default_chip = OverlayDecisionChip()
    assert OverlayDecisionChip.from_dict(default_chip.to_dict()) == default_chip
    bad_chip = OverlayDecisionChip(kind="weird", label="Pass", accent="magenta", placement="left")
    assert bad_chip.kind == "decision"
    assert bad_chip.accent == "gold"
    assert bad_chip.placement == "top_center"
    assert OverlayDecisionChip.from_dict(None) is None
    assert OverlayDecisionChip.from_dict({}) is None

    # DraftPoolPulse normalization and JSON representation
    pulse = DraftPoolPulse(
        lane=" BR ",
        creatures=6,
        spells=-2,
        lands=1,
        total_picked=8,
        curve=[["1", 1], ("2", 3), ["3", -4], ("", 5)],
        needs=[" 2-drops ", "", "removal"],
    )
    assert pulse.lane == "BR"
    assert pulse.spells == 0
    assert pulse.curve == (("1", 1), ("2", 3), ("3", 0))
    assert pulse.needs == ("2-drops", "removal")
    pulse_dict = pulse.to_dict()
    assert pulse_dict["curve"] == [["1", 1], ["2", 3], ["3", 0]]
    assert pulse_dict["needs"] == ["2-drops", "removal"]
    assert DraftPoolPulse.from_dict(json.loads(json.dumps(pulse_dict))) == pulse
    assert DraftPoolPulse.from_dict({"curve": {"2": 4, "3": 2}}).curve == (("2", 4), ("3", 2))
    assert DraftPoolPulse.from_dict(None) is None


def test_phase5_extended_models_round_trip_and_backwards_compatibility():
    # Legacy JSON payload without any Phase 5 keys deserializes cleanly with defaults
    legacy_payload = {
        "mode": "match",
        "seq": 5,
        "geometry_source": "bridge",
        "banner": {"title": "Main 1", "subtitle": "", "accent": "cyan"},
        "draft_badges": [{"grp_id": 10, "slot_index": 0, "name": "Card A"}],
        "match_highlights": [
            {
                "instance_id": 1,
                "grp_id": 10,
                "name": "Card A",
                "zone": "Hand",
                "role": "play",
                "label": "CAST",
            }
        ],
        "match_arrows": [{"kind": "attack", "from_instance_id": 1, "to_anchor": "opponent_face"}],
        "deckbuild_badges": [{"grp_id": 10, "name": "Card A", "action": "add", "delta": 1}],
        "deckbuild_summary": {"event": "QuickDraft", "archetype": "BR"},
    }
    legacy_frame = OverlayFrame.from_dict(legacy_payload)
    assert legacy_frame.cue_opacity == 1.0
    assert legacy_frame.status_pill is None
    assert legacy_frame.decision_chip is None
    assert legacy_frame.danger_chip is None
    assert legacy_frame.draft_pool_pulse is None
    assert legacy_frame.draft_spotlight is False
    assert legacy_frame.draft_badges[0].synergy_tag == ""
    assert legacy_frame.draft_badges[0].likely_wheels is False
    assert legacy_frame.match_highlights[0].step_index == 0
    assert legacy_frame.match_highlights[0].is_active_step is True
    assert legacy_frame.match_arrows[0].step_index == 0
    assert legacy_frame.match_arrows[0].is_active_step is True
    assert legacy_frame.deckbuild_badges[0].role_tag == ""
    assert legacy_frame.deckbuild_summary is not None
    assert legacy_frame.deckbuild_summary.variant == "limited"
    assert legacy_frame.deckbuild_summary.matchup_label == ""
    assert legacy_frame.deckbuild_summary.swap_summary == ""
    assert legacy_frame.deckbuild_summary.current_spells == 0
    assert legacy_frame.deckbuild_summary.target_spells == 0
    assert legacy_frame.deckbuild_summary.current_lands == 0
    assert legacy_frame.deckbuild_summary.target_lands == 0
    assert legacy_frame.deckbuild_summary.archetype_options == ()

    # Full Phase 5 frame round-trip
    full_frame = OverlayFrame(
        mode="deckbuild",
        seq=12,
        geometry_source="bridge",
        cue_opacity=0.72,
        status_pill=OverlayStatusPill(
            label="Thinking", detail="Checking lines", accent="cyan", state="thinking", position="top_right"
        ),
        decision_chip=OverlayDecisionChip(
            kind="pass",
            label="PASS PRIORITY",
            detail="Hold up counter",
            accent="cyan",
            placement="bottom_right",
        ),
        danger_chip=OverlayDecisionChip(
            kind="warning",
            label="LETHAL ON BOARD",
            detail="Opponent has 2 mana open",
            accent="crimson",
            placement="top_center",
        ),
        draft_pool_pulse=DraftPoolPulse(
            lane="BR",
            creatures=7,
            spells=3,
            lands=1,
            total_picked=11,
            curve=(("1", 1), ("2", 3), ("3", 3), ("4", 2), ("5+", 1)),
            needs=("removal",),
        ),
        draft_spotlight=True,
        draft_badges=(
            DraftCardBadge(
                grp_id=77,
                slot_index=1,
                name="Soul Warden",
                grade="B",
                synergy_tag="life gain",
                likely_wheels=True,
            ),
        ),
        match_highlights=(
            MatchHighlight(
                instance_id=10,
                grp_id=20,
                name="Shock",
                zone="Hand",
                role="play",
                label="STEP 2",
                step_index=1,
                is_active_step=False,
            ),
            MatchHighlight(
                instance_id=11,
                grp_id=21,
                name="Bear",
                zone="Battlefield",
                role="attack",
                label="STEP 1",
                step_index=-3,
                is_active_step=True,
            ),
        ),
        match_arrows=(
            BoardArrow(
                kind="target",
                from_instance_id=10,
                to_instance_id=99,
                step_index=2,
                is_active_step=False,
            ),
        ),
        deckbuild_badges=(
            DeckBuildBadge(
                grp_id=77,
                name="Soul Warden",
                action="add",
                delta=1,
                role_tag="Bomb",
            ),
        ),
        deckbuild_summary=DeckBuildSummary(
            event="PremierDraft_TRK",
            archetype="BR Midrange",
            current_total=38,
            target_total=40,
            to_add=2,
            to_cut=0,
            variant="sideboard",
            matchup_label="vs Mono-Red Aggro",
            swap_summary="+2 Lifelink / -2 Slow Draw",
            current_spells=21,
            target_spells=23,
            current_lands=17,
            target_lands=17,
            archetype_options=(
                {
                    "label": "BR Midrange",
                    "avg_gih_wr": 0.578,
                    "bombs": 3,
                    "removal": 5,
                    "lands": 17,
                    "selected": True,
                },
                {
                    "label": "UR Spells",
                    "avg_gih_wr": None,
                    "bomb_count": 1,
                    "removal_count": 4,
                    "lands": 16,
                },
                {"label": "", "bombs": 2},  # ignored blank label
            ),
        ),
    )

    assert full_frame.match_highlights[1].step_index == 0
    assert full_frame.deckbuild_summary is not None
    assert full_frame.deckbuild_summary.archetype_options == (
        {
            "label": "BR Midrange",
            "avg_gih_wr": 0.578,
            "bombs": 3,
            "removal": 5,
            "lands": 17,
            "selected": True,
        },
        {
            "label": "UR Spells",
            "avg_gih_wr": None,
            "bombs": 1,
            "removal": 4,
            "lands": 16,
            "selected": False,
        },
    )

    restored = OverlayFrame.from_dict(json.loads(json.dumps(full_frame.to_dict())))
    assert restored == full_frame

    # Invalid variant falls back to "limited"
    assert DeckBuildSummary(variant="invalid").variant == "limited"
    assert DeckBuildSummary(variant="constructed").variant == "constructed"


def test_overlay_frame_cue_opacity_and_is_empty_semantics():
    assert OverlayFrame(mode="match", cue_opacity=-0.4).cue_opacity == 0.0
    assert OverlayFrame(mode="match", cue_opacity=1.8).cue_opacity == 1.0
    assert OverlayFrame(mode="match", cue_opacity=0.45).cue_opacity == pytest.approx(0.45)
    assert OverlayFrame(mode="match", cue_opacity=float("nan")).cue_opacity == 1.0
    assert OverlayFrame.from_dict({"mode": "match", "cue_opacity": None}).cue_opacity == 1.0

    # Empty non-"none" frame is empty even with draft_spotlight=True
    assert OverlayFrame(mode="draft", draft_spotlight=True).is_empty()

    # Each new Phase 5 visual element makes a non-"none" frame non-empty
    assert not OverlayFrame(mode="match", status_pill=OverlayStatusPill("Thinking")).is_empty()
    assert not OverlayFrame(mode="match", decision_chip=OverlayDecisionChip(label="Pass")).is_empty()
    assert not OverlayFrame(mode="match", danger_chip=OverlayDecisionChip(label="Danger")).is_empty()
    assert not OverlayFrame(mode="draft", draft_pool_pulse=DraftPoolPulse(lane="UG")).is_empty()

    # mode="none" is always empty even if fields are populated
    assert OverlayFrame(mode="none", status_pill=OverlayStatusPill("Idle")).is_empty()


def test_build_draft_pool_pulse_counts_curve_and_needs_inference():
    assert build_draft_pool_pulse([]) is None

    # Early draft (< 4 picks): no needs inferred yet
    early = build_draft_pool_pulse(
        [
            {"name": "Llanowar Elves", "type_line": "Creature — Elf", "cmc": 1},
            {"name": "Grizzly Bears", "type_line": "Creature — Bear", "mana_cost": "{1}{G}"},
            {"name": "Evolving Wilds", "type_line": "Land", "cmc": 0},
        ],
        lane="UG",
    )
    assert early is not None
    assert early.lane == "UG"
    assert early.creatures == 2
    assert early.spells == 0
    assert early.lands == 1
    assert early.total_picked == 3
    assert early.curve == (("1", 1), ("2", 1), ("3", 0), ("4", 0), ("5+", 0))
    assert early.needs == ()

    # Mid draft: missing 2-drops and removal (capped at 2 needs)
    mid_pool = [
        {"name": "One Drop", "type_line": "Creature — Goblin", "cmc": 0},
        {"name": "Three Drop A", "type_line": "Creature — Orc", "cmc": 3},
        {"name": "Three Drop B", "type_line": "Creature — Orc", "cmc": 3},
        {"name": "Four Drop", "type_line": "Creature — Giant", "cmc": 4},
        {"name": "Six Drop", "type_line": "Creature — Dragon", "cmc": 6},
        {
            "name": "Shock",
            "type_line": "Instant",
            "cmc": 1,
            "oracle_text": "Shock deals 2 damage to any target.",
        },
        {"name": "Dual Land", "type_line": "Land — Mountain Swamp"},
    ]
    mid = build_draft_pool_pulse(mid_pool, lane="BR")
    assert mid is not None
    assert mid.creatures == 5
    assert mid.spells == 1
    assert mid.lands == 1
    assert mid.total_picked == 7
    assert mid.curve == (("1", 2), ("2", 0), ("3", 2), ("4", 1), ("5+", 1))
    assert mid.needs == ("2-drops", "removal")

    # Spell-heavy pool with enough 2-drops and removal needs creatures
    spell_heavy = [
        {"name": "Removal 1", "type_line": "Instant", "cmc": 2, "oracle_text": "Destroy target creature."},
        {"name": "Removal 2", "type_line": "Sorcery", "cmc": 2, "oracle_text": "Exile target creature."},
        {"name": "Cantrip", "type_line": "Instant", "cmc": 1, "oracle_text": "Draw a card."},
        {"name": "Bear", "type_line": "Creature — Bear", "cmc": 2},
    ]
    sh_pulse = build_draft_pool_pulse(spell_heavy, lane="UB")
    assert sh_pulse is not None
    assert sh_pulse.creatures == 1
    assert sh_pulse.spells == 3
    assert sh_pulse.needs == ("creatures",)

    # 10+ picks with plenty of 2-drops, creatures, and removal, but zero 4+ drops -> needs top-end
    low_curve_pool = (
        [{"name": f"Bear {i}", "type_line": "Creature — Bear", "cmc": 2} for i in range(6)]
        + [{"name": f"Knight {i}", "type_line": "Creature — Knight", "cmc": 3} for i in range(2)]
        + [
            {
                "name": f"Murder {i}",
                "type_line": "Instant",
                "cmc": 3,
                "oracle_text": "Destroy target creature.",
            }
            for i in range(2)
        ]
    )
    top_end_pulse = build_draft_pool_pulse(low_curve_pool, lane="WB")
    assert top_end_pulse is not None
    assert top_end_pulse.total_picked == 10
    assert top_end_pulse.needs == ("top-end",)

    # Explicit needs override inferred needs
    override = build_draft_pool_pulse(mid_pool, lane="BR", needs=["fixing"])
    assert override is not None
    assert override.needs == ("fixing",)


def test_build_draft_overlay_frame_synergy_wheel_pulse_spotlight_and_rationale():
    picked = [
        {
            "grp_id": 901,
            "name": "Life Payoff",
            "type_line": "Creature — Cleric",
            "cmc": 2,
            "oracle_text": "Whenever you gain life, put a +1/+1 counter on this creature.",
        },
        {
            "grp_id": 902,
            "name": "Artisan",
            "type_line": "Creature — Artificer",
            "cmc": 3,
            "oracle_text": "Gets +1/+0 for each artifact you control.",
        },
        {"grp_id": 903, "name": "Bear A", "type_line": "Creature — Bear", "cmc": 2},
        {"grp_id": 904, "name": "Bear B", "type_line": "Creature — Bear", "cmc": 2},
    ]
    pack = [
        {
            "grp_id": 501,
            "name": "Lifelink Hawk",
            "colors": "W",
            "type_line": "Creature — Bird",
            "oracle_text": "Flying\nLifelink",
            "grade": "B+",
            "gih_wr": 0.592,
            "alsa": 4.0,
        },
        {
            "grp_id": 502,
            "name": "Relic Golem",
            "colors": "W",
            "type_line": "Artifact Creature — Golem",
            "oracle_text": "",
            "grade": "B",
            "gih_wr": 0.575,
            "alsa": 10.6,  # pick_number=4 -> max(9.5, 10.5) = 10.5 -> likely_wheels=True
        },
        {
            "grp_id": 503,
            "name": "Borderline Wheel",
            "colors": "U",
            "type_line": "Creature — Fish",
            "oracle_text": "",
            "grade": "C",
            "gih_wr": 0.525,
            "alsa": 10.4,  # < 10.5 on pick 4 -> likely_wheels=False
            "synergy_tag": "Custom Combo",
        },
        {
            "grp_id": 504,
            "name": "Explicit No Wheel",
            "colors": "G",
            "type_line": "Creature — Elf",
            "oracle_text": "",
            "grade": "C-",
            "gih_wr": 0.510,
            "alsa": 12.5,
            "likely_wheels": False,
        },
    ]

    frame = build_draft_overlay_frame(
        pack,
        recommended_ids=[501, 502],
        pick_reasons={501: "Premium evasive lifelink enables Cleric payoff"},
        lane_colors="wb",
        archetype_label="WB Lifegain",
        set_code="TST",
        pack_number=1,
        pick_number=4,
        picked_cards=picked,
        draft_spotlight=True,
    )

    assert frame.draft_spotlight is True
    assert frame.draft_pool_pulse is not None
    assert frame.draft_pool_pulse.lane == "WB"
    assert frame.draft_pool_pulse.total_picked == 4
    assert frame.draft_pool_pulse.creatures == 4
    assert frame.draft_pool_pulse.needs == ("removal",)

    b0, b1, b2, b3 = frame.draft_badges
    assert b0.synergy_tag == "life gain"
    assert b0.likely_wheels is False
    assert b1.synergy_tag == "Artifacts"
    assert b1.likely_wheels is True
    assert b2.synergy_tag == "Custom Combo"
    assert b2.likely_wheels is False
    assert b3.likely_wheels is False

    # Banner subtitle surfaces #1 reason + concise #1 vs #2 tie-breaker context <= 120 chars
    assert frame.banner is not None
    assert "Premium evasive lifelink enables Cleric payoff" in frame.banner.subtitle
    assert "vs #2 Relic Golem (B · 57.5%)" in frame.banner.subtitle
    assert len(frame.banner.subtitle) <= 120

    # Very long #1 pick reason is truncated cleanly without exceeding 120 chars
    long_frame = build_draft_overlay_frame(
        pack,
        recommended_ids=[501, 502],
        pick_reasons={
            501: (
                "Massive bomb with evasion, lifelink, curve synergy, and unbeatable late-game scaling "
                "that completely outclasses every alternative in this pack by a huge margin"
            )
        },
        archetype_label="WB Lifegain",
        pick_number=7,  # pick > 6 -> never auto-wheels
        pool_pulse={"lane": "WB", "creatures": 9, "spells": 4, "lands": 0, "total_picked": 13},
    )
    assert long_frame.banner is not None
    assert len(long_frame.banner.subtitle) <= 120
    assert "vs #2 Relic Golem" in long_frame.banner.subtitle
    assert long_frame.draft_badges[1].likely_wheels is False
    assert long_frame.draft_pool_pulse is not None
    assert long_frame.draft_pool_pulse.total_picked == 13


def test_build_draft_overlay_frame_dict_picked_cards_stats_lookup_fallback():
    stats_by_card = {
        901: {
            "grp_id": 901,
            "name": "Life Payoff",
            "type_line": "Creature — Cleric",
            "oracle_text": "Whenever you gain life, put a +1/+1 counter on this creature.",
        },
        902: {
            "grp_id": 902,
            "name": "Artisan",
            "type_line": "Creature — Artificer",
            "oracle_text": "Gets +1/+0 for each artifact you control.",
        },
        903: {
            "grp_id": 903,
            "name": "Overridden Card",
            "type_line": "Creature — Cleric",
            "oracle_text": "Whenever you gain life, put a +1/+1 counter on this creature.",
        },
    }

    # Positive: dict picked_cards missing oracle_text/type_line merge missing fields from stats_lookup.
    minimal_picked = [
        {"grp_id": 901, "name": "Life Payoff"},
        {"grp_id": 902, "name": "Artisan", "type_line": "Creature — Artificer"},
    ]
    pack = [
        {
            "grp_id": 501,
            "name": "Lifelink Hawk",
            "colors": "W",
            "type_line": "Creature — Bird",
            "oracle_text": "Flying\nLifelink",
            "grade": "B+",
            "gih_wr": 0.59,
        },
        {
            "grp_id": 502,
            "name": "Relic Golem",
            "colors": "W",
            "type_line": "Artifact Creature — Golem",
            "oracle_text": "",
            "grade": "B",
            "gih_wr": 0.57,
        },
    ]

    frame = build_draft_overlay_frame(
        pack,
        stats_by_card=stats_by_card,
        picked_cards=minimal_picked,
        pack_number=1,
        pick_number=3,
    )
    assert [b.synergy_tag for b in frame.draft_badges] == ["life gain", "Artifacts"]
    # Caller's original picked_cards dicts must remain unmutated.
    assert "oracle_text" not in minimal_picked[0]
    assert "oracle_text" not in minimal_picked[1]

    # Negative/control: unknown grp_id missing metadata produces no synergy tag cleanly,
    # and explicit oracle_text on the picked dict is NOT overwritten by stats_lookup.
    control_picked = [
        {"grp_id": 999, "name": "Unknown Card"},
        {
            "grp_id": 903,
            "name": "Overridden Card",
            "type_line": "Creature — Bear",
            "oracle_text": "Vigilance",
        },
    ]
    ctrl_frame = build_draft_overlay_frame(
        pack,
        stats_by_card=stats_by_card,
        picked_cards=control_picked,
        pack_number=1,
        pick_number=3,
    )
    assert [b.synergy_tag for b in ctrl_frame.draft_badges] == ["", ""]
