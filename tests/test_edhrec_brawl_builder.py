"""Tests for EDHREC collection-aware Brawl deck assembly and Arena unlimited-copy pricing."""

from __future__ import annotations

from collections import Counter

from arenamcp import deck_candidates as dc
from arenamcp.edhrec import (
    assemble_brawl_deck_from_edhrec,
    commander_slug,
    load_edhrec_brawl_candidates,
)


def _fake_db():
    rows = [
        (1, "Ruby, Daring Tracker", "uncommon"),
        (2, "Minsc & Boo, Timeless Heroes", "mythic"),
        (3, "Sol Ring", "rare"),
        (4, "Channel", "mythic"),
        (5, "Command Tower", "common"),
        (6, "Stomping Ground", "rare"),
        (7, "Hare Apparent", "common"),
        (8, "Elspeth, Storm Slayer", "mythic"),
    ]
    # 70 distinct Arena-legal spells (55 common/uncommon + 15 rare) + 15 nonbasic lands
    for i in range(100, 170):
        rarity = "common" if i < 130 else "uncommon" if i < 155 else "rare"
        rows.append((i, f"Gruul Spell {i}", rarity))
    for i in range(200, 215):
        rows.append((i, f"Gruul Land {i}", "rare"))
    return dc._ArenaPrices(rows)


def _fake_edhrec_page(cmd_name: str = "Ruby, Daring Tracker", color_identity: list[str] | None = None):
    ci = color_identity if color_identity is not None else ["R", "G"]
    spell_views = [
        {"name": "Sol Ring", "synergy": 0.9, "num_decks": 5000, "potential_decks": 5000},
        {"name": "Channel", "synergy": 0.9, "num_decks": 4000, "potential_decks": 5000},
        {"name": "Paper Only Fake Card", "synergy": 0.95, "num_decks": 4500, "potential_decks": 5000},
    ] + [
        {
            "name": f"Gruul Spell {i}",
            "synergy": 0.5 - (i - 100) * 0.005,
            "num_decks": 2000,
            "potential_decks": 5000,
        }
        for i in range(100, 170)
    ]
    land_views = [
        {"name": "Command Tower", "synergy": 0.4, "num_decks": 4500, "potential_decks": 5000},
        {"name": "Stomping Ground", "synergy": 0.35, "num_decks": 4000, "potential_decks": 5000},
    ] + [
        {
            "name": f"Gruul Land {i}",
            "synergy": 0.3 - (i - 200) * 0.01,
            "num_decks": 1500,
            "potential_decks": 5000,
        }
        for i in range(200, 215)
    ]
    return {
        "land": 38,
        "nonbasic": 14,
        "container": {
            "json_dict": {
                "card": {
                    "name": cmd_name,
                    "color_identity": ci,
                    "num_decks": 5142,
                    "slug": commander_slug(cmd_name),
                },
                "cardlists": [
                    {"header": "Top Cards", "cardviews": spell_views[:10]},
                    {"header": "Creatures", "cardviews": spell_views[10:]},
                    {"header": "Lands", "cardviews": land_views},
                ],
            }
        },
    }


