"""Tests for enriched Limited preview, pure-Python build state, and PySide6 builder widget."""

from __future__ import annotations

from unittest.mock import Mock

import pytest

from arenamcp.limited_builder_view import (
    LimitedBuildState,
    build_limited_preview_from_pool,
    compute_pip_counts,
    recommend_basic_split,
)
from arenamcp.limited_preview import deck_preview


def _card(
    grp_id: int,
    name: str,
    cost: str,
    *,
    type_line: str = "Creature — Elf",
    oracle_text: str = "",
    gih_wr: float | None = None,
    gih_wr_pct: float | None = None,
    ever_drawn_win_rate: float | None = None,
    colors: list[str] | None = None,
    cmc: float | None = None,
    rarity: str = "common",
) -> dict:
    payload: dict = {
        "grp_id": grp_id,
        "name": name,
        "mana_cost": cost,
        "type_line": type_line,
        "oracle_text": oracle_text,
        "rarity": rarity,
    }
    if gih_wr is not None:
        payload["gih_wr"] = gih_wr
    if gih_wr_pct is not None:
        payload["gih_wr_pct"] = gih_wr_pct
    if ever_drawn_win_rate is not None:
        payload["ever_drawn_win_rate"] = ever_drawn_win_rate
    if colors is not None:
        payload["colors"] = colors
    if cmc is not None:
        payload["cmc"] = cmc
    return payload


def _gb_and_uw_pool() -> tuple[list[dict], dict, dict]:
    """Pool supporting a primary GB build (with synergies & removal) and a UW splash/alt."""
    cards: list[dict] = []
    # 12 Green creatures (14 G pips)
    for idx in range(1, 13):
        text = "Gain 2 life." if idx <= 2 else "Trample"
        cost = "{1}{G}" if idx <= 10 else "{2}{G}{G}"
        cards.append(
            _card(
                idx,
                f"Forest Stalker {idx}",
                cost,
                oracle_text=text,
                gih_wr=0.56 if idx <= 6 else None,
                gih_wr_pct=58.0 if 6 < idx <= 9 else None,
                ever_drawn_win_rate=0.54 if idx > 9 else None,
            )
        )
    # 11 Black cards: lifegain payoff + removal (12 B pips)
    cards.append(
        _card(
            20,
            "Blight Prophet",
            "{1}{B}",
            oracle_text="Whenever you gain life, draw a card.",
            gih_wr=0.61,
            rarity="rare",
        )
    )
    for idx in range(21, 25):
        cards.append(
            _card(
                idx,
                f"Grim Removal {idx}",
                "{1}{B}",
                type_line="Instant",
                oracle_text="Destroy target creature.",
                gih_wr=0.59,
            )
        )
    for idx in range(25, 31):
        cost = "{2}{B}" if idx <= 29 else "{1}{B}{B}"
        cards.append(
            _card(
                idx,
                f"Swamp Rat {idx}",
                cost,
                oracle_text="Menace",
                gih_wr=0.54,
            )
        )
    # Extra pool cards (including a double-pip red splash card and alternative UW cards)
    cards.append(
        _card(
            50,
            "Double Fire",
            "{2}{R}{R}",
            type_line="Sorcery",
            oracle_text="Double Fire deals 5 damage to target creature.",
            gih_wr=0.62,
            rarity="rare",
        )
    )
    cards.append(
        _card(
            51,
            "Single Bolt",
            "{1}{R}",
            type_line="Instant",
            oracle_text="Single Bolt deals 3 damage to target creature.",
            gih_wr=0.58,
        )
    )
    cards.append(
        _card(
            52,
            "Sideboard Bear",
            "{1}{G}",
            oracle_text="Reach",
            gih_wr=0.52,
        )
    )
    # Basic land in pool (should be excluded from top-level pool & pool_size)
    cards.append(
        _card(
            99,
            "Forest",
            "",
            type_line="Basic Land — Forest",
            oracle_text="{T}: Add {G}.",
            colors=[],
        )
    )

    gb_main = [{"grp_id": c["grp_id"], "count": 1} for c in cards if 1 <= c["grp_id"] <= 30]
    gb_build = {
        "main_deck": gb_main,
        "basic_lands": {"G": 9, "B": 8},
        "cuts": [
            {"grp_id": 50, "reason": "double red pip too hard to splash"},
            {"grp_id": 51, "reason": "unneeded red splash"},
            {"grp_id": 52, "reason": "24th playable"},
        ],
        "plan": "GB midrange with lifegain card draw and removal.",
        "quality": {"colors": "BG", "splash": "", "archetype": "Midrange"},
    }
    splash_main = [{"grp_id": c["grp_id"], "count": 1} for c in cards if 1 <= c["grp_id"] <= 29] + [
        {"grp_id": 51, "count": 1}
    ]
    splash_build = {
        "main_deck": splash_main,
        "basic_lands": {"G": 8, "B": 6, "R": 3},
        "cuts": [
            {"grp_id": 30, "reason": "double black"},
            {"grp_id": 50, "reason": "double red pip splash"},
            {"grp_id": 52, "reason": "24th playable"},
        ],
        "plan": "GB splashing R for Single Bolt.",
        "quality": {"colors": "BG", "splash": "R", "archetype": "Midrange"},
    }
    return cards, gb_build, splash_build


