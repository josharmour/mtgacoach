"""Tests for src/arenamcp/overlay_cues.py structured and text-based match cue extraction."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum

from arenamcp.overlay_cues import (
    advance_match_overlay_frame,
    build_match_overlay_frame,
    detect_opponent_crackback_danger,
    reattach_match_overlay_positions,
)
from arenamcp.overlay_models import (
    OverlayDecisionChip,
    OverlayPoint,
    OverlayRect,
    OverlayStatusPill,
)


def _sample_game_state(
    *,
    opponent_life: int = 12,
    stack: list[dict] | None = None,
    pending_decision: str = "",
    pending_selection_objects: list[dict] | None = None,
) -> dict:
    return {
        "local_seat_id": 1,
        "players": [
            {"seat_id": 1, "is_local": True, "life_total": 18},
            {"seat_id": 2, "is_local": False, "life_total": opponent_life},
        ],
        "zones": {
            "my_hand": [
                {
                    "instance_id": 101,
                    "grp_id": 1001,
                    "name": "Mountain",
                    "type_line": "Basic Land - Mountain",
                    "owner_seat_id": 1,
                },
                {
                    "instance_id": 102,
                    "grp_id": 1002,
                    "name": "Lightning Strike",
                    "type_line": "Instant",
                    "owner_seat_id": 1,
                },
                {
                    "instance_id": 103,
                    "grp_id": 1003,
                    "name": "Cancel",
                    "type_line": "Instant",
                    "owner_seat_id": 1,
                },
                {
                    "instance_id": 104,
                    "grp_id": 1004,
                    "name": "Shock",
                    "type_line": "Instant",
                    "owner_seat_id": 1,
                },
                {
                    "instance_id": 105,
                    "grp_id": 1005,
                    "name": "Boon of the Wish-Giver",
                    "type_line": "Sorcery",
                    "owner_seat_id": 1,
                },
            ],
            "battlefield": [
                {
                    "instance_id": 201,
                    "grp_id": 2001,
                    "name": "Monastery Swiftspear",
                    "type_line": "Creature - Human Monk",
                    "controller_seat_id": 1,
                    "owner_seat_id": 1,
                    "power": 3,
                    "toughness": 3,
                },
                {
                    "instance_id": 202,
                    "grp_id": 2002,
                    "name": "Shock Trooper",
                    "type_line": "Creature - Human Soldier",
                    "controller_seat_id": 1,
                    "owner_seat_id": 1,
                    "power": 2,
                    "toughness": 2,
                },
                {
                    "instance_id": 203,
                    "grp_id": 2003,
                    "name": "Short Sword",
                    "type_line": "Artifact - Equipment",
                    "controller_seat_id": 1,
                    "owner_seat_id": 1,
                },
                {
                    "instance_id": 204,
                    "grp_id": 2004,
                    "name": "Giant Wall",
                    "type_line": "Creature - Wall",
                    "controller_seat_id": 1,
                    "owner_seat_id": 1,
                    "power": 5,
                    "toughness": 5,
                },
                {
                    "instance_id": 205,
                    "grp_id": 2005,
                    "name": "Chump Token",
                    "type_line": "Creature - Soldier",
                    "controller_seat_id": 1,
                    "owner_seat_id": 1,
                    "power": 1,
                    "toughness": 1,
                },
                {
                    "instance_id": 301,
                    "grp_id": 3001,
                    "name": "Sheoldred, the Apocalypse",
                    "type_line": "Legendary Creature - Phyrexian Praetor",
                    "controller_seat_id": 2,
                    "owner_seat_id": 2,
                    "power": 4,
                    "toughness": 5,
                    "is_attacking": True,
                },
                {
                    "instance_id": 302,
                    "grp_id": 3002,
                    "name": "Grizzly Bears",
                    "type_line": "Creature - Bear",
                    "controller_seat_id": 2,
                    "owner_seat_id": 2,
                    "power": 2,
                    "toughness": 2,
                    "is_attacking": True,
                },
                {
                    "instance_id": 303,
                    "grp_id": 3003,
                    "name": "Jace, the Mind Sculptor",
                    "type_line": "Legendary Planeswalker - Jace",
                    "controller_seat_id": 2,
                    "owner_seat_id": 2,
                },
            ],
            "stack": stack or [],
            "command": [],
        },
        "pending_decision": pending_decision,
        "pending_selection_objects": pending_selection_objects or [],
    }


class _FakeActionKind(Enum):
    CAST_SPELL = "cast_spell"
    DECLARE_ATTACKERS = "declare_attackers"
    DECLARE_BLOCKERS = "declare_blockers"


@dataclass
class _FakeActionObj:
    action_type: _FakeActionKind
    card_name: str = ""
    target_names: list[str] = field(default_factory=list)
    attacker_instance_ids: list[int] = field(default_factory=list)
    blocker_instance_assignments: dict[int, int] = field(default_factory=dict)
    reasoning: str = ""


def test_structured_cast_spell_with_bridge_rects_and_hand_index():
    gs = _sample_game_state()
    action = _FakeActionObj(
        action_type=_FakeActionKind.CAST_SPELL,
        card_name="Lightning Strike",
        target_names=["Sheoldred, the Apocalypse"],
        reasoning="Deal 3 damage to Sheoldred before combat.",
    )
    positions = {
        "ok": True,
        "screen_w": 1920,
        "screen_h": 1080,
        "cards": [
            {
                "instance_id": 102,
                "grp_id": 1002,
                "zone": "Hand",
                "nx": 0.35,
                "ny": 0.84,
                "nw": 0.08,
                "nh": 0.14,
            },
            {
                "instance_id": 301,
                "grp_id": 3001,
                "zone": "Battlefield",
                "nx": 0.55,
                "ny": 0.28,
                "nw": 0.09,
                "nh": 0.14,
            },
        ],
    }
    frame = build_match_overlay_frame(
        gs,
        structured_actions=[action],
        source="auto_mode",
        card_positions=positions,
        seq=5,
    )
    assert frame.mode == "match"
    assert frame.geometry_source == "bridge"
    assert frame.screen_size == (1920, 1080)
    assert len(frame.match_highlights) == 2

    src_hl = frame.match_highlights[0]
    assert src_hl.instance_id == 102
    assert src_hl.label == "CAST"
    assert src_hl.source == "auto"
    assert src_hl.hand_index == 1 and src_hl.hand_total == 5
    assert src_hl.rect == OverlayRect(0.35, 0.84, 0.08, 0.14)

    tgt_hl = frame.match_highlights[1]
    assert tgt_hl.instance_id == 301 and tgt_hl.label == "TARGET"

    assert len(frame.match_arrows) == 1
    arrow = frame.match_arrows[0]
    assert arrow.kind == "target"
    assert arrow.from_instance_id == 102
    assert arrow.to_instance_id == 301
    assert arrow.label == "3 dmg"
    assert arrow.from_rect is not None and arrow.to_rect is not None
    assert frame.match_callouts[0].card == "Lightning Strike"
    assert frame.match_callouts[0].target == "Sheoldred, the Apocalypse"


def test_structured_declare_attackers_lethal_and_planeswalker_target():
    gs = _sample_game_state(opponent_life=5)
    positions = {
        "cards": [
            {"instance_id": 201, "nx": 0.30, "ny": 0.55, "nw": 0.08, "nh": 0.12},
            {"instance_id": 202, "nx": 0.40, "ny": 0.55, "nw": 0.08, "nh": 0.12},
        ],
        "anchors": {"opponent_face": {"nx": 0.50, "ny": 0.10}},
    }
    action = {
        "action_type": "declare_attackers",
        "attacker_instance_ids": [201, 202],
    }
    frame = build_match_overlay_frame(gs, structured_actions=action, card_positions=positions)
    assert len(frame.match_arrows) == 2
    assert all(a.kind == "attack" and a.to_anchor == "opponent_face" for a in frame.match_arrows)
    assert all(a.label == "LETHAL" for a in frame.match_arrows)
    assert all(a.to_point == OverlayPoint(0.50, 0.10) for a in frame.match_arrows)

    # Attacking a planeswalker draws an arrow to the planeswalker instance
    pw_action = {
        "action_type": "declare_attackers",
        "attacker_names": ["Monastery Swiftspear"],
        "attacker_targets": {"Monastery Swiftspear": "Jace, the Mind Sculptor"},
    }
    pw_frame = build_match_overlay_frame(gs, structured_actions=pw_action)
    assert pw_frame.match_arrows[0].to_instance_id == 303
    assert pw_frame.match_arrows[0].to_anchor == ""
    assert pw_frame.match_arrows[0].label == "3 dmg"


def test_structured_declare_blockers_eat_trade_and_chump_tags():
    gs = _sample_game_state()
    action = _FakeActionObj(
        action_type=_FakeActionKind.DECLARE_BLOCKERS,
        blocker_instance_assignments={
            204: 302,  # 5/5 blocks 2/2 -> EAT
            202: 302,  # 2/2 blocks 2/2 -> TRADE
            205: 301,  # 1/1 blocks 4/5 -> CHUMP
        },
    )
    frame = build_match_overlay_frame(gs, structured_actions=[action])
    by_from = {a.from_instance_id: a for a in frame.match_arrows}
    assert by_from[204].label == "EAT"
    assert by_from[202].label == "TRADE"
    assert by_from[205].label == "CHUMP"
    assert all(h.label == "BLOCK" for h in frame.match_highlights)


def test_structured_play_land_equip_cycle_scry_surveil_discard_and_mulligan():
    gs = _sample_game_state(
        pending_decision="Surveil",
        pending_selection_objects=[
            {"instance_id": 901, "grp_id": 9001, "name": "Island", "owner_seat_id": 1},
        ],
    )
    f_land = build_match_overlay_frame(
        gs, structured_actions={"action_type": "play_land", "card_name": "Mountain"}
    )
    assert f_land.match_highlights[0].label == "PLAY LAND"
    assert f_land.match_highlights[0].hand_index == 0

    f_equip = build_match_overlay_frame(
        gs,
        structured_actions={
            "action_type": "equip",
            "card_name": "Short Sword",
            "target_names": ["Monastery Swiftspear"],
        },
    )
    assert f_equip.match_highlights[0].label == "EQUIP"
    assert f_equip.match_arrows[0].from_instance_id == 203
    assert f_equip.match_arrows[0].to_instance_id == 201

    f_cycle = build_match_overlay_frame(
        gs,
        structured_actions={"action_type": "cycle", "card_name": "Boon of the Wish-Giver"},
    )
    assert f_cycle.match_highlights[0].label == "CYCLE"

    f_surveil = build_match_overlay_frame(
        gs,
        structured_actions={
            "action_type": "surveil",
            "select_card_names": ["Island"],
            "scry_position": "graveyard",
        },
    )
    assert f_surveil.match_highlights[0].label == "SURVEIL GY"

    f_discard = build_match_overlay_frame(
        gs,
        structured_actions={"action_type": "discard", "select_card_names": ["Mountain"]},
    )
    assert f_discard.match_highlights[0].label == "DISCARD"

    f_mull = build_match_overlay_frame(
        gs,
        structured_actions={"action_type": "mulligan_keep", "bottom_cards": ["Mountain"]},
    )
    assert f_mull.match_highlights[0].label == "BOTTOM"
    assert f_mull.match_callouts[0].card == "Keep Hand"


def test_text_fallback_longest_match_prevents_substring_false_positive():
    gs = _sample_game_state()
    # "Shock Trooper" must NOT match "Shock" in hand!
    frame = build_match_overlay_frame(
        gs,
        advice_text="Attack with Shock Trooper and Monastery Swiftspear.",
    )
    assert frame.geometry_source == "callout"
    names = {h.name for h in frame.match_highlights}
    assert names == {"Shock Trooper", "Monastery Swiftspear"}
    assert "Shock" not in names
    assert all(h.label == "ATTACK" for h in frame.match_highlights)
    assert len(frame.match_arrows) == 2


def test_text_fallback_verb_patterns_and_counter_stack():
    gs = _sample_game_state(
        stack=[{"instance_id": 401, "grp_id": 4001, "name": "Wrath of God", "controller_seat_id": 2}]
    )
    f_counter = build_match_overlay_frame(gs, advice_text="Counter Wrath of God with Cancel.")
    assert any(h.name == "Cancel" and h.label == "COUNTER" for h in f_counter.match_highlights)
    assert any(h.name == "Wrath of God" and h.label == "TARGET" for h in f_counter.match_highlights)
    assert f_counter.match_arrows[0].from_instance_id == 103
    assert f_counter.match_arrows[0].to_instance_id == 401

    f_block = build_match_overlay_frame(gs, advice_text="Block Grizzly Bears with Giant Wall.")
    assert f_block.match_highlights[0].name == "Giant Wall"
    assert f_block.match_highlights[0].label == "BLOCK"
    assert f_block.match_arrows[0].kind == "block"
    assert f_block.match_arrows[0].label == "EAT"

    f_target = build_match_overlay_frame(
        gs, advice_text="Target Sheoldred, the Apocalypse with Lightning Strike for 3 dmg."
    )
    assert f_target.match_arrows[0].from_instance_id == 102
    assert f_target.match_arrows[0].to_instance_id == 301
    assert f_target.match_arrows[0].label == "3 dmg"

    f_bottom = build_match_overlay_frame(gs, advice_text="Put Mountain on the bottom.")
    assert f_bottom.match_highlights[0].label == "BOTTOM"


def test_text_fallback_keep_in_hand_does_not_trigger_mulligan_on_normal_turn():
    gs = _sample_game_state(pending_decision="")
    frame = build_match_overlay_frame(gs, advice_text="Keep Lightning Strike in hand for their threat.")
    assert all(c.kind != "mulligan" for c in frame.match_callouts)
    assert all(h.role != "keep" for h in frame.match_highlights)
    assert any(h.name == "Lightning Strike" for h in frame.match_highlights)

    # Explicit mulligan decision still works cleanly
    mull_gs = _sample_game_state(pending_decision="Mulligan")
    mull_frame = build_match_overlay_frame(mull_gs, advice_text="Keep this hand.")
    assert any(c.kind == "mulligan" and c.card == "Keep Hand" for c in mull_frame.match_callouts)
    assert all(h.label == "KEEP" for h in mull_frame.match_highlights)


def test_text_fallback_burn_swap_and_trailing_with_clause_precision():
    gs = _sample_game_state()

    # Object-first "Burn <target> with <source>" maps source -> target cleanly
    f_burn = build_match_overlay_frame(
        gs, advice_text="Burn Sheoldred, the Apocalypse with Lightning Strike."
    )
    assert f_burn.match_arrows[0].from_instance_id == 102
    assert f_burn.match_arrows[0].to_instance_id == 301
    assert any(h.instance_id == 102 and h.label == "CAST" for h in f_burn.match_highlights)
    assert any(h.instance_id == 301 and h.label == "TARGET" for h in f_burn.match_highlights)

    # Trailing "with open mana" must NOT swap source and target
    f_trail = build_match_overlay_frame(
        gs, advice_text="Cast Lightning Strike to kill Sheoldred, the Apocalypse with open mana."
    )
    assert f_trail.match_arrows[0].from_instance_id == 102
    assert f_trail.match_arrows[0].to_instance_id == 301
    assert any(h.instance_id == 102 and h.label == "CAST" for h in f_trail.match_highlights)
    assert any(h.instance_id == 301 and h.label == "TARGET" for h in f_trail.match_highlights)

    # Trailing "with ease" on "<blocker> blocks <attacker> with ease" must NOT swap blocker/attacker
    f_block_trail = build_match_overlay_frame(gs, advice_text="Giant Wall blocks Grizzly Bears with ease.")
    assert f_block_trail.match_arrows[0].from_instance_id == 204
    assert f_block_trail.match_arrows[0].to_instance_id == 302
    assert f_block_trail.match_arrows[0].label == "EAT"


def test_clutter_cap_and_empty_input():
    gs = _sample_game_state()
    assert build_match_overlay_frame(gs, advice_text="").mode == "none"

    many_actions = [
        {
            "action_type": "cast_spell",
            "card_name": "Lightning Strike",
            "target_names": ["Sheoldred, the Apocalypse"],
        },
        {"action_type": "play_land", "card_name": "Mountain"},
        {"action_type": "cast_spell", "card_name": "Shock", "target_names": ["Grizzly Bears"]},
        {"action_type": "declare_attackers", "attacker_instance_ids": [201, 202, 204, 205]},
    ]
    capped = build_match_overlay_frame(
        gs,
        structured_actions=many_actions,
        max_highlights=3,
        max_arrows=2,
        max_callouts=2,
    )
    assert len(capped.match_highlights) <= 3
    assert len(capped.match_arrows) <= 2
    assert len(capped.match_callouts) <= 2


def test_land_detection_from_types_and_basic_names_never_emits_cast():
    gs = {
        "local_seat_id": 1,
        "players": [
            {"seat_id": 1, "is_local": True, "life_total": 20},
            {"seat_id": 2, "is_local": False, "life_total": 20},
        ],
        "zones": {
            "my_hand": [
                # Snapshot uses "types" (not "card_types" / "type_line")
                {
                    "instance_id": 11,
                    "grp_id": 1101,
                    "name": "Blood Crypt",
                    "types": ["CardType_Land"],
                    "owner_seat_id": 1,
                },
                # Basic land with NO type metadata at all
                {
                    "instance_id": 12,
                    "grp_id": 1102,
                    "name": "Swamp",
                    "owner_seat_id": 1,
                },
                # Snow-Covered basic land with NO type metadata
                {
                    "instance_id": 13,
                    "grp_id": 1103,
                    "name": "Snow-Covered Island",
                    "owner_seat_id": 1,
                },
                # Wastes with NO type metadata
                {
                    "instance_id": 14,
                    "grp_id": 1104,
                    "name": "Wastes",
                    "owner_seat_id": 1,
                },
                # Non-land spell in same hand
                {
                    "instance_id": 15,
                    "grp_id": 1105,
                    "name": "Crucias, Titan of the Waves",
                    "types": ["CardType_Creature"],
                    "owner_seat_id": 1,
                },
                # Land with cycling
                {
                    "instance_id": 16,
                    "grp_id": 1106,
                    "name": "Savai Triome",
                    "types": ["CardType_Land"],
                    "owner_seat_id": 1,
                },
                # MDFC spell-land (front face Sorcery) -> casting front face is still CAST
                {
                    "instance_id": 17,
                    "grp_id": 1107,
                    "name": "Shatterskull Smashing // Shatterskull, the Hammer Pass",
                    "type_line": "Sorcery // Land",
                    "card_types": ["CardType_Sorcery"],
                    "owner_seat_id": 1,
                },
                # Removal spell for multi-mention targeted clause
                {
                    "instance_id": 18,
                    "grp_id": 1108,
                    "name": "Fatal Push",
                    "type_line": "Instant",
                    "owner_seat_id": 1,
                },
            ],
            "battlefield": [
                {
                    "instance_id": 301,
                    "grp_id": 3001,
                    "name": "Sheoldred, the Apocalypse",
                    "type_line": "Legendary Creature - Phyrexian Praetor",
                    "controller_seat_id": 2,
                    "owner_seat_id": 2,
                },
            ],
            "stack": [],
            "command": [],
        },
    }

    # 1. Free-text advice with "cast" in the same sentence AND same clause
    for text in (
        "Play Swamp, then cast Crucias, Titan of the Waves.",
        "Play Swamp and cast Crucias, Titan of the Waves.",
        "Cast Swamp.",
    ):
        frame = build_match_overlay_frame(gs, advice_text=text)
        swamp_hl = next(h for h in frame.match_highlights if h.name == "Swamp")
        assert swamp_hl.label == "PLAY LAND", f"failed on {text!r}"
        swamp_co = next(c for c in frame.match_callouts if c.card == "Swamp")
        assert swamp_co.kind == "play_land", f"failed on {text!r}"
        if "Crucias" in text:
            crucias_hl = next(h for h in frame.match_highlights if h.name == "Crucias, Titan of the Waves")
            assert crucias_hl.label == "CAST"
            crucias_co = next(c for c in frame.match_callouts if c.card == "Crucias, Titan of the Waves")
            assert crucias_co.kind == "cast"

    # 2. Land via "types" field, Snow-Covered basic, and Wastes
    for land_name in ("Blood Crypt", "Snow-Covered Island", "Wastes"):
        f = build_match_overlay_frame(gs, advice_text=f"Play {land_name}.")
        assert f.match_highlights[0].label == "PLAY LAND"
        assert f.match_callouts[0].kind == "play_land"

    # 3. Structured action mistakenly using action_type="cast_spell" / "play" on a land -> PLAY LAND
    f_bad_cast = build_match_overlay_frame(
        gs, structured_actions={"action_type": "cast_spell", "card_name": "Swamp"}
    )
    assert f_bad_cast.match_highlights[0].label == "PLAY LAND"
    assert f_bad_cast.match_callouts[0].kind == "play_land"

    f_play_nonbasic = build_match_overlay_frame(
        gs, structured_actions={"action_type": "play", "card_name": "Blood Crypt"}
    )
    assert f_play_nonbasic.match_highlights[0].label == "PLAY LAND"
    assert f_play_nonbasic.match_callouts[0].kind == "play_land"

    # 4. Cycling / activating a land still preserves CYCLE / ACTIVATE
    f_cycle_land = build_match_overlay_frame(
        gs, structured_actions={"action_type": "cycle", "card_name": "Savai Triome"}
    )
    assert f_cycle_land.match_highlights[0].label == "CYCLE"
    assert f_cycle_land.match_callouts[0].kind == "cycle"

    f_act_land = build_match_overlay_frame(
        gs, structured_actions={"action_type": "activate_ability", "card_name": "Swamp"}
    )
    assert f_act_land.match_highlights[0].label == "ACTIVATE"

    # 5. Play land + targeted removal in same clause -> land is PLAY LAND, spell is CAST -> TARGET
    f_combo = build_match_overlay_frame(
        gs,
        advice_text="Play Swamp and cast Fatal Push targeting Sheoldred, the Apocalypse.",
    )
    by_name = {h.name: h for h in f_combo.match_highlights}
    assert by_name["Swamp"].label == "PLAY LAND"
    assert by_name["Fatal Push"].label == "CAST"
    assert by_name["Sheoldred, the Apocalypse"].label == "TARGET"
    assert any(c.card == "Swamp" and c.kind == "play_land" for c in f_combo.match_callouts)

    # 6. Single-mention land + opponent/face word in targeted clause must NOT emit CAST
    f_face_land = build_match_overlay_frame(gs, advice_text="Play Swamp to kill opponent's threat next turn.")
    assert f_face_land.match_highlights[0].label == "PLAY LAND"
    assert f_face_land.match_callouts[0].kind == "play_land"

    # 7. Control: MDFC spell-land cast as front-face sorcery stays CAST
    f_mdfc = build_match_overlay_frame(gs, advice_text="Cast Shatterskull Smashing.")
    assert f_mdfc.match_highlights[0].label == "CAST"
    assert f_mdfc.match_callouts[0].kind == "cast"

    # 8. Control: explicit non-land type_line overrides basic-name fallback
    non_land_gs = {
        "local_seat_id": 1,
        "zones": {
            "my_hand": [
                {
                    "instance_id": 99,
                    "grp_id": 999,
                    "name": "Swamp",
                    "type_line": "Instant",
                    "owner_seat_id": 1,
                }
            ]
        },
    }
    f_ctrl = build_match_overlay_frame(non_land_gs, advice_text="Cast Swamp.")
    assert f_ctrl.match_highlights[0].label == "CAST"
    assert f_ctrl.match_callouts[0].kind == "cast"


def test_short_legendary_names_command_zone_multipart_then_and_target_spells():
    gs = {
        "match_id": "m-brawl-1",
        "game_number": 1,
        "local_seat_id": 1,
        "turn": {"turn_number": 3, "phase": "Phase_Main1", "step": ""},
        "players": [
            {"seat_id": 1, "is_local": True, "life_total": 25},
            {"seat_id": 2, "is_local": False, "life_total": 20},
        ],
        "zones": {
            "my_hand": [
                {"instance_id": 101, "grp_id": 1001, "name": "Mountain", "owner_seat_id": 1},
                {
                    "instance_id": 102,
                    "grp_id": 1002,
                    "name": "Shock",
                    "type_line": "Instant",
                    "owner_seat_id": 1,
                },
                {
                    "instance_id": 103,
                    "grp_id": 1003,
                    "name": "Burst Lightning",
                    "type_line": "Instant",
                    "owner_seat_id": 1,
                },
                {
                    "instance_id": 104,
                    "grp_id": 1004,
                    "name": "Boltwave",
                    "type_line": "Sorcery",
                    "owner_seat_id": 1,
                },
            ],
            "battlefield": [
                {
                    "instance_id": 301,
                    "grp_id": 3001,
                    "name": "Najeela, the Blade-Blossom",
                    "type_line": "Legendary Creature - Human Warrior",
                    "controller_seat_id": 2,
                    "owner_seat_id": 2,
                    "power": 3,
                    "toughness": 2,
                },
                {
                    "instance_id": 302,
                    "grp_id": 3002,
                    "name": "Optimistic Scavenger",
                    "type_line": "Creature - Human Scout",
                    "controller_seat_id": 2,
                    "owner_seat_id": 2,
                    "power": 1,
                    "toughness": 1,
                },
            ],
            "stack": [],
            "command_zone": [
                {
                    "instance_id": 501,
                    "grp_id": 5001,
                    "name": "Crucias, Titan of the Waves",
                    "type_line": "Legendary Creature - Dragon",
                    "owner_seat_id": 1,
                    "controller_seat_id": 1,
                },
            ],
        },
    }

    # 1. Short legendary name + Command Zone + "then" multipart split
    for text in (
        "Play Mountain then cast Crucias.",
        "Play Mountain, then cast Crucias.",
        "Play Mountain and then cast Crucias.",
    ):
        frame = build_match_overlay_frame(gs, advice_text=text)
        by_name = {h.name: h for h in frame.match_highlights}
        assert "Mountain" in by_name and by_name["Mountain"].label == "PLAY LAND"
        assert "Crucias, Titan of the Waves" in by_name
        assert by_name["Crucias, Titan of the Waves"].label == "CAST"
        assert by_name["Crucias, Titan of the Waves"].zone == "Command"
        assert any(c.kind == "play_land" and c.card == "Mountain" for c in frame.match_callouts)
        assert any(c.kind == "cast" and c.card == "Crucias, Titan of the Waves" for c in frame.match_callouts)

    # 2. Multipart "Play Mountain, then cast Shock on Najeela"
    f_multi_tgt = build_match_overlay_frame(gs, advice_text="Play Mountain, then cast Shock on Najeela.")
    by_name = {h.name: h for h in f_multi_tgt.match_highlights}
    assert by_name["Mountain"].label == "PLAY LAND"
    assert by_name["Shock"].label == "CAST"
    assert by_name["Najeela, the Blade-Blossom"].label == "TARGET"
    assert len(f_multi_tgt.match_arrows) == 1
    assert f_multi_tgt.match_arrows[0].from_instance_id == 102
    assert f_multi_tgt.match_arrows[0].to_instance_id == 301

    # 3. Bare "<SpellInHand> <TargetPermanent>" (no explicit "cast"/"target" verb)
    f_bare1 = build_match_overlay_frame(gs, advice_text="Burst Lightning their Optimistic Scavenger.")
    assert any(h.instance_id == 103 and h.label == "CAST" for h in f_bare1.match_highlights)
    assert any(h.instance_id == 302 and h.label == "TARGET" for h in f_bare1.match_highlights)
    assert f_bare1.match_arrows[0].from_instance_id == 103
    assert f_bare1.match_arrows[0].to_instance_id == 302
    assert f_bare1.match_callouts[0].card == "Burst Lightning"
    assert f_bare1.match_callouts[0].target == "Optimistic Scavenger"

    f_bare2 = build_match_overlay_frame(gs, advice_text="Shock Najeela.")
    assert any(h.instance_id == 102 and h.label == "CAST" for h in f_bare2.match_highlights)
    assert any(h.instance_id == 301 and h.label == "TARGET" for h in f_bare2.match_highlights)
    assert f_bare2.match_arrows[0].from_instance_id == 102
    assert f_bare2.match_arrows[0].to_instance_id == 301

    # 4. Expanded target verbs ("clear", "answer", "snipe", "pick off", "take out")
    for text, src_id, tgt_id in (
        ("Clear Najeela with Shock.", 102, 301),
        ("Snipe Optimistic Scavenger with Burst Lightning.", 103, 302),
        ("Pick off Najeela with Shock.", 102, 301),
        ("Take out Optimistic Scavenger with Burst Lightning.", 103, 302),
        ("Answer Najeela with Shock.", 102, 301),
    ):
        f_v = build_match_overlay_frame(gs, advice_text=text)
        assert f_v.match_arrows and f_v.match_arrows[0].from_instance_id == src_id, text
        assert f_v.match_arrows[0].to_instance_id == tgt_id, text

    # 5. Control: card title "Shock" must NOT false-trigger targeting on "Discard Shock."
    f_disc = build_match_overlay_frame(gs, advice_text="Discard Shock.")
    assert f_disc.match_highlights[0].name == "Shock"
    assert f_disc.match_highlights[0].label == "DISCARD"
    assert f_disc.match_arrows == ()

    # 6. Single-card spell-to-opponent-face
    for text, expected_id, expected_name in (
        ("Cast Boltwave at opponent.", 104, "Boltwave"),
        ("Shock face.", 102, "Shock"),
        ("Burst Lightning them.", 103, "Burst Lightning"),
        ("Boltwave opponent.", 104, "Boltwave"),
    ):
        f_face = build_match_overlay_frame(gs, advice_text=text)
        assert any(h.instance_id == expected_id and h.label == "CAST" for h in f_face.match_highlights), text
        assert len(f_face.match_arrows) == 1, text
        assert f_face.match_arrows[0].kind == "target"
        assert f_face.match_arrows[0].from_instance_id == expected_id
        assert f_face.match_arrows[0].to_anchor == "opponent_face"
        assert any(
            c.kind == "cast" and c.card == expected_name and c.target == "Opponent"
            for c in f_face.match_callouts
        ), text

    # 7. SelectTargetsReq context emits target highlight AND curved target arrow from source
    sel_gs = {
        **gs,
        "pending_decision": "Select Targets",
        "decision_context": {
            "type": "target_selection",
            "source_card": "Shock",
            "source_id": 401,
        },
        "zones": {
            **gs["zones"],
            "stack": [
                {
                    "instance_id": 401,
                    "grp_id": 1002,
                    "name": "Shock",
                    "type_line": "Instant",
                    "owner_seat_id": 1,
                    "controller_seat_id": 1,
                }
            ],
        },
    }
    f_sel = build_match_overlay_frame(sel_gs, advice_text="Target Najeela.")
    assert any(h.instance_id == 301 and h.label == "TARGET" for h in f_sel.match_highlights)
    assert len(f_sel.match_arrows) == 1
    assert f_sel.match_arrows[0].kind == "target"
    assert f_sel.match_arrows[0].from_instance_id == 401
    assert f_sel.match_arrows[0].to_instance_id == 301


def test_passive_mentions_and_deferred_negated_clauses_filtered():
    gs = _sample_game_state()
    gs["zones"]["my_hand"].extend(
        [
            {
                "instance_id": 106,
                "grp_id": 1006,
                "name": "Caldera Breaker",
                "type_line": "Creature - Elemental",
                "owner_seat_id": 1,
            },
            {
                "instance_id": 107,
                "grp_id": 1007,
                "name": "Hold the Line",
                "type_line": "Instant",
                "owner_seat_id": 1,
            },
        ]
    )

    # 1. Reported live regression: "Play Mountain. Hold Caldera Breaker for next turn" (and variants)
    for text in (
        "Play Mountain. Hold Caldera Breaker for next turn.",
        "Play Mountain; hold Caldera Breaker for next turn.",
        "Play Mountain, hold Caldera Breaker for next turn.",
        "Play Mountain and hold Caldera Breaker for next turn.",
        "Play Mountain; don't cast Caldera Breaker.",
        "Play Mountain; do not play Caldera Breaker.",
        "Play Mountain; avoid casting Caldera Breaker into open mana.",
        "Play Mountain instead of casting Caldera Breaker.",
        "Play Mountain; save Caldera Breaker for later.",
        "Play Mountain to cast Caldera Breaker next turn.",
        "Play Mountain. Caldera Breaker is strong once you hit four mana.",
    ):
        frame = build_match_overlay_frame(gs, advice_text=text)
        assert frame.mode == "match", text
        assert [(h.name, h.label) for h in frame.match_highlights] == [("Mountain", "PLAY LAND")], text
        assert [(c.kind, c.card) for c in frame.match_callouts] == [("play_land", "Mountain")], text
        assert frame.match_arrows == (), text

    # 2. Standalone deferred / negated clauses emit zero false action or card highlights
    for text in (
        "Don't cast Lightning Strike.",
        "Do not play Caldera Breaker yet.",
        "Avoid casting Shock into open mana.",
        "Don't block Grizzly Bears with Giant Wall.",
        "Hold Caldera Breaker for next turn.",
        "Save Lightning Strike for later.",
    ):
        frame = build_match_overlay_frame(gs, advice_text=text)
        assert frame.mode == "none", text
        assert frame.match_highlights == (), text
        assert frame.match_callouts == (), text
        assert frame.match_arrows == (), text

    # 3. Concrete attack/mulligan cues also drop passive "mention" cues from other sentences
    f_atk = build_match_overlay_frame(
        gs,
        advice_text="Attack with Monastery Swiftspear. Sheoldred, the Apocalypse is a concern on the crackback.",
    )
    assert [(h.name, h.label) for h in f_atk.match_highlights] == [("Monastery Swiftspear", "ATTACK")]
    assert all(c.kind != "mention" for c in f_atk.match_callouts)

    mull_gs = _sample_game_state(pending_decision="Mulligan")
    f_mull = build_match_overlay_frame(mull_gs, advice_text="Mulligan this hand; Mountain alone is too slow.")
    assert f_mull.match_highlights == ()
    assert [(c.kind, c.card) for c in f_mull.match_callouts] == [("mulligan", "Mulligan")]

    # 4. Negative control: purely passive mention with NO concrete action retains CARD mention
    f_passive = build_match_overlay_frame(gs, advice_text="Caldera Breaker is your top-end payoff here.")
    assert f_passive.mode == "match"
    assert [(h.name, h.role, h.label) for h in f_passive.match_highlights] == [
        ("Caldera Breaker", "mention", "CARD")
    ]
    assert [(c.kind, c.card) for c in f_passive.match_callouts] == [("mention", "Caldera Breaker")]

    # 5. Control: card name starting with "Hold" is never split or falsely suppressed
    f_hold_card = build_match_overlay_frame(gs, advice_text="Play Mountain and cast Hold the Line.")
    by_name = {h.name: h.label for h in f_hold_card.match_highlights}
    assert by_name == {"Mountain": "PLAY LAND", "Hold the Line": "CAST"}


def test_multipart_step_numbering_structured_free_text_and_single_step_controls():
    gs = _sample_game_state()

    # 1. Structured 3-step sequence: Mountain (1) -> Lightning Strike + Sheoldred (2) -> Swiftspear (3)
    actions = [
        {"action_type": "play_land", "card_name": "Mountain"},
        {
            "action_type": "cast_spell",
            "card_name": "Lightning Strike",
            "target_names": ["Sheoldred, the Apocalypse"],
            "reasoning": "Deal 3 damage to Sheoldred.",
        },
        {"action_type": "declare_attackers", "attacker_instance_ids": [201]},
    ]
    f_struct = build_match_overlay_frame(gs, structured_actions=actions)
    by_name = {h.name: h for h in f_struct.match_highlights}
    assert by_name["Mountain"].step_index == 1
    assert by_name["Mountain"].is_active_step is True
    assert by_name["Lightning Strike"].step_index == 2
    assert by_name["Lightning Strike"].is_active_step is False
    # Target highlight shares its source action's step_index!
    assert by_name["Sheoldred, the Apocalypse"].step_index == 2
    assert by_name["Sheoldred, the Apocalypse"].is_active_step is False
    assert by_name["Monastery Swiftspear"].step_index == 3
    assert by_name["Monastery Swiftspear"].is_active_step is False

    arrows_by_kind = {a.kind: a for a in f_struct.match_arrows}
    assert arrows_by_kind["target"].step_index == 2
    assert arrows_by_kind["target"].is_active_step is False
    assert arrows_by_kind["attack"].step_index == 3
    assert arrows_by_kind["attack"].is_active_step is False

    # 2. Free-form 3-step sequence with short legendary name
    f_text = build_match_overlay_frame(
        gs,
        advice_text=(
            "Play Mountain, then cast Lightning Strike on Sheoldred, then attack with Monastery Swiftspear."
        ),
    )
    by_name_t = {h.name: h for h in f_text.match_highlights}
    assert by_name_t["Mountain"].step_index == 1 and by_name_t["Mountain"].is_active_step is True
    assert (
        by_name_t["Lightning Strike"].step_index == 2
        and by_name_t["Lightning Strike"].is_active_step is False
    )
    assert (
        by_name_t["Sheoldred, the Apocalypse"].step_index == 2
        and by_name_t["Sheoldred, the Apocalypse"].is_active_step is False
    )
    assert (
        by_name_t["Monastery Swiftspear"].step_index == 3
        and by_name_t["Monastery Swiftspear"].is_active_step is False
    )
    t_arrows = {a.kind: a for a in f_text.match_arrows}
    assert t_arrows["target"].step_index == 2 and t_arrows["target"].is_active_step is False
    assert t_arrows["attack"].step_index == 3 and t_arrows["attack"].is_active_step is False

    # 3. Control: single-step targeted cast keeps step_index=0, is_active_step=True
    f_single = build_match_overlay_frame(
        gs,
        structured_actions=[
            {
                "action_type": "cast_spell",
                "card_name": "Lightning Strike",
                "target_names": ["Sheoldred, the Apocalypse"],
            }
        ],
    )
    assert all(h.step_index == 0 and h.is_active_step is True for h in f_single.match_highlights)
    assert all(a.step_index == 0 and a.is_active_step is True for a in f_single.match_arrows)

    # 4. Control: single-step multi-attacker clause keeps step_index=0, is_active_step=True
    f_atk = build_match_overlay_frame(
        gs,
        advice_text="Attack with Monastery Swiftspear and Shock Trooper.",
    )
    assert len(f_atk.match_highlights) == 2
    assert all(h.step_index == 0 and h.is_active_step is True for h in f_atk.match_highlights)
    assert all(a.step_index == 0 and a.is_active_step is True for a in f_atk.match_arrows)


def test_advance_match_overlay_frame_renumbers_steps_and_reattach_preserves_phase5_fields():
    base_state = _sample_game_state()
    base_state["match_id"] = "m-steps-1"
    base_state["game_number"] = 1
    base_state["turn"] = {"turn_number": 3, "phase": "Phase_Main1", "step": "", "lands_played": 0}

    pill = OverlayStatusPill(label="Coach Ready", detail="Main 1 line", accent="cyan", state="active")
    warn = OverlayDecisionChip(
        kind="warning",
        label="⚠ OPP LETHAL ON CRACKBACK",
        detail="Hold 1 blocker",
        accent="crimson",
        placement="top_center",
    )
    dchip = OverlayDecisionChip(
        kind="pass", label="PASS", detail="Hold Cancel", accent="cyan", placement="bottom_right"
    )
    frame1 = build_match_overlay_frame(
        base_state,
        advice_text=(
            "Play Mountain, then cast Lightning Strike on Sheoldred, then attack with Monastery Swiftspear."
        ),
        cue_opacity=0.65,
        status_pill=pill,
        decision_chip=dchip,
        danger_chip=warn,
        seq=10,
    )
    assert [(h.name, h.step_index, h.is_active_step) for h in frame1.match_highlights] == [
        ("Mountain", 1, True),
        ("Lightning Strike", 2, False),
        ("Sheoldred, the Apocalypse", 2, False),
        ("Monastery Swiftspear", 3, False),
    ]

    # Step 1 completes: Mountain moves from Hand -> Battlefield
    after_land = {
        **base_state,
        "turn": {**base_state["turn"], "lands_played": 1},
        "zones": {
            **base_state["zones"],
            "my_hand": [c for c in base_state["zones"]["my_hand"] if c["instance_id"] != 101],
            "battlefield": [
                *base_state["zones"]["battlefield"],
                {
                    "instance_id": 101,
                    "grp_id": 1001,
                    "name": "Mountain",
                    "type_line": "Basic Land - Mountain",
                    "controller_seat_id": 1,
                    "owner_seat_id": 1,
                },
            ],
        },
    }
    frame2 = advance_match_overlay_frame(frame1, base_state, after_land, seq=11)
    assert frame2 is not None
    assert [(h.name, h.step_index, h.is_active_step) for h in frame2.match_highlights] == [
        ("Lightning Strike", 1, True),
        ("Sheoldred, the Apocalypse", 1, True),
        ("Monastery Swiftspear", 2, False),
    ]
    arrows2 = {a.kind: a for a in frame2.match_arrows}
    assert arrows2["target"].step_index == 1 and arrows2["target"].is_active_step is True
    assert arrows2["attack"].step_index == 2 and arrows2["attack"].is_active_step is False
    assert frame2.cue_opacity == 0.65
    assert frame2.status_pill == pill
    assert frame2.decision_chip == dchip
    assert frame2.danger_chip == warn

    # Reattach positions must preserve step_index, is_active_step, chips, pill, and cue_opacity!
    positions = {
        "ok": True,
        "screen_w": 1920,
        "screen_h": 1080,
        "cards": [
            {
                "instance_id": 102,
                "grp_id": 1002,
                "zone": "Hand",
                "nx": 0.35,
                "ny": 0.84,
                "nw": 0.08,
                "nh": 0.14,
            },
            {
                "instance_id": 301,
                "grp_id": 3001,
                "zone": "Battlefield",
                "nx": 0.55,
                "ny": 0.28,
                "nw": 0.09,
                "nh": 0.14,
            },
            {
                "instance_id": 201,
                "grp_id": 2001,
                "zone": "Battlefield",
                "nx": 0.30,
                "ny": 0.55,
                "nw": 0.08,
                "nh": 0.14,
            },
        ],
    }
    reattached = reattach_match_overlay_positions(frame2, after_land, card_positions=positions)
    assert reattached.geometry_source == "bridge"
    assert [(h.name, h.step_index, h.is_active_step) for h in reattached.match_highlights] == [
        ("Lightning Strike", 1, True),
        ("Sheoldred, the Apocalypse", 1, True),
        ("Monastery Swiftspear", 2, False),
    ]
    re_arrows = {a.kind: a for a in reattached.match_arrows}
    assert re_arrows["target"].step_index == 1 and re_arrows["target"].is_active_step is True
    assert re_arrows["attack"].step_index == 2 and re_arrows["attack"].is_active_step is False
    assert reattached.cue_opacity == 0.65
    assert reattached.status_pill == pill
    assert reattached.decision_chip == dchip
    assert reattached.danger_chip == warn

    # Step 2 completes (Lightning Strike leaves Hand -> Stack): only 1 step remains -> step_index=0, active=True!
    after_strike = {
        **after_land,
        "zones": {
            **after_land["zones"],
            "my_hand": [c for c in after_land["zones"]["my_hand"] if c["instance_id"] != 102],
            "stack": [
                {
                    "instance_id": 102,
                    "grp_id": 1002,
                    "name": "Lightning Strike",
                    "type_line": "Instant",
                    "controller_seat_id": 1,
                    "owner_seat_id": 1,
                }
            ],
        },
    }
    frame3 = advance_match_overlay_frame(frame2, after_land, after_strike, seq=12)
    assert frame3 is not None
    assert [(h.name, h.step_index, h.is_active_step) for h in frame3.match_highlights] == [
        ("Monastery Swiftspear", 0, True),
    ]
    assert len(frame3.match_arrows) == 1
    assert frame3.match_arrows[0].step_index == 0
    assert frame3.match_arrows[0].is_active_step is True


def test_decision_chips_pass_mulligan_modal_land_entry_and_controls():
    gs = _sample_game_state()

    # 1. Pass / Hold Priority (text + structured + auto bare control)
    f_pass_hold = build_match_overlay_frame(
        gs, advice_text="Pass priority and hold Lightning Strike for end step."
    )
    assert f_pass_hold.mode == "match"
    assert f_pass_hold.decision_chip == OverlayDecisionChip(
        kind="pass",
        label="PASS",
        detail="Hold Lightning Strike",
        accent="cyan",
        placement="bottom_right",
    )
    assert f_pass_hold.match_highlights == ()

    f_pass_mana = build_match_overlay_frame(gs, advice_text="Pass and keep mana up.")
    assert f_pass_mana.mode == "match"
    assert f_pass_mana.decision_chip == OverlayDecisionChip(
        kind="pass",
        label="PASS",
        detail="Keep mana up",
        accent="cyan",
        placement="bottom_right",
    )

    f_hold_cs = build_match_overlay_frame(gs, advice_text="Hold Counterspell.")
    assert f_hold_cs.mode == "match"
    assert f_hold_cs.decision_chip == OverlayDecisionChip(
        kind="pass",
        label="PASS",
        detail="Hold Counterspell",
        accent="cyan",
        placement="bottom_right",
    )

    f_pass_struct = build_match_overlay_frame(
        gs,
        structured_actions={"action_type": "pass_priority", "reasoning": "Hold Cancel for opponent's turn"},
        source="coach",
    )
    assert f_pass_struct.mode == "match"
    assert f_pass_struct.decision_chip is not None
    assert f_pass_struct.decision_chip.kind == "pass"
    assert f_pass_struct.decision_chip.label == "PASS"
    assert f_pass_struct.decision_chip.detail == "Hold Cancel"
    assert f_pass_struct.decision_chip.placement == "bottom_right"

    # Control: source="auto" with bare pass_priority and no hold/detail returns empty mode="none" frame
    f_auto_bare_pass = build_match_overlay_frame(
        gs, structured_actions={"action_type": "pass_priority"}, source="auto"
    )
    assert f_auto_bare_pass.mode == "none"
    assert f_auto_bare_pass.decision_chip is None

    # 2. Mulligan: Keep 7, Keep + Bottom, Mulligan
    f_keep7 = build_match_overlay_frame(gs, advice_text="Keep this 7.")
    assert f_keep7.mode == "match"
    assert f_keep7.decision_chip == OverlayDecisionChip(
        kind="mulligan",
        label="KEEP (7)",
        detail="",
        accent="green",
        placement="top_center",
    )

    mull_gs = _sample_game_state(pending_decision="Mulligan")
    f_keep_bottom = build_match_overlay_frame(mull_gs, advice_text="Keep this 6 and bottom Mountain.")
    assert f_keep_bottom.mode == "match"
    assert f_keep_bottom.decision_chip is not None
    assert f_keep_bottom.decision_chip.kind == "mulligan"
    assert f_keep_bottom.decision_chip.label == "KEEP (6)"
    assert f_keep_bottom.decision_chip.accent == "green"
    assert [(h.name, h.label) for h in f_keep_bottom.match_highlights] == [("Mountain", "BOTTOM")]

    f_struct_mull_keep = build_match_overlay_frame(
        mull_gs,
        structured_actions={"action_type": "mulligan_keep", "bottom_cards": ["Mountain"]},
    )
    assert f_struct_mull_keep.decision_chip is not None
    assert f_struct_mull_keep.decision_chip.kind == "mulligan"
    assert f_struct_mull_keep.decision_chip.label.startswith("KEEP")
    assert f_struct_mull_keep.decision_chip.accent == "green"
    assert [(h.name, h.label) for h in f_struct_mull_keep.match_highlights] == [("Mountain", "BOTTOM")]

    f_struct_mull = build_match_overlay_frame(
        mull_gs,
        structured_actions={"action_type": "mulligan_mull", "reasoning": "One-lander with no early plays"},
    )
    assert f_struct_mull.mode == "match"
    assert f_struct_mull.decision_chip == OverlayDecisionChip(
        kind="mulligan",
        label="MULLIGAN",
        detail="One-lander with no early plays",
        accent="amber",
        placement="top_center",
    )

    # 3. Modal choice (text + structured)
    f_modal_num = build_match_overlay_frame(gs, advice_text="Choose mode 2: Deal 4 damage.")
    assert f_modal_num.mode == "match"
    assert f_modal_num.decision_chip == OverlayDecisionChip(
        kind="modal",
        label="MODE 2",
        detail="Deal 4 dmg",
        accent="gold",
        placement="top_center",
    )

    f_modal_ord = build_match_overlay_frame(gs, advice_text="Pick the second mode: Destroy target artifact.")
    assert f_modal_ord.mode == "match"
    assert f_modal_ord.decision_chip == OverlayDecisionChip(
        kind="modal",
        label="MODE 2",
        detail="Destroy target artifact",
        accent="gold",
        placement="top_center",
    )

    f_modal_struct = build_match_overlay_frame(
        gs,
        structured_actions={"action_type": "modal_choice", "mode": 2, "reasoning": "Deal 4 damage"},
    )
    assert f_modal_struct.mode == "match"
    assert f_modal_struct.decision_chip == OverlayDecisionChip(
        kind="modal",
        label="MODE 2",
        detail="Deal 4 dmg",
        accent="gold",
        placement="top_center",
    )

    # 4. Shockland / Pay-life entry (text + structured)
    f_tapped = build_match_overlay_frame(gs, advice_text="Have Blood Crypt enter tapped to save 2 life.")
    assert f_tapped.mode == "match"
    assert f_tapped.decision_chip == OverlayDecisionChip(
        kind="land_entry",
        label="ENTER TAPPED",
        detail="Save 2 life",
        accent="green",
        placement="top_center",
    )

    f_pay2 = build_match_overlay_frame(gs, advice_text="Pay 2 life for Steam Vents to cast on curve.")
    assert f_pay2.mode == "match"
    assert f_pay2.decision_chip == OverlayDecisionChip(
        kind="land_entry",
        label="PAY 2 LIFE",
        detail="Cast on curve",
        accent="amber",
        placement="top_center",
    )

    f_struct_pay = build_match_overlay_frame(
        gs,
        structured_actions={
            "action_type": "land_entry",
            "card_name": "Steam Vents",
            "pay_life": 2,
            "reasoning": "Cast on curve",
        },
    )
    assert f_struct_pay.mode == "match"
    assert f_struct_pay.decision_chip == OverlayDecisionChip(
        kind="land_entry",
        label="PAY 2 LIFE",
        detail="Cast on curve",
        accent="amber",
        placement="top_center",
    )

    # 5. Status pill alone makes mode="match" (not "none")
    pill = OverlayStatusPill(label="Thinking", detail="Evaluating line", accent="cyan", state="thinking")
    f_pill_only = build_match_overlay_frame(gs, status_pill=pill, cue_opacity=0.8)
    assert f_pill_only.mode == "match"
    assert f_pill_only.status_pill == pill
    assert f_pill_only.cue_opacity == 0.8


def test_detect_opponent_crackback_danger_positive_and_negative_controls():
    def _combat_state(
        *,
        local_life: int,
        local_creatures: list[dict],
        opp_creatures: list[dict],
        extra: dict | None = None,
    ) -> dict:
        state = {
            "local_seat_id": 1,
            "players": [
                {"seat_id": 1, "is_local": True, "life_total": local_life},
                {"seat_id": 2, "is_local": False, "life_total": 14},
            ],
            "turn": {"turn_number": 4, "phase": "Phase_Combat", "step": "Step_DeclareAttack"},
            "zones": {
                "my_hand": [],
                "battlefield": [*local_creatures, *opp_creatures],
                "stack": [],
            },
        }
        if extra:
            state.update(extra)
        return state

    # 1. Positive deterministic math: local life 6, opp has 4/4 + 3/3 untapped (7 >= 6),
    #    attacking with both 2/2s leaves 0 blockers -> holding 1 blocker stops 4/4 (3 < 6)
    gs_lethal = _combat_state(
        local_life=6,
        local_creatures=[
            {
                "instance_id": 201,
                "name": "Bear A",
                "type_line": "Creature - Bear",
                "controller_seat_id": 1,
                "power": 2,
                "toughness": 2,
            },
            {
                "instance_id": 202,
                "name": "Bear B",
                "type_line": "Creature - Bear",
                "controller_seat_id": 1,
                "power": 2,
                "toughness": 2,
            },
        ],
        opp_creatures=[
            {
                "instance_id": 301,
                "name": "Beast",
                "type_line": "Creature - Beast",
                "controller_seat_id": 2,
                "power": 4,
                "toughness": 4,
            },
            {
                "instance_id": 302,
                "name": "Centaur",
                "type_line": "Creature - Centaur",
                "controller_seat_id": 2,
                "power": 3,
                "toughness": 3,
            },
        ],
    )
    chip = detect_opponent_crackback_danger(gs_lethal, planned_attacker_ids=[201, 202])
    assert chip is not None
    assert chip.kind == "warning"
    assert chip.label == "⚠ OPP LETHAL ON CRACKBACK"
    assert chip.detail == "Hold 1 blocker"
    assert chip.accent == "crimson"
    assert chip.placement == "top_center"

    # Also auto-populated by build_match_overlay_frame when declaring those attackers!
    f_auto_danger = build_match_overlay_frame(
        gs_lethal,
        structured_actions={"action_type": "declare_attackers", "attacker_instance_ids": [201, 202]},
    )
    assert f_auto_danger.danger_chip == chip

    # 2. Positive flying math: ground blocker left back cannot block opp's 5/5 Flyer;
    #    holding back our attacking 2/2 Flyer drops crackback to 0 < 5.
    gs_flyer = _combat_state(
        local_life=5,
        local_creatures=[
            {
                "instance_id": 201,
                "name": "Wind Drake",
                "type_line": "Creature - Drake",
                "controller_seat_id": 1,
                "power": 2,
                "toughness": 2,
                "keywords": ["Flying"],
            },
            {
                "instance_id": 202,
                "name": "Ground Bear",
                "type_line": "Creature - Bear",
                "controller_seat_id": 1,
                "power": 2,
                "toughness": 2,
            },
        ],
        opp_creatures=[
            {
                "instance_id": 301,
                "name": "Serra Angel",
                "type_line": "Creature - Angel",
                "controller_seat_id": 2,
                "power": 5,
                "toughness": 5,
                "keywords": ["Flying"],
            },
        ],
    )
    flyer_chip = detect_opponent_crackback_danger(gs_flyer, planned_attacker_ids=[201])
    assert flyer_chip is not None
    assert flyer_chip.detail == "Hold 1 blocker"
    assert flyer_chip.accent == "crimson"

    # 3. Positive explicit metadata and advice text warnings
    gs_meta = _combat_state(
        local_life=20,
        local_creatures=[],
        opp_creatures=[],
        extra={"opponent_crackback_lethal": {"hold_blockers": 2}},
    )
    meta_chip = detect_opponent_crackback_danger(gs_meta)
    assert meta_chip is not None
    assert meta_chip.label == "⚠ OPP LETHAL ON CRACKBACK"
    assert meta_chip.detail == "Hold 2 blockers"

    txt_chip = detect_opponent_crackback_danger(
        _sample_game_state(), advice_text="Don't swing out or you die on the crackback."
    )
    assert txt_chip is not None
    assert txt_chip.label == "⚠ OPP LETHAL ON CRACKBACK"
    assert txt_chip.accent == "crimson"

    # 4. Negative controls: non-lethal life, sufficient untapped blockers, defender/tapped, vigilance, negated text
    gs_safe_life = _combat_state(
        local_life=15,
        local_creatures=gs_lethal["zones"]["battlefield"][:2],
        opp_creatures=[gs_lethal["zones"]["battlefield"][2]],  # only 4 power vs 15 life
    )
    assert detect_opponent_crackback_danger(gs_safe_life, planned_attacker_ids=[201, 202]) is None

    # Plenty of untapped blockers left back (202 stays back to block 4/4, leaving 3 < 6)
    assert detect_opponent_crackback_danger(gs_lethal, planned_attacker_ids=[201]) is None

    # Opponent creatures with Defender or already tapped are excluded
    gs_def_tapped = _combat_state(
        local_life=4,
        local_creatures=[gs_lethal["zones"]["battlefield"][0]],
        opp_creatures=[
            {
                "instance_id": 301,
                "name": "Wall of Steel",
                "type_line": "Creature - Wall",
                "controller_seat_id": 2,
                "power": 6,
                "toughness": 6,
                "keywords": ["Defender"],
            },
            {
                "instance_id": 302,
                "name": "Tapped Titan",
                "type_line": "Creature - Giant",
                "controller_seat_id": 2,
                "power": 6,
                "toughness": 6,
                "is_tapped": True,
            },
        ],
    )
    assert detect_opponent_crackback_danger(gs_def_tapped, planned_attacker_ids=[201]) is None

    # Vigilant attacker stays untapped as blocker
    gs_vigilance = _combat_state(
        local_life=5,
        local_creatures=[
            {
                "instance_id": 201,
                "name": "Vigilant Knight",
                "type_line": "Creature - Knight",
                "controller_seat_id": 1,
                "power": 2,
                "toughness": 2,
                "keywords": ["Vigilance"],
            },
        ],
        opp_creatures=[
            {
                "instance_id": 301,
                "name": "Big Beast",
                "type_line": "Creature - Beast",
                "controller_seat_id": 2,
                "power": 5,
                "toughness": 5,
            },
        ],
    )
    assert detect_opponent_crackback_danger(gs_vigilance, planned_attacker_ids=[201]) is None

    # Negated advice text does not false-positive
    assert (
        detect_opponent_crackback_danger(
            _sample_game_state(), advice_text="Opponent does not have lethal on crackback."
        )
        is None
    )


def test_crackback_bipartite_matching_trample_and_cleanup_toughness():
    def _combat_state(
        *,
        local_life: int,
        local_creatures: list[dict],
        opp_creatures: list[dict],
    ) -> dict:
        return {
            "local_seat_id": 1,
            "players": [
                {"seat_id": 1, "is_local": True, "life_total": local_life},
                {"seat_id": 2, "is_local": False, "life_total": 14},
            ],
            "turn": {"turn_number": 5, "phase": "Phase_Combat", "step": "Step_DeclareAttack"},
            "zones": {
                "my_hand": [],
                "battlefield": [*local_creatures, *opp_creatures],
                "stack": [],
            },
        }

    # Reviewer Repro A (negative/control): Opp 5/5 vanilla + 4/4 Trample vs our 4/4 + 1/1 blockers
    # at 3 life -> optimal blocking assigns 1/1 to 5/5 and 4/4 to 4/4 Trample -> 0 dmg -> None.
    gs_repro_a = _combat_state(
        local_life=3,
        local_creatures=[
            {
                "instance_id": 201,
                "name": "Attacker",
                "type_line": "Creature - Bear",
                "controller_seat_id": 1,
                "power": 2,
                "toughness": 2,
            },
            {
                "instance_id": 202,
                "name": "Big Blocker",
                "type_line": "Creature - Beast",
                "controller_seat_id": 1,
                "power": 4,
                "toughness": 4,
            },
            {
                "instance_id": 203,
                "name": "Chump Blocker",
                "type_line": "Creature - Token",
                "controller_seat_id": 1,
                "power": 1,
                "toughness": 1,
            },
        ],
        opp_creatures=[
            {
                "instance_id": 301,
                "name": "Vanilla Giant",
                "type_line": "Creature - Giant",
                "controller_seat_id": 2,
                "power": 5,
                "toughness": 5,
            },
            {
                "instance_id": 302,
                "name": "Trample Rhino",
                "type_line": "Creature - Rhino",
                "controller_seat_id": 2,
                "power": 4,
                "toughness": 4,
                "keywords": ["Trample"],
            },
        ],
    )
    assert detect_opponent_crackback_danger(gs_repro_a, planned_attacker_ids=[201]) is None

    # Reviewer Repro B (negative/control): Opp 6/6 Trample + 5/5 vanilla vs our 1/1 blocker
    # at 7 life -> optimal blocking chumps 5/5, taking 6 dmg < 7 -> None.
    gs_repro_b_safe = _combat_state(
        local_life=7,
        local_creatures=[
            {
                "instance_id": 201,
                "name": "Attacker",
                "type_line": "Creature - Bear",
                "controller_seat_id": 1,
                "power": 2,
                "toughness": 2,
            },
            {
                "instance_id": 202,
                "name": "Chump Blocker",
                "type_line": "Creature - Token",
                "controller_seat_id": 1,
                "power": 1,
                "toughness": 1,
            },
        ],
        opp_creatures=[
            {
                "instance_id": 301,
                "name": "Trample Wurm",
                "type_line": "Creature - Wurm",
                "controller_seat_id": 2,
                "power": 6,
                "toughness": 6,
                "keywords": ["Trample"],
            },
            {
                "instance_id": 302,
                "name": "Vanilla Giant",
                "type_line": "Creature - Giant",
                "controller_seat_id": 2,
                "power": 5,
                "toughness": 5,
            },
        ],
    )
    assert detect_opponent_crackback_danger(gs_repro_b_safe, planned_attacker_ids=[201]) is None

    # Positive counterpart of Repro B: at 6 life, optimal 6 unblocked dmg IS lethal.
    gs_repro_b_lethal = {
        **gs_repro_b_safe,
        "players": [
            {"seat_id": 1, "is_local": True, "life_total": 6},
            {"seat_id": 2, "is_local": False, "life_total": 14},
        ],
    }
    chip_b = detect_opponent_crackback_danger(gs_repro_b_lethal, planned_attacker_ids=[201])
    assert chip_b is not None
    assert chip_b.kind == "warning"
    assert chip_b.label == "⚠ OPP LETHAL ON CRACKBACK"
    assert chip_b.detail == "Hold 1 blocker"

    # Negative/control: current-turn damage on our blocker clears at cleanup before crackback.
    gs_cleanup = _combat_state(
        local_life=3,
        local_creatures=[
            {
                "instance_id": 201,
                "name": "Attacker",
                "type_line": "Creature - Bear",
                "controller_seat_id": 1,
                "power": 2,
                "toughness": 2,
            },
            {
                "instance_id": 202,
                "name": "Damaged Blocker",
                "type_line": "Creature - Beast",
                "controller_seat_id": 1,
                "power": 4,
                "toughness": 4,
                "damage": 3,
            },
        ],
        opp_creatures=[
            {
                "instance_id": 301,
                "name": "Trample Rhino",
                "type_line": "Creature - Rhino",
                "controller_seat_id": 2,
                "power": 4,
                "toughness": 4,
                "keywords": ["Trample"],
            },
        ],
    )
    assert detect_opponent_crackback_danger(gs_cleanup, planned_attacker_ids=[201]) is None

    # Positive + negative control on mixed Flying + Reach + Trample + more blockers than attackers.
    gs_mixed = _combat_state(
        local_life=5,
        local_creatures=[
            {
                "instance_id": 201,
                "name": "Attacker",
                "type_line": "Creature - Bear",
                "controller_seat_id": 1,
                "power": 2,
                "toughness": 2,
            },
            {
                "instance_id": 202,
                "name": "Reach Spider",
                "type_line": "Creature - Spider",
                "controller_seat_id": 1,
                "power": 1,
                "toughness": 1,
                "keywords": ["Reach"],
            },
            {
                "instance_id": 203,
                "name": "Big Ground",
                "type_line": "Creature - Golem",
                "controller_seat_id": 1,
                "power": 5,
                "toughness": 5,
            },
        ],
        opp_creatures=[
            {
                "instance_id": 301,
                "name": "Sky Angel",
                "type_line": "Creature - Angel",
                "controller_seat_id": 2,
                "power": 4,
                "toughness": 4,
                "keywords": ["Flying"],
            },
            {
                "instance_id": 302,
                "name": "Trample Beast",
                "type_line": "Creature - Beast",
                "controller_seat_id": 2,
                "power": 5,
                "toughness": 5,
                "keywords": ["Trample"],
            },
            {
                "instance_id": 303,
                "name": "Ground Giant",
                "type_line": "Creature - Giant",
                "controller_seat_id": 2,
                "power": 5,
                "toughness": 5,
            },
        ],
    )
    # Optimal blocks ignore the 4/4 Flyer: 1/1 Reach chumps 5/5 vanilla (prevents 5) and
    # 5/5 blocks 5/5 Trample (prevents 5) -> 10 prevented of 14 -> 4 unblocked!
    # At 5 life: survives (4 < 5) -> None (a flying-first greedy algorithm would take 5!).
    assert detect_opponent_crackback_danger(gs_mixed, planned_attacker_ids=[201]) is None

    # Positive counterpart at 4 life: 4 unblocked >= 4 -> lethal! Holding the 2/2 attacker
    # allows 2/2 -> 5/5 vanilla, 1/1 Reach -> 4/4 Flyer, 5/5 -> 5/5 Trample (0 dmg).
    gs_mixed_lethal = {
        **gs_mixed,
        "players": [
            {"seat_id": 1, "is_local": True, "life_total": 4},
            {"seat_id": 2, "is_local": False, "life_total": 14},
        ],
    }
    chip_mixed = detect_opponent_crackback_danger(gs_mixed_lethal, planned_attacker_ids=[201])
    assert chip_mixed is not None
    assert chip_mixed.kind == "warning"
    assert chip_mixed.detail == "Hold 1 blocker"


def test_crackback_advice_negation_is_clause_scoped():
    gs = _sample_game_state()

    # Positive reviewer repros: leading "Do not attack" / "No attacks" / "Do not swing out"
    # must NEVER negate a lethal crackback warning in the following clause.
    for advice in (
        "Do not attack — opponent has lethal on the crackback.",
        "Do not swing out or you die on the crackback.",
        "No attacks — opponent has lethal on crackback.",
        "Do not attack because opponent has lethal on the crackback.",
        "Do not attack if opponent has lethal on the crackback.",
    ):
        chip = detect_opponent_crackback_danger(gs, advice_text=advice)
        assert chip is not None, f"Expected danger_chip for: {advice!r}"
        assert chip.kind == "warning"
        assert chip.label == "⚠ OPP LETHAL ON CRACKBACK"
        assert chip.accent == "crimson"
        assert chip.placement == "top_center"

    chip_hold = detect_opponent_crackback_danger(
        gs,
        advice_text="Do not swing out — hold 2 blockers because opponent has lethal on the crackback.",
    )
    assert chip_hold is not None
    assert chip_hold.detail == "Hold 2 blockers"

    # Negative/control: genuine in-clause negation still suppresses danger_chip.
    for safe_advice in (
        "Opponent does not have lethal on the crackback, so attack all.",
        "The crackback is not lethal, swing out.",
        "You won't die on the crackback.",
        "There is no lethal on the crackback.",
        "Opponent can't kill you on the crackback.",
    ):
        assert detect_opponent_crackback_danger(gs, advice_text=safe_advice) is None, (
            f"Unexpected danger_chip for negated advice: {safe_advice!r}"
        )


def test_land_pay_life_context_gating_and_clause_preservation():
    gs = _sample_game_state()
    gs["zones"]["my_hand"] = [
        *gs["zones"]["my_hand"],
        {
            "instance_id": 106,
            "grp_id": 1006,
            "name": "Dismember",
            "type_line": "Instant",
            "owner_seat_id": 1,
        },
        {
            "instance_id": 107,
            "grp_id": 1007,
            "name": "Blood Crypt",
            "type_line": "Land - Swamp Mountain",
            "owner_seat_id": 1,
        },
        {
            "instance_id": 108,
            "grp_id": 1008,
            "name": "Thoughtseize",
            "type_line": "Sorcery",
            "owner_seat_id": 1,
        },
        {
            "instance_id": 109,
            "grp_id": 1009,
            "name": "Emeria, Shattered Skyclave",
            "type_line": "Land",
            "owner_seat_id": 1,
        },
    ]

    # Reviewer Repro 1 (negative for land_entry, positive for Dismember -> Sheoldred):
    f_dismember = build_match_overlay_frame(
        gs,
        advice_text="Cast Dismember and pay 4 life to kill Sheoldred.",
    )
    assert f_dismember.mode == "match"
    assert f_dismember.decision_chip is None
    assert [(h.name, h.role, h.label) for h in f_dismember.match_highlights] == [
        ("Dismember", "play", "CAST"),
        ("Sheoldred, the Apocalypse", "target", "TARGET"),
    ]
    assert len(f_dismember.match_arrows) == 1
    assert f_dismember.match_arrows[0].kind == "target"
    assert f_dismember.match_arrows[0].from_instance_id == 106
    assert f_dismember.match_arrows[0].to_instance_id == 301

    # Negative control: card named "Shock" + bare "pay 2 life" must not trigger shockland context.
    f_shock_spell = build_match_overlay_frame(
        gs,
        advice_text="Cast Shock on Sheoldred and pay 2 life.",
    )
    assert f_shock_spell.decision_chip is None
    assert [h.name for h in f_shock_spell.match_highlights] == ["Shock", "Sheoldred, the Apocalypse"]

    # Negative control: bare "Pay 2 life." with no land context or replacement decision returns empty.
    f_bare_pay = build_match_overlay_frame(gs, advice_text="Pay 2 life.")
    assert f_bare_pay.mode == "none"
    assert f_bare_pay.decision_chip is None

    # Positive control: bare "Pay 2 life." DOES fire when pending_decision is Select Replacement.
    gs_repl = _sample_game_state(pending_decision="Select Replacement")
    f_repl_pay = build_match_overlay_frame(gs_repl, advice_text="Pay 2 life.")
    assert f_repl_pay.mode == "match"
    assert f_repl_pay.decision_chip == OverlayDecisionChip(
        kind="land_entry",
        label="PAY 2 LIFE",
        detail="Enter untapped",
        accent="amber",
        placement="top_center",
    )

    # Reviewer Repro 2 (positive): land_entry chip AND remaining Thoughtseize cast highlight both emit!
    f_shock_and_cast = build_match_overlay_frame(
        gs,
        advice_text="Play Blood Crypt untapped (pay 2 life) and cast Thoughtseize.",
    )
    assert f_shock_and_cast.mode == "match"
    assert f_shock_and_cast.decision_chip == OverlayDecisionChip(
        kind="land_entry",
        label="PAY 2 LIFE",
        detail="Blood Crypt untapped",
        accent="amber",
        placement="top_center",
    )
    assert [(h.name, h.role, h.label) for h in f_shock_and_cast.match_highlights] == [
        ("Blood Crypt", "play", "PLAY LAND"),
        ("Thoughtseize", "play", "CAST"),
    ]

    # Positive control: non-Ravnica land card resolved via _is_land_card gates bare pay N life on.
    f_boltland = build_match_overlay_frame(
        gs,
        advice_text="Play Emeria, Shattered Skyclave and pay 3 life.",
    )
    assert f_boltland.mode == "match"
    assert f_boltland.decision_chip == OverlayDecisionChip(
        kind="land_entry",
        label="PAY 3 LIFE",
        detail="Emeria, Shattered Skyclave untapped",
        accent="amber",
        placement="top_center",
    )
    assert [(h.name, h.label) for h in f_boltland.match_highlights] == [
        ("Emeria, Shattered Skyclave", "PLAY LAND"),
    ]


def test_pass_chip_suppression_with_active_plays_and_auto_source():
    gs = _sample_game_state()
    gs["zones"]["my_hand"] = [
        *gs["zones"]["my_hand"],
        {
            "instance_id": 107,
            "grp_id": 1007,
            "name": "Blood Crypt",
            "type_line": "Land - Swamp Mountain",
            "owner_seat_id": 1,
        },
    ]

    # Reviewer Repro 1 (negative/control): active play + "and pass the turn" emits ONLY PLAY LAND.
    f_land_pass = build_match_overlay_frame(gs, advice_text="Play Blood Crypt and pass the turn.")
    assert f_land_pass.mode == "match"
    assert [(h.name, h.role, h.label) for h in f_land_pass.match_highlights] == [
        ("Blood Crypt", "play", "PLAY LAND"),
    ]
    assert f_land_pass.decision_chip is None

    # Multi-step structured coach action [play_land, pass_priority] also drops auto-extracted PASS chip.
    f_struct_land_pass = build_match_overlay_frame(
        gs,
        structured_actions=[
            {"action_type": "play_land", "card_name": "Blood Crypt"},
            {"action_type": "pass_priority", "reasoning": "Hold Lightning Strike"},
        ],
        source="coach",
    )
    assert f_struct_land_pass.mode == "match"
    assert [(h.name, h.label) for h in f_struct_land_pass.match_highlights] == [
        ("Blood Crypt", "PLAY LAND"),
    ]
    assert f_struct_land_pass.decision_chip is None

    # Reviewer Repro 2 (negative/control): source="auto" unconditionally suppresses pass/resolve chips
    # even when reasoning/detail_raw is non-empty.
    for action_type in ("pass_priority", "pass", "resolve"):
        f_auto_pass = build_match_overlay_frame(
            gs,
            structured_actions={"action_type": action_type, "reasoning": "Nothing to cast"},
            source="auto",
        )
        assert f_auto_pass.mode == "none", f"Expected empty frame for auto {action_type}"
        assert f_auto_pass.decision_chip is None

    f_auto_text_pass = build_match_overlay_frame(
        gs,
        advice_text="Pass priority and hold Lightning Strike for end step.",
        source="auto",
    )
    assert f_auto_text_pass.mode == "none"
    assert f_auto_text_pass.decision_chip is None

    # Positive control 1: manual source="coach" with no actionable cast STILL emits bottom-right PASS chip.
    f_manual_pass = build_match_overlay_frame(
        gs,
        advice_text="Pass priority and hold Lightning Strike for end step.",
        source="coach",
    )
    assert f_manual_pass.mode == "match"
    assert f_manual_pass.match_highlights == ()
    assert f_manual_pass.decision_chip == OverlayDecisionChip(
        kind="pass",
        label="PASS",
        detail="Hold Lightning Strike",
        accent="cyan",
        placement="bottom_right",
    )

    # Positive control 2: explicit caller-supplied decision_chip= override is preserved even with highlights.
    explicit_chip = OverlayDecisionChip(
        kind="pass",
        label="PASS",
        detail="Hold Cancel",
        accent="cyan",
        placement="bottom_right",
    )
    f_override = build_match_overlay_frame(
        gs,
        advice_text="Play Blood Crypt.",
        decision_chip=explicit_chip,
    )
    assert f_override.mode == "match"
    assert [(h.name, h.label) for h in f_override.match_highlights] == [("Blood Crypt", "PLAY LAND")]
    assert f_override.decision_chip == explicit_chip