def test_edhrec_assembles_100_card_owned_competitive_brawl_deck_and_excludes_illegal_cards():
    db = _fake_db()
    page = _fake_edhrec_page("Ruby, Daring Tracker", ["R", "G"])
    # Player owns Ruby + 50 spells (incl. 10 rares 155..164) + Command Tower + 5 nonbasics,
    # with 15 common/uncommon wildcards and 0 rare/mythic wildcards.
    owned = Counter({"Ruby, Daring Tracker": 1, "Command Tower": 1})
    for i in range(100, 140):
        owned[f"Gruul Spell {i}"] = 1
    for i in range(155, 165):
        owned[f"Gruul Spell {i}"] = 1
    for i in range(200, 205):
        owned[f"Gruul Land {i}"] = 1

    deck = assemble_brawl_deck_from_edhrec(
        page,
        owned_counts=owned,
        wildcards={"common": 15, "uncommon": 15, "rare": 0, "mythic": 0},
        database=db,
        prefer_owned=True,
        respect_budget=True,
    )
    assert deck is not None
    assert deck["name"] == "Ruby, Daring Tracker (EDHREC Brawl)"
    assert deck["commander"] == ["1 Ruby, Daring Tracker"]
    main_counts = dc.parse_deck(deck["mainboard"])
    assert sum(main_counts.values()) == 99
    # Sol Ring, Channel, and paper-only cards are never included!
    assert "Sol Ring" not in main_counts
    assert "Channel" not in main_counts
    assert "Paper Only Fake Card" not in main_counts
    # Basic lands match RG color identity (Mountain + Forest)
    assert main_counts["Mountain"] > 0 and main_counts["Forest"] > 0
    assert "Island" not in main_counts and "Plains" not in main_counts
    # Strictly respected 0 rare/mythic wildcard budget (no unowned Stomping Ground or rare spells 150+)
    assert "Stomping Ground" not in main_counts

    # Control: banned-as-commander (Minsc & Boo) is rejected!
    banned_page = _fake_edhrec_page("Minsc & Boo, Timeless Heroes", ["R", "G"])
    assert (
        assemble_brawl_deck_from_edhrec(
            banned_page,
            owned_counts=Counter({"Minsc & Boo, Timeless Heroes": 1, **owned}),
            wildcards={"common": 50, "uncommon": 50, "rare": 50, "mythic": 50},
            database=db,
        )
        is None
    )


def test_load_edhrec_brawl_candidates_prioritizes_owned_commanders_and_names_export():
    db = _fake_db()

    class _FakeClient:
        def get_top_commanders(self, limit: int = 100):
            return [
                {
                    "name": "Minsc & Boo, Timeless Heroes",
                    "slug": "minsc-boo-timeless-heroes",
                    "num_decks": 9000,
                },
                {"name": "Ruby, Daring Tracker", "slug": "ruby-daring-tracker", "num_decks": 5142},
            ]

        def get_commander_page(self, slug: str):
            if slug == "ruby-daring-tracker":
                return _fake_edhrec_page("Ruby, Daring Tracker", ["R", "G"])
            return None

    # Own Ruby + all 70 spells + Command Tower + Stomping Ground
    col = {1: 1, 5: 1, 6: 1, **{i: 1 for i in range(100, 170)}, **{i: 1 for i in range(200, 215)}}
    cands = load_edhrec_brawl_candidates(col, {}, db, client=_FakeClient(), max_decks=5)
    assert len(cands) == 1
    row = cands[0]
    assert row["source_site"] == "EDHREC"
    assert row["format"] == "Brawl"
    assert row["cost"]["owned"] is True
    assert row["cost"]["affordable"] is True
    assert row["cost"]["spend"] == {}
    assert row["export"].startswith(
        "About\nName Ruby, Daring Tracker (EDHREC Brawl)\n\nCommander\n1 Ruby, Daring Tracker"
    )


def test_compare_collection_caps_unlimited_copy_cards_at_four():
    db = _fake_db()
    deck = {
        "commander": ["1 Elspeth, Storm Slayer"],
        "mainboard": ["52 Hare Apparent", "47 Plains"],
        "sideboard": [],
    }
    # Owning 4 Hare Apparent + 1 Elspeth covers all 52 copies on Arena (0 wildcards)!
    full_cost = dc.compare_collection(deck, {8: 1, 7: 4}, {}, db)
    assert full_cost["owned"] is True
    assert full_cost["spend"] == {}

    # Control: owning 2 Hare Apparent only requires crafting 2 more commons (not 50!)
    partial_cost = dc.compare_collection(deck, {8: 1, 7: 2}, {"common": 2}, db)
    assert partial_cost["affordable"] is True
    assert partial_cost["spend"] == {"common": 2}