def test_deck_preview_enriches_rows_options_and_pool():
    cards, gb_build, splash_build = _gb_and_uw_pool()
    preview = deck_preview(
        {"build": gb_build, "options": [gb_build, splash_build], "cards": cards, "source": "counted build"},
        "PremierDraft_TST",
    )

    assert preview["event"] == "PremierDraft_TST"
    assert preview["source"] == "counted build"
    assert preview["pool_size"] == 26  # 23 main + 3 nonbasic cuts; excludes basic Forest
    assert len(preview["pool"]) == 26
    assert all(not c["is_basic"] and c["count"] == 1 for c in preview["pool"])

    opt0, opt1 = preview["options"]
    assert opt0["recommended"] is True
    assert opt1["recommended"] is False
    assert opt0["label"] == "GB Midrange"
    assert opt0["colors"] == ["G", "B"]
    assert opt0["splash_colors"] == []
    assert opt0["basic_lands"] == {"G": 9, "B": 8}
    assert opt0["total"] == 40
    assert opt0["lands"] == 17
    assert opt0["creature_count"] == 19
    assert opt0["removal_count"] == 4
    assert opt0["avg_gih_wr"] is not None and 0.55 < opt0["avg_gih_wr"] < 0.58
    assert opt0["pip_counts"] == {"W": 0, "U": 0, "B": 12, "R": 0, "G": 14}
    assert "9 Forest / 8 Swamp" in opt0["land_split_note"]
    assert any("Forest Stalker 1 + Blight Prophet" in s and "life gain" in s for s in opt0["synergy_pairs"])

    # Card row and cut row enrichment
    spell_row = next(r for r in opt0["cards"] if r["grp_id"] == 20)
    assert spell_row["colors"] == ["B"]
    assert spell_row["type_line"] == "Creature — Elf"
    assert spell_row["gih_wr"] == 0.61
    assert "gain life" in spell_row["oracle_text"]
    assert spell_row["is_basic"] is False

    basic_row = next(r for r in opt0["cards"] if r["is_basic"] and r["name"] == "Forest")
    assert basic_row["count"] == 9
    assert basic_row["colors"] == ["G"]

    cut_row = next(c for c in opt0["cuts"] if c["grp_id"] == 50)
    assert cut_row["colors"] == ["R"]
    assert cut_row["gih_wr"] == 0.62
    assert cut_row["is_basic"] is False

    # Splash option enrichment + double-pip splash cut note
    assert opt1["label"] == "GB + r Splash"
    assert opt1["splash_colors"] == ["R"]
    assert "3 R sources for splash" in opt1["land_split_note"]
    assert "cut double-pip splash Double Fire" in opt1["land_split_note"]


