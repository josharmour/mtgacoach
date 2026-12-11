"""Tests for src/arenamcp/overlay_deck_diff.py live Limited deckbuilder diff engine."""

from __future__ import annotations

from arenamcp.overlay_deck_diff import (
    build_constructed_diff_overlay_frame,
    build_deckbuild_overlay_frame,
    build_sideboard_overlay_frame,
)
from arenamcp.overlay_models import OverlayRect


def test_deckbuild_diff_add_cut_keep_and_basic_land_deltas():
    # Recommended: 23 spells + 9 Mountain + 8 Swamp = 40
    rec_main = {
        101: 2,  # Cha'DIch Investigator (need 2, currently 0 in main -> +2 ADD)
        102: 1,  # Premium Removal (need 1, currently 1 in main -> KEEP)
        103: 20,  # Other kept spells (already in main)
    }
    rec_lands = {"Mountain": 9, "Swamp": 8}

    # Current main: 21 spells (102 x1, 103 x20) + 1 off-color cut (201 x1) + 7 Mountain + 8 Swamp = 37
    cur_main = {
        102: 1,
        103: 20,
        201: 1,  # Off-color cut
        901: 7,  # Mountain
        902: 8,  # Swamp
    }
    cur_sb = {
        101: 2,
        202: 1,  # Already in sideboard and not recommended -> no badge clutter
    }
    names = {
        101: "Cha'DIch Investigator",
        102: "Murder",
        103: "Solid Creature",
        201: "Off-Color Bear",
        202: "Sideboard Chaff",
        901: "Mountain",
        902: "Swamp",
    }
    grades = {101: "B+", 102: "B", 103: "C+", 201: "D"}
    wrs = {101: 0.579, 102: 0.572, 103: 0.550, 201: 0.491}
    cut_reasons = {201: "off-color"}

    frame = build_deckbuild_overlay_frame(
        rec_main,
        rec_lands,
        cur_main,
        cur_sb,
        card_names=names,
        card_grades=grades,
        card_gih_wr=wrs,
        cut_reasons=cut_reasons,
        event="QuickDraft_TRK",
        archetype="BR Rakdos",
        target_total=40,
        selected_option=0,
        option_labels=("Recommended: BR (17 lands)", "Alt: UR (17 lands)"),
        seq=12,
    )

    assert frame.mode == "deckbuild"
    assert frame.geometry_source == "callout"
    assert frame.deckbuild_summary is not None
    s = frame.deckbuild_summary
    assert s.current_total == 37
    assert s.target_total == 40
    assert s.to_add == 4  # 2 spells + 2 Mountain
    assert s.to_cut == 1  # 1 off-color spell
    assert s.current_total + s.to_add - s.to_cut == s.target_total
    assert list(s.land_deltas) == [
        {"name": "Swamp", "current": 8, "target": 8},
        {"name": "Mountain", "current": 7, "target": 9},
    ]

    assert frame.banner is not None
    assert frame.banner.title == "BR Rakdos · 37/40 · Add 4 · Cut 1"
    assert "+2 Mountain" in frame.banner.subtitle

    adds = [b for b in frame.deckbuild_badges if b.action == "add"]
    cuts = [b for b in frame.deckbuild_badges if b.action == "cut"]
    keeps = [b for b in frame.deckbuild_badges if b.action == "keep"]
    assert len(adds) == 1 and adds[0].grp_id == 101 and adds[0].delta == 2 and adds[0].zone == "sideboard"
    assert len(cuts) == 1 and cuts[0].grp_id == 201 and cuts[0].delta == -1 and cuts[0].reason == "off-color"
    assert {b.grp_id for b in keeps} == {102, 103}
    # Already-sideboarded non-recommended card does not clutter badges
    assert all(b.grp_id != 202 for b in frame.deckbuild_badges)


def test_deckbuild_ready_state_banner_and_land_color_aliases():
    rec_main = [{"grp_id": 101, "count": 23, "name": "Good Spell"}]
    rec_lands = {"R": 9, "B": 8}
    cur_main = {101: 23, 901: 9, 902: 8}
    frame = build_deckbuild_overlay_frame(
        rec_main,
        rec_lands,
        cur_main,
        {},
        card_names={101: "Good Spell", 901: "Mountain", 902: "Swamp"},
        archetype="BR Rakdos",
    )
    assert frame.deckbuild_summary is not None
    assert frame.deckbuild_summary.to_add == 0
    assert frame.deckbuild_summary.to_cut == 0
    assert frame.deckbuild_summary.current_total == 40
    assert frame.banner is not None
    assert frame.banner.title == "BR Rakdos · 40/40 · Ready"
    assert frame.banner.accent == "green"


