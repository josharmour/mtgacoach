"""Tests for src/arenamcp/deck_brewery.py."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from arenamcp.deck_brewery import (
    adapt_netdeck_to_collection,
    brew_deck,
    classify_card_role,
    extract_mechanical_tags,
    retrieve_synergy_candidates,
)
from arenamcp.deck_candidates import parse_deck, split_export
from arenamcp.edhrec import commander_slug


@dataclass
class _Card:
    name: str
    arena_id: int
    type_line: str = "Creature — Beast"
    cmc: float = 2.0
    color_identity: list[str] = field(default_factory=list)
    colors: list[str] = field(default_factory=list)
    rarity: str = "common"
    oracle_text: str = ""
    keywords: list[str] = field(default_factory=list)
    legalities: dict[str, str] = field(default_factory=dict)
    power: str = ""
    toughness: str = ""
    is_token: bool = False
    source: str = "scryfall"


class _FakeDB:
    def __init__(self, cards: list[_Card]) -> None:
        self._cards: dict[int, _Card] = {c.arena_id: c for c in cards if c.arena_id > 0}
        self._by_name: dict[str, _Card] = {}
        for c in cards:
            self._by_name.setdefault(c.name.lower(), c)

    def all_cards(self) -> list[_Card]:
        return list(self._cards.values())

    def get_card_by_arena_id(self, arena_id: int) -> _Card | None:
        return self._cards.get(int(arena_id))

    def get_card_by_name(self, name: str) -> _Card | None:
        return self._by_name.get(name.strip().lower())


def _basic_cards(start_id: int = 10) -> list[_Card]:
    return [
        _Card("Plains", start_id, "Basic Land — Plains", 0, ["W"], [], "common"),
        _Card("Island", start_id + 1, "Basic Land — Island", 0, ["U"], [], "common"),
        _Card("Swamp", start_id + 2, "Basic Land — Swamp", 0, ["B"], [], "common"),
        _Card("Mountain", start_id + 3, "Basic Land — Mountain", 0, ["R"], [], "common"),
        _Card("Forest", start_id + 4, "Basic Land — Forest", 0, ["G"], [], "common"),
        _Card("Wastes", start_id + 5, "Basic Land", 0, [], [], "common"),
    ]


def test_extract_mechanical_tags_and_classify_role():
    landfall_card = _Card(
        "Tireless Tracker",
        101,
        type_line="Creature — Human Scout",
        cmc=3.0,
        color_identity=["G"],
        oracle_text="Whenever a land you control enters, investigate. Whenever you sacrifice a Clue, put a +1/+1 counter on this creature.",
        power="3",
    )
    tags = extract_mechanical_tags(landfall_card)
    assert {"landfall", "draw", "sacrifice", "counters", "artifacts", "human", "scout"}.issubset(tags)
    assert classify_card_role(landfall_card) == "Threats"

    counterspell = _Card(
        "Make Disappear",
        102,
        type_line="Instant",
        cmc=2.0,
        color_identity=["U"],
        oracle_text="Casualty 1. Counter target spell unless its controller pays {2}.",
    )
    cs_tags = extract_mechanical_tags(counterspell)
    assert "removal" in cs_tags
    assert "sacrifice" in cs_tags
    assert "counters" not in cs_tags  # "Counter target spell" must NOT tag +1/+1 counters
    assert classify_card_role(counterspell) == "Interaction"

    dork = _Card(
        "Llanowar Elves",
        103,
        type_line="Creature — Elf Druid",
        cmc=1.0,
        color_identity=["G"],
        oracle_text="{T}: Add {G}.",
        power="1",
    )
    assert "ramp" in extract_mechanical_tags(dork)
    assert {"elf", "druid"}.issubset(extract_mechanical_tags(dork))
    assert classify_card_role(dork) == "Ramp"

    engine = _Card(
        "Hardened Scales",
        104,
        type_line="Enchantment",
        cmc=1.0,
        color_identity=["G"],
        oracle_text="If one or more +1/+1 counters would be put on a creature you control, that many plus one +1/+1 counters are put on it instead.",
    )
    assert {"enchantments", "counters"}.issubset(extract_mechanical_tags(engine))
    assert classify_card_role(engine) == "Synergy"

    forest = _Card("Forest", 105, type_line="Basic Land — Forest", cmc=0.0, color_identity=["G"])
    assert "forest" not in extract_mechanical_tags(forest)  # non-creature subtype excluded
    assert classify_card_role(forest) == "Lands"

    fact_tags = extract_mechanical_tags(
        _Card("Flicker Wisp", 106, type_line="Creature — Elemental", cmc=3.0, oracle_text="Flying"),
        card_facts={
            "tags": ["blink", "tokens"],
            "summary": "Exile target creature and return it to the battlefield.",
        },
    )
    assert {"blink", "tokens", "elemental"}.issubset(fact_tags)


def test_brew_deck_bristly_bill_competitive_brawl_with_mocked_edhrec():
    cards = _basic_cards() + [
        _Card(
            "Bristly Bill, Spine Sower",
            100,
            type_line="Legendary Creature — Plant Druid",
            cmc=2.0,
            color_identity=["G"],
            rarity="mythic",
            oracle_text="Landfall — Whenever a land you control enters, put a +1/+1 counter on target creature.",
            legalities={"brawl": "legal"},
        ),
        _Card(
            "Sol Ring",
            101,
            type_line="Artifact",
            cmc=1.0,
            color_identity=[],
            rarity="rare",
            oracle_text="{T}: Add {C}{C}.",
        ),
        _Card("Channel", 102, type_line="Sorcery", cmc=2.0, color_identity=["G"], rarity="mythic"),
        _Card("Paper Only Card", 0, type_line="Creature — Elf", cmc=2.0, color_identity=["G"], rarity="rare"),
        _Card("Command Tower", 103, type_line="Land", cmc=0.0, color_identity=[], rarity="common"),
        _Card(
            "Counterspell",
            104,
            type_line="Instant",
            cmc=2.0,
            color_identity=["U"],
            rarity="rare",
            oracle_text="Counter target spell.",
        ),
    ]
    # 70 mono-G Arena spells: 55 owned, 15 unowned rares
    for i in range(200, 270):
        rarity = "common" if i < 235 else "uncommon" if i < 255 else "rare"
        cards.append(
            _Card(
                f"Green Landfall Card {i}",
                i,
                type_line="Creature — Elf Scout" if i % 2 == 0 else "Enchantment",
                cmc=float((i % 4) + 1),
                color_identity=["G"],
                rarity=rarity,
                oracle_text="Whenever a land you control enters, put a +1/+1 counter on target creature.",
                legalities={"brawl": "legal"},
            )
        )
    # 12 nonbasic G/colorless lands: 6 owned, 6 unowned
    for i in range(300, 312):
        cards.append(
            _Card(
                f"Green Utility Land {i}",
                i,
                type_line="Land",
                cmc=0.0,
                color_identity=["G"],
                rarity="rare",
                legalities={"brawl": "legal"},
            )
        )

    db = _FakeDB(cards)
    collection: dict[int, int] = {100: 1, 103: 1, 104: 1}
    for i in range(200, 255):  # 55 owned spells
        collection[i] = 1
    for i in range(300, 306):  # 6 owned nonbasic lands
        collection[i] = 1

    seen_slugs: list[str] = []

    class _FakeEDHREC:
        def get_commander_page(self, slug: str) -> dict[str, Any] | None:
            seen_slugs.append(slug)
            if slug != commander_slug("Bristly Bill, Spine Sower"):
                return None
            spell_views = [
                {"name": "Sol Ring", "synergy": 0.95, "num_decks": 9000, "potential_decks": 9000},
                {"name": "Channel", "synergy": 0.9, "num_decks": 5000, "potential_decks": 9000},
                {"name": "Paper Only Card", "synergy": 0.9, "num_decks": 5000, "potential_decks": 9000},
                {
                    "name": "Completely Hallucinated Spell",
                    "synergy": 0.9,
                    "num_decks": 5000,
                    "potential_decks": 9000,
                },
            ] + [
                {
                    "name": f"Green Landfall Card {i}",
                    "synergy": 0.6 - (i - 200) * 0.005,
                    "num_decks": 4000,
                    "potential_decks": 9000,
                }
                for i in range(200, 270)
            ]
            land_views = [
                {"name": "Command Tower", "synergy": 0.5, "num_decks": 7000, "potential_decks": 9000}
            ] + [
                {
                    "name": f"Green Utility Land {i}",
                    "synergy": 0.4 - (i - 300) * 0.01,
                    "num_decks": 3000,
                    "potential_decks": 9000,
                }
                for i in range(300, 312)
            ]
            return {
                "land": 37,
                "nonbasic": 12,
                "container": {
                    "json_dict": {
                        "card": {
                            "name": "Bristly Bill, Spine Sower",
                            "color_identity": ["G"],
                            "num_decks": 8100,
                            "slug": slug,
                        },
                        "cardlists": [
                            {"header": "High Synergy Cards", "cardviews": spell_views[:15]},
                            {"header": "Creatures", "cardviews": spell_views[15:]},
                            {"header": "Lands", "cardviews": land_views},
                        ],
                    }
                },
            }

    res = brew_deck(
        ["Bristly Bill, Spine Sower"],
        format_name="competitive_brawl",
        wildcard_budget="owned_only",
        collection=collection,
        wildcards={"common": 0, "uncommon": 0, "rare": 0, "mythic": 0},
        card_db=db,
        edhrec_client=_FakeEDHREC(),
    )

    assert seen_slugs == ["bristly-bill-spine-sower"]
    assert res["ok"] is True
    assert res["legality"]["legal"] is True
    assert res["format_key"] == "competitive_brawl"
    assert res["piles"]["command_zone"] == [{"grp_id": 100, "count": 1, "name": "Bristly Bill, Spine Sower"}]
    main_total = sum(e["count"] for e in res["piles"]["main"])
    assert main_total == 99

    main_names = {e["name"] for e in res["piles"]["main"]}
    assert "Sol Ring" not in main_names
    assert "Channel" not in main_names
    assert "Paper Only Card" not in main_names
    assert "Completely Hallucinated Spell" not in main_names
    assert "Counterspell" not in main_names
    # Unowned rare spells (255..269) must NOT appear under owned_only
    assert not any(f"Green Landfall Card {i}" in main_names for i in range(255, 270))
    assert "Forest" in main_names
    assert res["wildcard_delta"]["spend"] == {}
    assert res["wildcard_delta"]["owned"] is True
    assert res["export_text"].startswith(f"About\nName {res['name']}\n\n")
    parsed_export = split_export(res["export_text"])
    assert parsed_export["commander"] == ["1 Bristly Bill, Spine Sower"]
    assert sum(parse_deck(parsed_export["mainboard"]).values()) == 99

    # Also test sparse/missing EDHREC page fallback (e.g. brand-new Alchemy commander)
    class _EmptyEDHREC:
        def get_commander_page(self, slug: str) -> None:
            return None

    fallback_res = brew_deck(
        ["Bristly Bill, Spine Sower"],
        format_name="competitive_brawl",
        wildcard_budget="owned_only",
        collection=collection,
        card_db=db,
        edhrec_client=_EmptyEDHREC(),
    )
    assert fallback_res["ok"] is True
    assert fallback_res["legality"]["legal"] is True
    assert sum(e["count"] for e in fallback_res["piles"]["main"]) == 99
    assert fallback_res["wildcard_delta"]["spend"] == {}


def test_minsc_and_boo_banned_as_commander_in_competitive_brawl():
    cards = _basic_cards() + [
        _Card(
            "Minsc & Boo, Timeless Heroes",
            100,
            type_line="Legendary Planeswalker — Minsc",
            cmc=4.0,
            color_identity=["R", "G"],
            rarity="mythic",
            legalities={"brawl": "legal"},
        ),
        _Card(
            "Ruby, Daring Tracker",
            101,
            type_line="Legendary Creature — Human Scout",
            cmc=2.0,
            color_identity=["R", "G"],
            rarity="uncommon",
            legalities={"brawl": "legal"},
        ),
        _Card(
            "Halana and Alena, Partners",
            102,
            type_line="Legendary Creature — Human Ranger",
            cmc=4.0,
            color_identity=["R", "G"],
            rarity="rare",
            legalities={"brawl": "legal"},
        ),
        _Card(
            "Wrenn and Six",
            103,
            type_line="Legendary Planeswalker — Wrenn",
            cmc=2.0,
            color_identity=["R", "G"],
            rarity="mythic",
            legalities={"brawl": "legal"},
        ),
        _Card(
            "Talrand, Sky Summoner",
            104,
            type_line="Legendary Creature — Merfolk Wizard",
            cmc=4.0,
            color_identity=["U"],
            rarity="rare",
            legalities={"brawl": "legal"},
        ),
    ]
    db = _FakeDB(cards)
    res = brew_deck(
        ["Minsc & Boo, Timeless Heroes"],
        format_name="competitive_brawl",
        collection={100: 1, 101: 1, 102: 1},
        card_db=db,
    )
    assert res["ok"] is False
    assert res["banned_commander_warning"] is True
    assert res["alternative_format"] == "brawl"
    assert "Ruby, Daring Tracker" in res["suggested_commanders"]
    assert "Halana and Alena, Partners" in res["suggested_commanders"]
    assert "Wrenn and Six" not in res["suggested_commanders"]
    assert "Minsc & Boo, Timeless Heroes" not in res["suggested_commanders"]
    assert "Talrand, Sky Summoner" not in res["suggested_commanders"]

    # Control: Minsc & Boo IS allowed in casual Brawl
    casual_cards = list(cards)
    for i in range(200, 265):
        casual_cards.append(
            _Card(
                f"Gruul Card {i}",
                i,
                type_line="Creature — Beast",
                cmc=3.0,
                color_identity=["R", "G"],
                rarity="common",
                legalities={"brawl": "legal"},
            )
        )
    casual_db = _FakeDB(casual_cards)
    casual_col = {100: 1, 101: 1, **{i: 1 for i in range(200, 265)}}

    class _NoEDHREC:
        def get_commander_page(self, slug: str) -> None:
            return None

    casual_res = brew_deck(
        ["Minsc & Boo, Timeless Heroes"],
        format_name="brawl",
        wildcard_budget="owned_only",
        collection=casual_col,
        card_db=casual_db,
        edhrec_client=_NoEDHREC(),
    )
    assert casual_res["ok"] is True
    assert casual_res["piles"]["command_zone"][0]["name"] == "Minsc & Boo, Timeless Heroes"
    assert sum(e["count"] for e in casual_res["piles"]["main"]) == 99


def test_two_card_standard_combo_brew_verifies_llm_and_passes_thinking_budget():
    cards = _basic_cards() + [
        _Card(
            "Bloodletter of Aclazotz",
            100,
            type_line="Creature — Vampire Demon",
            cmc=4.0,
            color_identity=["B"],
            rarity="mythic",
            oracle_text="If an opponent would lose life during your turn, they lose twice that much life instead.",
            legalities={"standard": "legal"},
            power="2",
        ),
        _Card(
            "Unstoppable Slasher",
            101,
            type_line="Creature — Zombie Assassin",
            cmc=3.0,
            color_identity=["B"],
            rarity="rare",
            oracle_text="Deathtouch. Whenever Unstoppable Slasher deals combat damage to a player, they lose half their life, rounded up.",
            legalities={"standard": "legal"},
            power="2",
        ),
        _Card(
            "Consider",
            102,
            type_line="Instant",
            cmc=1.0,
            color_identity=["U"],
            rarity="common",
            oracle_text="Surveil 1, then draw a card.",
            legalities={"standard": "legal"},
        ),
        _Card(
            "Cut Down",
            103,
            type_line="Instant",
            cmc=1.0,
            color_identity=["B"],
            rarity="uncommon",
            oracle_text="Destroy target creature with total power and toughness 5 or less.",
            legalities={"standard": "legal"},
        ),
        _Card(
            "Banned Standard Horror",
            104,
            type_line="Creature — Horror",
            cmc=3.0,
            color_identity=["B"],
            rarity="rare",
            oracle_text="Target opponent discards a card.",
            legalities={"standard": "banned"},
        ),
        _Card(
            "Llanowar Elves",
            105,
            type_line="Creature — Elf Druid",
            cmc=1.0,
            color_identity=["G"],
            rarity="common",
            oracle_text="{T}: Add {G}.",
            legalities={"standard": "legal"},
            power="1",
        ),
        _Card(
            "Unowned Mythic Demon",
            106,
            type_line="Creature — Demon",
            cmc=5.0,
            color_identity=["B"],
            rarity="mythic",
            oracle_text="Flying. Draw two cards.",
            legalities={"standard": "legal"},
            power="5",
        ),
        _Card(
            "Go for the Throat",
            107,
            type_line="Instant",
            cmc=2.0,
            color_identity=["B"],
            rarity="uncommon",
            oracle_text="Destroy target nonartifact creature.",
            legalities={"standard": "legal"},
        ),
        _Card(
            "Deep-Cavern Bat",
            108,
            type_line="Creature — Bat",
            cmc=2.0,
            color_identity=["B"],
            rarity="rare",
            oracle_text="Flying, lifelink. Look at target opponent's hand.",
            legalities={"standard": "legal"},
            power="1",
        ),
    ]
    # Add extra owned Dimir spells so we have >=36 spell copies
    for i in range(200, 212):
        cards.append(
            _Card(
                f"Dimir Synergy Spell {i}",
                i,
                type_line="Instant" if i % 2 == 0 else "Creature — Faerie Rogue",
                cmc=float((i % 3) + 1),
                color_identity=["U", "B"] if i % 3 == 0 else ["B"],
                rarity="common",
                oracle_text="Surveil 1. Target opponent loses 2 life. Draw a card.",
                legalities={"standard": "legal"},
                power="2",
            )
        )

    db = _FakeDB(cards)
    collection = {
        100: 4,  # Bloodletter
        101: 4,  # Slasher
        102: 4,  # Consider
        103: 4,  # Cut Down
        104: 4,  # Banned (owned, must still be rejected!)
        105: 4,  # Llanowar Elves (owned, off-color G, must be rejected!)
        # 106 Unowned Mythic Demon NOT in collection!
        107: 4,
        108: 4,
        **{i: 4 for i in range(200, 212)},
    }

    captured_calls: list[dict[str, Any]] = []

    class _MisbehavingLLM:
        def complete(self, system_prompt: str, user_prompt: str, **kwargs: Any) -> str:
            captured_calls.append({"system": system_prompt, "user": user_prompt, "kwargs": kwargs})
            return json.dumps(
                {
                    "deck_name": "Dimir Slasher Combo",
                    "how_it_wins": "Pair Unstoppable Slasher with Bloodletter of Aclazotz for lethal life loss.",
                    "cards": [
                        {"name": "Bloodletter of Aclazotz", "count": 4},
                        {"name": "Unstoppable Slasher", "count": 4},
                        {"name": "Totally Hallucinated Dragon", "count": 4},
                        {"name": "Banned Standard Horror", "count": 4},
                        {"name": "Llanowar Elves", "count": 4},
                        {"name": "Go for the Throat", "count": 7},  # >4 copies!
                        {"name": "Unowned Mythic Demon", "count": 2},
                        {"name": "Consider", "count": 4},
                        {"name": "Cut Down", "count": 4},
                        {"name": "Swamp", "count": 24},
                    ],
                }
            )

    meta_decks = [
        {
            "name": "Dimir Midrange",
            "mainboard": ["4 Unstoppable Slasher", "4 Cut Down", "25 Swamp"],
        }
    ]

    res = brew_deck(
        ["Bloodletter of Aclazotz", "Unstoppable Slasher"],
        format_name="standard",
        wildcard_budget="owned_only",
        archetype_hint="Dimir",
        collection=collection,
        card_db=db,
        meta_decks=meta_decks,
        llm_backend=_MisbehavingLLM(),
    )

    assert len(captured_calls) == 1
    kw = captured_calls[0]["kwargs"]
    assert kw["call_class"] == "background.deck_study"
    assert kw["enable_thinking"] is True
    assert kw["thinking_token_budget"] == 1536
    assert kw["max_tokens"] == 3500
    assert kw["temperature"] == 0.2

    assert res["ok"] is True
    assert res["legality"]["legal"] is True
    assert sum(e["count"] for e in res["piles"]["main"]) == 60

    counts_by_name = {e["name"]: e["count"] for e in res["piles"]["main"]}
    assert counts_by_name.get("Bloodletter of Aclazotz") == 4
    assert counts_by_name.get("Unstoppable Slasher") == 4
    assert counts_by_name.get("Go for the Throat", 0) <= 4
    assert "Totally Hallucinated Dragon" not in counts_by_name
    assert "Banned Standard Horror" not in counts_by_name
    assert "Llanowar Elves" not in counts_by_name
    assert "Unowned Mythic Demon" not in counts_by_name
    assert res["wildcard_delta"]["spend"] == {}
    assert res["wildcard_delta"]["owned"] is True
    assert res["export_text"].startswith("About\nName Dimir Slasher Combo\n\n")

    # Control: retrieve_synergy_candidates honors within_balance vs owned_only
    owned_cands = retrieve_synergy_candidates(
        [db.get_card_by_name("Bloodletter of Aclazotz")],
        format_key="standard",
        wildcard_budget="owned_only",
        collection=collection,
        card_db=db,
    )
    assert all(c["name"] != "Unowned Mythic Demon" for c in owned_cands)

    wc_cands = retrieve_synergy_candidates(
        [db.get_card_by_name("Bloodletter of Aclazotz")],
        format_key="standard",
        wildcard_budget="within_balance",
        collection=collection,
        wildcards={"mythic": 2},
        card_db=db,
    )
    assert any(c["name"] == "Unowned Mythic Demon" for c in wc_cands)


def test_adapt_netdeck_to_collection_replaces_unowned_cards_at_zero_wildcards():
    cards = _basic_cards() + [
        _Card(
            "Unowned Mythic Threat",
            100,
            type_line="Creature — Praetor",
            cmc=4.0,
            color_identity=["B"],
            rarity="mythic",
            oracle_text="Deathtouch. Whenever an opponent draws a card, they lose 2 life.",
            legalities={"standard": "legal"},
            power="4",
        ),
        _Card(
            "Unowned Rare Removal",
            101,
            type_line="Instant",
            cmc=2.0,
            color_identity=["B"],
            rarity="rare",
            oracle_text="Destroy target creature or planeswalker.",
            legalities={"standard": "legal"},
        ),
        _Card(
            "Owned Black Threat",
            102,
            type_line="Creature — Demon",
            cmc=4.0,
            color_identity=["B"],
            rarity="uncommon",
            oracle_text="Flying. Whenever this creature attacks, opponent loses 2 life.",
            legalities={"standard": "legal"},
            power="4",
        ),
        _Card(
            "Owned Black Removal",
            103,
            type_line="Instant",
            cmc=2.0,
            color_identity=["B"],
            rarity="common",
            oracle_text="Destroy target creature.",
            legalities={"standard": "legal"},
        ),
        _Card(
            "Owned Black Filler",
            104,
            type_line="Creature — Rat",
            cmc=2.0,
            color_identity=["B"],
            rarity="common",
            oracle_text="Target opponent discards a card.",
            legalities={"standard": "legal"},
            power="2",
        ),
    ]
    for i in range(200, 210):
        cards.append(
            _Card(
                f"Owned Core Spell {i}",
                i,
                type_line="Creature — Vampire",
                cmc=float((i % 3) + 1),
                color_identity=["B"],
                rarity="common",
                oracle_text="Lifelink.",
                legalities={"standard": "legal"},
                power="3",
            )
        )

    db = _FakeDB(cards)
    # Player owns 0 copies of 100 and 101, but owns 4 copies of 102, 103, 104, and 200..209
    collection = {102: 4, 103: 4, 104: 4, **{i: 4 for i in range(200, 210)}}

    # Netdeck: 4x Unowned Mythic Threat (100), 4x Unowned Rare Removal (101), 28 owned spells, 24 Swamps = 60 cards
    netdeck = {
        "name": "Mono Black Midrange",
        "format": "Standard",
        "main": [
            {"grp_id": 100, "count": 4},
            {"grp_id": 101, "count": 4},
            *[{"grp_id": i, "count": 4} for i in range(200, 207)],
            {"grp_id": 12, "count": 24},  # Swamp
        ],
    }

    res = adapt_netdeck_to_collection(
        netdeck,
        format_name="standard",
        collection=collection,
        wildcards={"common": 0, "uncommon": 0, "rare": 0, "mythic": 0},
        card_db=db,
    )

    assert res["ok"] is True
    assert res["original_name"] == "Mono Black Midrange"
    assert res["legality"]["legal"] is True
    assert sum(e["count"] for e in res["piles"]["main"]) == 60
    assert res["wildcard_delta"]["spend"] == {}
    assert res["wildcard_delta"]["owned"] is True

    final_counts = {e["name"]: e["count"] for e in res["piles"]["main"]}
    assert "Unowned Mythic Threat" not in final_counts
    assert "Unowned Rare Removal" not in final_counts
    # Same-role replacements selected!
    assert final_counts.get("Owned Black Threat") == 4
    assert final_counts.get("Owned Black Removal") == 4
    assert len(res["swaps"]) == 2
    assert res["export_text"].startswith(f"About\nName {res['name']}\n\n")


def test_brew_deck_errors_standard_brawl_and_llm_adapt():
    cards = _basic_cards() + [
        _Card(
            "Kellan, Daring Traveler",
            100,
            type_line="Legendary Creature — Human Faerie Scout",
            cmc=2.0,
            color_identity=["W"],
            rarity="rare",
            legalities={"standardbrawl": "legal"},
            power="2",
        ),
        _Card(
            "Unowned White Rare",
            101,
            type_line="Creature — Knight",
            cmc=2.0,
            color_identity=["W"],
            rarity="rare",
            legalities={"standard": "legal"},
            power="2",
        ),
    ]
    for i in range(200, 240):
        cards.append(
            _Card(
                f"White Weenie {i}",
                i,
                type_line="Creature — Human Soldier",
                cmc=float((i % 2) + 1),
                color_identity=["W"],
                rarity="common",
                legalities={"standardbrawl": "legal", "standard": "legal"},
                power="2",
            )
        )

    class _CardsDictOnlyDB:
        def __init__(self, items: list[_Card]) -> None:
            self.cards = {c.arena_id: c for c in items if c.arena_id > 0}

        def get_card_by_arena_id(self, aid: int) -> _Card | None:
            return self.cards.get(int(aid))

        def get_card_by_name(self, name: str) -> _Card | None:
            want = name.strip().lower()
            for c in self.cards.values():
                if c.name.lower() == want:
                    return c
            return None

    db = _CardsDictOnlyDB(cards)
    collection = {100: 1, **{i: 4 for i in range(200, 240)}}

    assert brew_deck([], card_db=db)["ok"] is False
    assert brew_deck(["Missing Card Name"], card_db=db)["ok"] is False

    class _NoEDHREC:
        def get_commander_page(self, slug: str) -> None:
            return None

    sb_res = brew_deck(
        ["Kellan, Daring Traveler"],
        format_name="Standard Brawl",
        wildcard_budget="owned_only",
        collection=collection,
        card_db=db,
        edhrec_client=_NoEDHREC(),
    )
    assert sb_res["ok"] is True
    assert sb_res["format_key"] == "standardbrawl"
    assert sum(e["count"] for e in sb_res["piles"]["main"]) == 59
    assert sb_res["piles"]["command_zone"][0]["name"] == "Kellan, Daring Traveler"
    assert sb_res["export_text"].startswith(f"About\nName {sb_res['name']}\n\n")

    # adapt_netdeck_to_collection with string-line netdeck and mocked llm_backend
    class _TuneLLM:
        def complete(self, system_prompt: str, user_prompt: str, **kwargs: Any) -> str:
            return json.dumps(
                {
                    "diagnosis": "Replace unowned rares with owned white creatures.",
                    "changes": [
                        {
                            "kind": "swap",
                            "pile": "main",
                            "cut_card": "Unowned White Rare",
                            "add_card": "White Weenie 200",
                            "count": 4,
                            "reason": "Owned curve replacement.",
                        }
                    ],
                }
            )

    adapted = adapt_netdeck_to_collection(
        {
            "name": "Mono White Humans",
            "mainboard": ["4 Unowned White Rare"]
            + [f"4 White Weenie {i}" for i in range(201, 209)]
            + ["24 Plains"],
        },
        format_name="standard",
        collection=collection,
        card_db=db,
        llm_backend=_TuneLLM(),
    )
    assert adapted["ok"] is True
    assert sum(e["count"] for e in adapted["piles"]["main"]) == 60
    assert adapted["wildcard_delta"]["spend"] == {}
    adapted_counts = {e["name"]: e["count"] for e in adapted["piles"]["main"]}
    assert "Unowned White Rare" not in adapted_counts
    assert adapted_counts.get("White Weenie 200") == 4