def test_compute_pip_counts_and_recommend_basic_split():
    cards, gb_build, _ = _gb_and_uw_pool()
    pool_by_id = {c["grp_id"]: c for c in cards if c["grp_id"] != 99}
    main_counts = {e["grp_id"]: e["count"] for e in gb_build["main_deck"]}

    pips = compute_pip_counts(main_counts, pool_by_id)
    assert pips == {"W": 0, "U": 0, "B": 12, "R": 0, "G": 14}

    basics, note = recommend_basic_split(main_counts, pool_by_id)
    assert basics == {"G": 9, "B": 8}
    assert note == "9 Forest / 8 Swamp"

    # Splashing a double-pip card triggers a warning and allocates splash sources
    main_with_double_splash = dict(main_counts)
    del main_with_double_splash[30]
    main_with_double_splash[50] = 1  # {2}{R}{R}
    splash_basics, splash_note = recommend_basic_split(main_with_double_splash, pool_by_id)
    assert sum(splash_basics.values()) == 17
    assert splash_basics.get("R", 0) >= 3
    assert "double-R pip cost" in splash_note

    # Nonbasic dual land reduces required basics for splash
    pool_by_id[80] = _card(
        80,
        "Cinder Glade",
        "",
        type_line="Land — Mountain Forest",
        oracle_text="{T}: Add {R} or {G}.",
        colors=[],
    )
    main_with_dual = dict(main_counts)
    del main_with_dual[30]
    del main_with_dual[12]
    main_with_dual[51] = 1  # single R splash
    main_with_dual[80] = 1  # R/G dual land
    dual_basics, dual_note = recommend_basic_split(main_with_dual, pool_by_id)
    assert sum(dual_basics.values()) == 17  # 22 spells + 1 dual + 17 basics = 40
    assert dual_basics.get("R", 0) == 2  # 2 Mountain + 1 dual = 3 R sources
    assert "3 R sources for splash" in dual_note


def test_limited_build_state_toggle_keeps_40_and_exports():
    cards, gb_build, splash_build = _gb_and_uw_pool()
    preview = deck_preview(
        {"build": gb_build, "options": [gb_build, splash_build], "cards": cards},
        "Sealed_MKM",
    )
    state = LimitedBuildState(preview)
    m0 = state.metrics()
    assert m0["total"] == 40
    assert m0["spells"] == 23
    assert m0["lands"] == 17
    assert m0["pip_counts"]["G"] == 14
    avg_mv0 = m0["avg_mv"]

    # Cut a 4-drop/3-drop black card (grp_id 30, MV 3) -> basics increase to 18, total stays 40
    assert state.toggle_card(30, to_main=False) is True
    m1 = state.metrics()
    assert m1["total"] == 40
    assert m1["spells"] == 22
    assert m1["lands"] == 18
    assert m1["pip_counts"]["B"] == 10
    assert m1["avg_mv"] <= avg_mv0

    # Add Sideboard Bear (grp_id 52, {1}{G}) -> spells back to 23, lands 17, G pips 15
    assert state.toggle_card(52, to_main=True) is True
    m2 = state.metrics()
    assert m2["total"] == 40
    assert m2["spells"] == 23
    assert m2["lands"] == 17
    assert m2["pip_counts"]["G"] == 15

    # Manual basic adjustment
    state.adjust_basic("G", 1)
    assert state.metrics()["total"] == 41
    state.adjust_basic("G", -1)
    assert state.metrics()["total"] == 40
    with pytest.raises(IndexError):
        state.select_option(99)
    with pytest.raises(ValueError):
        state.adjust_basic("X", 1)

    # Simple minimal test dict without top-level pool
    simple = LimitedBuildState(
        {
            "event": "",
            "options": [
                {
                    "cards": [
                        {"grp_id": 1, "name": "Bear", "count": 2, "cost": "{1}{G}", "mv": 2},
                        {"name": "Forest", "count": 17, "land": True},
                    ],
                    "cuts": [{"grp_id": 2, "name": "Giant", "count": 1, "cost": "{5}{G}", "mv": 6}],
                }
            ],
        }
    )
    assert simple.event_name == "Limited Deck"
    assert simple.metrics()["total"] == 19
    assert simple.sideboard_rows()[0]["name"] == "Giant"

    # Bridge entries sum to 40
    bridge_entries = state.to_bridge_entries()
    assert sum(e["count"] for e in bridge_entries) == 40

    # Cut / Add checklist and Named Arena export
    checklist = state.cut_add_checklist()
    assert "ADD / KEEP" in checklist
    assert "CUT" in checklist
    assert "Sideboard Bear" in checklist

    export = state.arena_export_text()
    assert export.startswith("About\nName Sealed_MKM\n\nDeck\n")
    assert "Sideboard" in export