def test_deckbuild_bridge_positions_handle_multi_copy_and_mixed_cut_keep():
    # Card 101: want 2, have 0 in main -> +2 ADD across 2 unstacked sideboard tiles
    # Card 201: want 1, have 3 in main -> -2 CUT on first 2 maindeck tiles, KEEP on 3rd tile
    rec_main = {101: 2, 201: 1}
    cur_main = {201: 3}
    cur_sb = {101: 2}
    positions = {
        "ok": True,
        "screen_w": 1920,
        "screen_h": 1080,
        "cards": [
            {"grp_id": 101, "zone": "sideboard", "index": 0, "nx": 0.10, "ny": 0.15, "nw": 0.08, "nh": 0.16},
            {"grp_id": 101, "zone": "sideboard", "index": 1, "nx": 0.20, "ny": 0.15, "nw": 0.08, "nh": 0.16},
            {"grp_id": 201, "zone": "main_deck", "index": 0, "nx": 0.10, "ny": 0.65, "nw": 0.08, "nh": 0.16},
            {"grp_id": 201, "zone": "main_deck", "index": 1, "nx": 0.20, "ny": 0.65, "nw": 0.08, "nh": 0.16},
            {"grp_id": 201, "zone": "main_deck", "index": 2, "nx": 0.30, "ny": 0.65, "nw": 0.08, "nh": 0.16},
        ],
    }
    frame = build_deckbuild_overlay_frame(
        rec_main,
        {},
        cur_main,
        cur_sb,
        card_names={101: "Playable Two-Of", 201: "Excess Copy"},
        card_gih_wr={201: 0.49},
        bridge_positions=positions,
    )
    assert frame.geometry_source == "bridge"
    assert frame.screen_size == (1920, 1080)

    adds = [b for b in frame.deckbuild_badges if b.action == "add"]
    cuts = [b for b in frame.deckbuild_badges if b.action == "cut"]
    keeps = [b for b in frame.deckbuild_badges if b.action == "keep"]

    assert len(adds) == 2
    assert sum(b.delta for b in adds) == 2
    assert {b.rect for b in adds} == {
        OverlayRect(0.10, 0.15, 0.08, 0.16),
        OverlayRect(0.20, 0.15, 0.08, 0.16),
    }

    assert len(cuts) == 2
    assert sum(b.delta for b in cuts) == -2
    assert all(b.reason == "low WR" for b in cuts)
    assert len(keeps) == 1
    assert keeps[0].rect == OverlayRect(0.30, 0.65, 0.08, 0.16)


def test_sealed_bomb_removal_priority_sorting_two_step_counts_and_archetype_options():
    # Recommended Sealed build: 23 spells (5 distinct adds + 18 kept) + 9 Swamp + 8 Mountain = 40
    rec_main = {
        101: 1,  # Explicit Removal (grade B, WR 0.575) -> must sort BEFORE B+ vanilla creature!
        102: 1,  # High-WR non-removal creature (grade B+, WR 0.585) -> role_tag ""
        103: 1,  # Inferred Bomb via grade A- (WR 0.595) -> role_tag "Bomb"
        104: 1,  # Explicit Bomb via card_roles (grade A+, WR 0.642) -> sorts #1
        105: 1,  # Inferred Bomb via gih_wr >= 0.60 (grade B+, WR 0.608) -> role_tag "Bomb"
        106: 1,  # Filler creature (grade C+, WR 0.540) -> sorts last
        110: 17,  # Already in maindeck
    }
    rec_lands = {"Swamp": 9, "Mountain": 8}
    cur_main = {110: 17, 901: 6, 902: 5}  # 17 spells + 11 basics = 28/40
    cur_sb = {101: 1, 102: 1, 103: 1, 104: 1, 105: 1, 106: 1}
    names = {
        101: "Murder",
        102: "Efficient Bruiser",
        103: "Sky Sovereign",
        104: "Mythic Dragon",
        105: "Overperforming Engine",
        106: "Curve Filler",
        110: "Core Creature",
        901: "Swamp",
        902: "Mountain",
    }
    grades = {101: "B", 102: "B+", 103: "A-", 104: "A+", 105: "B+", 106: "C+", 110: "C+"}
    wrs = {101: 0.575, 102: 0.585, 103: 0.595, 104: 0.642, 105: 0.608, 106: 0.540, 110: 0.550}
    roles = {101: "Removal", 104: "Bomb"}
    archetype_options = [
        {
            "label": "BR Midrange",
            "avg_gih_wr": 0.584,
            "bombs": 3,
            "removal": 5,
            "lands": 17,
            "selected": True,
        },
        {
            "label": "UB Control",
            "avg_gih_wr": 0.569,
            "bombs": 2,
            "removal": 6,
            "lands": 17,
            "selected": False,
        },
        {"label": "RG Stompy", "avg_gih_wr": 0.552, "bombs": 2, "removal": 3, "lands": 17, "selected": False},
    ]

    frame = build_deckbuild_overlay_frame(
        rec_main,
        rec_lands,
        cur_main,
        cur_sb,
        card_names=names,
        card_grades=grades,
        card_gih_wr=wrs,
        card_roles=roles,
        event="Sealed_TRK",
        archetype="BR Midrange",
        target_total=40,
        archetype_options=archetype_options,
    )

    adds = [b for b in frame.deckbuild_badges if b.action == "add"]
    # Priority order: Bombs (A+ > A- > WR>=0.60) -> Removal (B) -> non-removal B+ -> C+
    assert [b.grp_id for b in adds] == [104, 103, 105, 101, 102, 106]
    assert [b.role_tag for b in adds] == ["Bomb", "Bomb", "Bomb", "Removal", "", ""]

    assert frame.deckbuild_summary is not None
    s = frame.deckbuild_summary
    assert s.variant == "limited"
    assert s.current_spells == 17
    assert s.target_spells == 23
    assert s.current_lands == 11
    assert s.target_lands == 17
    assert s.current_total == 28
    assert s.target_total == 40
    assert len(s.archetype_options) == 3
    assert s.archetype_options[0]["label"] == "BR Midrange"
    assert s.archetype_options[0]["bombs"] == 3
    assert s.archetype_options[0]["removal"] == 5
    assert s.archetype_options[0]["selected"] is True
    assert s.archetype_options[1]["selected"] is False