def test_build_limited_preview_from_pool_full_and_small_pools():
    cards, _, _ = _gb_and_uw_pool()
    nonbasic_pool = [c for c in cards if c["grp_id"] != 99]
    full_preview = build_limited_preview_from_pool(nonbasic_pool, event_name="PremierDraft_TST")
    assert full_preview["options"]
    assert full_preview["options"][0]["total"] == 40
    assert full_preview["pool_size"] == len(nonbasic_pool)

    # Small pool (<21 cards per pair) falls back to sealed_eval cleanly
    small_pool = nonbasic_pool[:12]
    small_preview = build_limited_preview_from_pool(small_pool, event_name="SmallSealed", set_code="TST")
    assert small_preview["source"] == "sealed_eval"
    assert small_preview["options"]
    assert small_preview["options"][0]["total"] == 40


def test_limited_builder_widget_interactions(qapp):
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication

    from arenamcp.limited_builder_view import LimitedBuilderWidget

    cards, gb_build, splash_build = _gb_and_uw_pool()
    preview = deck_preview(
        {"build": gb_build, "options": [gb_build, splash_build], "cards": cards, "source": "counted build"},
        "PremierDraft_TST",
    )
    session = Mock()
    session.is_running = True

    widget = LimitedBuilderWidget(preview, session=session)
    assert len(widget.option_cards) == 2
    assert "40/40 cards" in widget.metrics_label.text()
    assert "GB Midrange" in widget.option_cards[0].title_label.text()
    assert "GB + r Splash" in widget.option_cards[1].title_label.text()

    # Switch to option 1 via mouse click on comparison card
    QTest.mouseClick(widget.option_cards[1], Qt.MouseButton.LeftButton)
    assert widget.state.selected_idx == 1
    assert any("Single Bolt" in widget.main_list.item(i).text() for i in range(widget.main_list.count()))

    # Click a nonbasic card in Main Deck list to cut 1 copy to Sideboard
    sb_before = widget.sideboard_list.count()
    nonbasic_item = widget.main_list.item(0)
    widget.main_list.itemClicked.emit(nonbasic_item)
    assert widget.state.metrics()["total"] == 40
    assert widget.state.metrics()["spells"] == 22
    assert widget.sideboard_list.count() >= sb_before

    # Click an item in Sideboard list to add 1 copy back to Main Deck
    sb_item = widget.sideboard_list.item(0)
    widget.sideboard_list.itemClicked.emit(sb_item)
    assert widget.state.metrics()["total"] == 40
    assert widget.state.metrics()["spells"] == 23

    # Trigger Apply 40-Card Build in Arena -> calls session.request_apply_limited_deck
    widget.apply_btn.click()
    session.request_apply_limited_deck.assert_called_once()
    sent_entries = session.request_apply_limited_deck.call_args.args[0]
    assert sum(e["count"] for e in sent_entries) == 40

    # Copy Named Arena Export
    widget.export_btn.click()
    clip = QApplication.clipboard().text()
    assert clip.startswith("About\nName PremierDraft_TST\n\nDeck\n")

    # Apply without connected session copies checklist to clipboard
    disconnected = LimitedBuilderWidget(preview, session=None)
    disconnected.apply_btn.click()
    assert "ADD / KEEP" in QApplication.clipboard().text()
    widget.close()
    disconnected.close()