def test_sideboard_overlay_frame_bo3_constructed_limited_and_unchanged_control():
    # 1. 60-card Constructed BO3: +2 Cut Down, -2 Stock Up
    rec_main_60 = {101: 2, 102: 2, 103: 32, 901: 24}  # 2 Cut Down + 2 Stock Up + 32 core + 24 Swamp = 60
    cur_main_60 = {102: 4, 103: 32, 901: 24}  # 4 Stock Up + 32 core + 24 Swamp = 60
    cur_sb_60 = {101: 2, 104: 13}
    names = {101: "Cut Down", 102: "Stock Up", 103: "Core Spell", 104: "Other SB", 901: "Swamp"}
    positions = {
        "ok": True,
        "screen_w": 1920,
        "screen_h": 1080,
        "cards": [
            {"grp_id": 101, "zone": "sideboard", "nx": 0.10, "ny": 0.12, "nw": 0.08, "nh": 0.15},
            {"grp_id": 102, "zone": "main_deck", "nx": 0.45, "ny": 0.60, "nw": 0.08, "nh": 0.15},
        ],
    }

    frame = build_sideboard_overlay_frame(
        rec_main_60,
        cur_main_60,
        cur_sb_60,
        card_names=names,
        card_roles={101: "Removal"},
        add_reasons={101: "Answer turn-1 creatures"},
        cut_reasons={102: "Too slow vs aggro"},
        opponent_archetype="Mono Red",
        game_number=2,
        play_draw="play",
        reason="Trim slow draw for cheap early removal.",
        bridge_positions=positions,
        seq=7,
    )

    assert frame.mode == "deckbuild"
    assert frame.geometry_source == "bridge"
    assert frame.deckbuild_summary is not None
    s = frame.deckbuild_summary
    assert s.variant == "sideboard"
    assert s.target_total == 60
    assert s.current_total == 60
    assert s.to_add == 2
    assert s.to_cut == 2
    assert s.matchup_label == "Game 2 vs Mono Red (On Play)"
    assert s.swap_summary == "+2 Cut Down, −2 Stock Up"
    assert frame.banner is not None
    assert "Game 2 vs Mono Red (On Play)" in frame.banner.title
    assert frame.banner.subtitle == "Trim slow draw for cheap early removal."

    adds = [b for b in frame.deckbuild_badges if b.action == "add"]
    cuts = [b for b in frame.deckbuild_badges if b.action == "cut"]
    assert len(adds) == 1
    assert adds[0].grp_id == 101 and adds[0].delta == 2 and adds[0].role_tag == "Removal"
    assert adds[0].reason == "Answer turn-1 creatures"
    assert adds[0].rect == OverlayRect(0.10, 0.12, 0.08, 0.15)
    assert len(cuts) == 1
    assert cuts[0].grp_id == 102 and cuts[0].delta == -2 and cuts[0].reason == "Too slow vs aggro"
    assert cuts[0].rect == OverlayRect(0.45, 0.60, 0.08, 0.15)

    # 2. 40-card Limited BO3 support
    rec_40 = {201: 1, 202: 22, 901: 17}
    cur_40 = {202: 22, 203: 1, 901: 17}
    f_lim = build_sideboard_overlay_frame(
        rec_40,
        cur_40,
        {201: 1},
        card_names={201: "Plummet", 202: "Limited Playable", 203: "Slow Artifact", 901: "Forest"},
        opponent_archetype="UW Flyers",
        game_number=3,
        play_draw="draw",
    )
    assert f_lim.deckbuild_summary is not None
    assert f_lim.deckbuild_summary.variant == "sideboard"
    assert f_lim.deckbuild_summary.target_total == 40
    assert f_lim.deckbuild_summary.matchup_label == "Game 3 vs UW Flyers (On Draw)"
    assert f_lim.deckbuild_summary.swap_summary == "+1 Plummet, −1 Slow Artifact"

    # 3. Negative control: unchanged 60-card deck (zero swaps)
    f_unchanged = build_sideboard_overlay_frame(
        cur_main_60,
        cur_main_60,
        cur_sb_60,
        card_names=names,
        opponent_archetype="Esper Control",
        game_number=2,
        play_draw="draw",
    )
    assert f_unchanged.deckbuild_summary is not None
    assert f_unchanged.deckbuild_summary.to_add == 0
    assert f_unchanged.deckbuild_summary.to_cut == 0
    assert f_unchanged.deckbuild_summary.swap_summary == "No swaps — Keep current 60"
    assert f_unchanged.banner is not None
    assert f_unchanged.banner.accent == "green"
    assert "Ready" in f_unchanged.banner.title
    assert not any(b.action in ("add", "cut") for b in f_unchanged.deckbuild_badges)


def test_constructed_diff_overlay_frame_60_and_100_card_and_matched_control():
    # 1. 60-card Standard flex-slot diff (+2 Duress, -2 Go for the Throat)
    target_60 = {301: 2, 302: 2, 303: 32, 901: 24}
    current_60 = {302: 4, 303: 32, 901: 24}
    names = {
        301: "Duress",
        302: "Go for the Throat",
        303: "Dimir Core",
        901: "Swamp",
    }
    reasons = {
        301: "Better vs control meta",
        302: "Trim dead removal",
    }
    frame = build_constructed_diff_overlay_frame(
        target_60,
        current_60,
        {301: 2},
        deck_name="Dimir Midrange",
        card_names=names,
        card_roles={302: "Removal"},
        swap_reasons=reasons,
        seq=3,
    )

    assert frame.mode == "deckbuild"
    assert frame.deckbuild_summary is not None
    s = frame.deckbuild_summary
    assert s.variant == "constructed"
    assert s.archetype == "Dimir Midrange"
    assert s.target_total == 60
    assert s.current_total == 60
    assert s.to_add == 2
    assert s.to_cut == 2
    assert s.swap_summary == "+2 Duress, −2 Go for the Throat"
    adds = [b for b in frame.deckbuild_badges if b.action == "add"]
    cuts = [b for b in frame.deckbuild_badges if b.action == "cut"]
    assert len(adds) == 1 and adds[0].delta == 2 and adds[0].reason == "Better vs control meta"
    assert len(cuts) == 1 and cuts[0].delta == -2 and cuts[0].reason == "Trim dead removal"

    # 2. 100-card Brawl tuning diff
    target_100 = {401: 1, 402: 60, 901: 39}
    current_100 = {403: 1, 402: 60, 901: 39}
    f_brawl = build_constructed_diff_overlay_frame(
        target_100,
        current_100,
        deck_name="Crucias Brawl",
        card_names={401: "Thoughtseize", 402: "Brawl Staples", 403: "Slow Flex", 901: "Mountain"},
    )
    assert f_brawl.deckbuild_summary is not None
    assert f_brawl.deckbuild_summary.variant == "constructed"
    assert f_brawl.deckbuild_summary.target_total == 100
    assert f_brawl.deckbuild_summary.current_total == 100
    assert f_brawl.deckbuild_summary.swap_summary == "+1 Thoughtseize, −1 Slow Flex"

    # 3. Control: already matching target 60-card list
    f_matched = build_constructed_diff_overlay_frame(
        target_60,
        target_60,
        deck_name="Dimir Midrange",
        card_names=names,
    )
    assert f_matched.deckbuild_summary is not None
    assert f_matched.deckbuild_summary.to_add == 0
    assert f_matched.deckbuild_summary.to_cut == 0
    assert f_matched.deckbuild_summary.swap_summary == "No changes — Matches target 60"
    assert f_matched.banner is not None
    assert f_matched.banner.accent == "green"
    assert "Ready" in f_matched.banner.title
