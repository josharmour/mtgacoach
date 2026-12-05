"""Tests for banlists, caching, deck health summaries, and standalone website/deck_rules.py."""

from __future__ import annotations

import ast
import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import pytest

from arenamcp import cloud_sync
from arenamcp.deck_legality import (
    BANLIST_VERSION,
    BUILTIN_FORMAT_BANLISTS,
    COMPETITIVE_BRAWL_BANNED_AS_COMMANDER,
    banlist_alerts_for_decks,
    check_deck_legality,
    get_active_banlists,
    set_banlist_override,
    summarize_deck_health,
)


def _load_web_deck_rules():
    path = Path(__file__).resolve().parent.parent / "website" / "deck_rules.py"
    spec = importlib.util.spec_from_file_location("website_deck_rules", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["website_deck_rules"] = mod
    spec.loader.exec_module(mod)
    return mod


class _FakeCardInfo:
    def __init__(
        self,
        name: str,
        *,
        arena_id: int,
        type_line: str = "Creature",
        cmc: float = 2.0,
        color_identity: list[str] | None = None,
        rarity: str = "rare",
        oracle_text: str = "",
        legalities: dict[str, str] | None = None,
    ) -> None:
        self.name = name
        self.arena_id = arena_id
        self.type_line = type_line
        self.cmc = cmc
        self.colors = list(color_identity or [])
        self.color_identity = list(color_identity or [])
        self.rarity = rarity
        self.oracle_text = oracle_text
        self.legalities = dict(legalities or {})


class _FakeCardDB:
    def __init__(self) -> None:
        self.cards: dict[int, _FakeCardInfo] = {
            1: _FakeCardInfo(
                "Minsc & Boo, Timeless Heroes",
                arena_id=1,
                type_line="Legendary Planeswalker — Minsc",
                cmc=4,
                color_identity=["R", "G"],
                rarity="mythic",
                legalities={"brawl": "legal"},
            ),
            2: _FakeCardInfo(
                "Ruby, Daring Tracker",
                arena_id=2,
                type_line="Legendary Creature — Human Scout",
                cmc=2,
                color_identity=["R", "G"],
                rarity="uncommon",
                legalities={"brawl": "legal"},
            ),
            3: _FakeCardInfo(
                "Lightning Bolt",
                arena_id=3,
                type_line="Instant",
                cmc=1,
                color_identity=["R"],
                rarity="uncommon",
                legalities={"brawl": "legal", "timeless": "legal"},
            ),
            4: _FakeCardInfo(
                "Demonic Tutor",
                arena_id=4,
                type_line="Sorcery",
                cmc=2,
                color_identity=["B"],
                rarity="mythic",
                legalities={"brawl": "banned", "timeless": "restricted"},
            ),
            5: _FakeCardInfo(
                "Forest",
                arena_id=5,
                type_line="Basic Land — Forest",
                cmc=0,
                color_identity=["G"],
                rarity="common",
                legalities={"standard": "legal", "brawl": "legal", "timeless": "legal"},
            ),
            6: _FakeCardInfo(
                "Mountain",
                arena_id=6,
                type_line="Basic Land — Mountain",
                cmc=0,
                color_identity=["R"],
                rarity="common",
                legalities={"standard": "legal", "brawl": "legal", "timeless": "legal"},
            ),
            7: _FakeCardInfo(
                "Swamp",
                arena_id=7,
                type_line="Basic Land — Swamp",
                cmc=0,
                color_identity=["B"],
                rarity="common",
                legalities={"standard": "legal", "brawl": "legal", "timeless": "legal"},
            ),
            8: _FakeCardInfo(
                "Llanowar Elves",
                arena_id=8,
                type_line="Creature — Elf Druid",
                cmc=1,
                color_identity=["G"],
                rarity="common",
                legalities={"standard": "legal", "brawl": "legal"},
            ),
        }

    def get_card_by_arena_id(self, grp_id: int) -> _FakeCardInfo | None:
        return self.cards.get(int(grp_id))

    def get_card_by_name(self, name: str) -> _FakeCardInfo | None:
        want = name.strip().lower()
        for card in self.cards.values():
            if card.name.lower() == want:
                return card
        return None


def _brawl_deck(*, cmd_id: int = 1, fmt: str = "Brawl_Ladder") -> dict[str, Any]:
    return {
        "deck_id": "d-brawl",
        "name": "Gruul Brawl",
        "format": fmt,
        "command_zone": [{"grp_id": cmd_id, "count": 1}],
        "main": [
            {"grp_id": 2 if cmd_id != 2 else 1, "count": 1},
            {"grp_id": 3, "count": 1},
            {"grp_id": 8, "count": 1},
            {"grp_id": 5, "count": 48},
            {"grp_id": 6, "count": 48},
        ],
        "sideboard": [],
        "companions": [],
    }


@pytest.fixture(autouse=True)
def _reset_banlist_override():
    set_banlist_override(None)
    yield
    set_banlist_override(None)


def test_builtin_banlists_and_fetch_meta_banlists():
    assert BANLIST_VERSION == "2026-12-04"
    assert len(COMPETITIVE_BRAWL_BANNED_AS_COMMANDER) == 14
    assert (
        "minsc & boo, timeless heroes" in BUILTIN_FORMAT_BANLISTS["competitive_brawl"]["banned_as_commander"]
    )
    assert BUILTIN_FORMAT_BANLISTS["competitive_brawl"]["banned"] == ["channel"]
    assert set(BUILTIN_FORMAT_BANLISTS["timeless"]["restricted"]) == {
        "channel",
        "demonic tutor",
        "tibalt's trickery",
    }
    for fmt in (
        "competitive_brawl",
        "brawl",
        "standardbrawl",
        "standard",
        "historic",
        "alchemy",
        "pioneer",
        "timeless",
    ):
        assert {"banned_as_commander", "banned", "restricted"}.issubset(BUILTIN_FORMAT_BANLISTS[fmt])

    # fetch_meta_banlists succeeds on 200 and fails open on HTTP errors/exceptions
    def _ok_opener(method: str, url: str, body: bytes | None, headers: dict[str, str]) -> tuple[int, str]:
        assert method == "GET"
        assert url.endswith("/v1/meta/banlists")
        assert "Authorization" not in headers
        return 200, json.dumps(
            {"version": "2026-12-05", "formats": {"standard": {"banned": ["Up the Beanstalk"]}}}
        )

    res_ok = cloud_sync.fetch_meta_banlists(opener=_ok_opener)
    assert res_ok["ok"] is True
    assert res_ok["version"] == "2026-12-05"

    def _err_opener(method: str, url: str, body: bytes | None, headers: dict[str, str]) -> tuple[int, str]:
        return 503, "Service Unavailable"

    res_err = cloud_sync.fetch_meta_banlists(opener=_err_opener)
    assert res_err["ok"] is False

    def _boom_opener(*args: Any) -> tuple[int, str]:
        raise RuntimeError("offline")

    res_boom = cloud_sync.fetch_meta_banlists(opener=_boom_opener)
    assert res_boom["ok"] is False


def test_banlist_cache_offline_fallback_and_dynamic_override(tmp_path: Path):
    cache_file = tmp_path / "banlists.json"
    calls = 0

    def _fetcher() -> dict[str, Any]:
        nonlocal calls
        calls += 1
        return {
            "ok": True,
            "version": "2026-12-10",
            "formats": {"standard": {"banned": ["Llanowar Elves"]}},
        }

    # Initial fetch writes cache
    active1 = get_active_banlists(cache_path=cache_file, fetcher=_fetcher)
    assert active1["source"] == "network"
    assert "llanowar elves" in active1["formats"]["standard"]["banned"]
    assert cache_file.is_file()
    assert calls == 1

    # Fresh cache does not hit fetcher again
    active2 = get_active_banlists(cache_path=cache_file, fetcher=_fetcher)
    assert active2["source"] == "cache"
    assert calls == 1

    # Offline refresh failure falls back to stale/existing cache
    def _failing_fetcher() -> dict[str, Any]:
        return {"ok": False, "error": "network down"}

    active3 = get_active_banlists(refresh=True, cache_path=cache_file, fetcher=_failing_fetcher)
    assert active3["source"] == "cache"
    assert "llanowar elves" in active3["formats"]["standard"]["banned"]

    # Missing cache + offline falls back to builtin defaults
    missing_cache = tmp_path / "missing.json"
    active4 = get_active_banlists(cache_path=missing_cache, fetcher=_failing_fetcher)
    assert active4["source"] == "builtin"
    assert active4["formats"]["standard"]["banned"] == []

    # Dynamic override affects check_deck_legality and clears cleanly
    db = _FakeCardDB()
    std_deck = {
        "name": "Mono Green",
        "format": "Standard",
        "main": [{"grp_id": 8, "count": 4}, {"grp_id": 5, "count": 56}],
    }
    assert check_deck_legality(std_deck, card_db=db).legal is True

    set_banlist_override({"version": "hotfix", "formats": {"standard": {"banned": ["Llanowar Elves"]}}})
    rep_banned = check_deck_legality(std_deck, card_db=db)
    assert rep_banned.legal is False
    assert any(i.code == "banned" and "Llanowar Elves" in i.card_name for i in rep_banned.issues)

    set_banlist_override(None)
    assert check_deck_legality(std_deck, card_db=db).legal is True


def test_minsc_competitive_brawl_vs_casual_brawl_and_name_piles():
    db = _FakeCardDB()

    # Competitive Brawl with Minsc & Boo -> Banned Commander
    comp_rep = check_deck_legality(_brawl_deck(cmd_id=1, fmt="Brawl_Ladder"), card_db=db)
    assert comp_rep.legal is False
    assert any(i.code == "banned_as_commander" for i in comp_rep.issues)
    assert [s["name"] for s in comp_rep.suggested_commander_swaps] == ["Ruby, Daring Tracker"]

    # Casual Brawl with Minsc & Boo -> Legal
    casual_rep = check_deck_legality(_brawl_deck(cmd_id=1, fmt="Play_Brawl_Historic"), card_db=db)
    assert casual_rep.legal is True

    # Web-shaped deck using "commander"/"companion" and name-only entries (grp_id == 0)
    web_shaped = {
        "format": "Competitive Brawl",
        "commander": [{"name": "Minsc & Boo, Timeless Heroes", "count": 1}],
        "main": [
            {"name": "Ruby, Daring Tracker", "count": 1},
            {"name": "Forest", "count": 98},
        ],
    }
    web_rep = check_deck_legality(web_shaped, card_db=None)
    assert web_rep.legal is False
    assert any(
        i.code == "banned_as_commander" and i.card_name == "Minsc & Boo, Timeless Heroes"
        for i in web_rep.issues
    )


def test_timeless_restricted_one_of_and_controls():
    db = _FakeCardDB()
    illegal_timeless = {
        "name": "UB Control",
        "format": "Timeless",
        "main": [
            {"grp_id": 4, "count": 2},  # Demonic Tutor (restricted)
            {"grp_id": 7, "count": 58},
        ],
    }
    rep = check_deck_legality(illegal_timeless, card_db=db)
    assert rep.legal is False
    assert any(i.code == "copy_limit" and "Demonic Tutor" in i.card_name for i in rep.issues)

    # Control: 1 copy of Demonic Tutor + >4 basic Swamps is legal in Timeless
    legal_timeless = {
        "name": "UB Control",
        "format": "Timeless",
        "main": [
            {"grp_id": 4, "count": 1},
            {"grp_id": 7, "count": 59},
        ],
    }
    assert check_deck_legality(legal_timeless, card_db=db).legal is True


def test_summarize_deck_health_and_banlist_alerts():
    db = _FakeCardDB()

    # 1. Banned Commander
    h_banned_cmd = summarize_deck_health(_brawl_deck(cmd_id=1, fmt="Brawl_Ladder"), card_db=db)
    assert h_banned_cmd["status"] == "banned_commander"
    assert h_banned_cmd["pill_label"] == "Banned Commander"
    assert h_banned_cmd["tone"] == "bad"
    assert "Minsc & Boo, Timeless Heroes" in h_banned_cmd["banned_cards"]

    # 2. Illegal (N)
    short_std = {
        "deck_id": "d-short",
        "name": "Too Short",
        "format": "Standard",
        "main": [{"grp_id": 8, "count": 4}, {"grp_id": 5, "count": 20}],
    }
    h_illegal = summarize_deck_health(short_std, card_db=db)
    assert h_illegal["status"] == "illegal"
    assert h_illegal["pill_label"] == "Illegal (1)"
    assert h_illegal["tone"] == "bad"

    # 3. Missing N (basics do NOT count as missing)
    legal_std = {
        "deck_id": "d-std",
        "name": "Mono Green",
        "format": "Standard",
        "main": [{"grp_id": 8, "count": 4}, {"grp_id": 5, "count": 56}],
    }
    h_missing = summarize_deck_health(legal_std, card_db=db, collection={8: 1})
    assert h_missing["status"] == "missing"
    assert h_missing["pill_label"] == "Missing 3"
    assert h_missing["missing_count"] == 3
    assert h_missing["tone"] == "warn"

    # 4. Legal
    h_legal = summarize_deck_health(legal_std, card_db=db, collection={8: 4})
    assert h_legal["status"] == "legal"
    assert h_legal["pill_label"] == "Legal"
    assert h_legal["tone"] == "good"

    # 5. Unknown (empty / incomplete summary)
    h_unknown = summarize_deck_health({"deck_id": "d-empty", "name": "Summary Only", "main": []}, card_db=db)
    assert h_unknown["status"] == "unknown"
    assert h_unknown["pill_label"] == "Unknown"
    assert h_unknown["tone"] == "muted"

    # banlist_alerts_for_decks includes banned-commander / banned decks, excludes size-only or legal decks
    alerts = banlist_alerts_for_decks(
        [_brawl_deck(cmd_id=1, fmt="Brawl_Ladder"), short_std, legal_std],
        card_db=db,
    )
    assert len(alerts) == 1
    assert alerts[0]["deck_id"] == "d-brawl"
    assert alerts[0]["pill_label"] == "Banned Commander"
    assert "Minsc & Boo, Timeless Heroes" in alerts[0]["banned_cards"]


def test_website_deck_rules_has_zero_arenamcp_imports():
    path = Path(__file__).resolve().parent.parent / "website" / "deck_rules.py"
    source = path.read_text(encoding="utf-8")
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("arenamcp"), f"Forbidden import: {alias.name}"
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            assert not mod.startswith("arenamcp"), f"Forbidden from-import: {mod}"


def test_website_deck_rules_legality_alerts_tune_apply_brew_adapt(tmp_path: Path, monkeypatch):
    rules = _load_web_deck_rules()

    # MTGACOACH_BANLISTS_PATH override works for zero-release B&R updates
    override_file = tmp_path / "web_banlists.json"
    override_file.write_text(
        json.dumps({"version": "2026-12-06", "formats": {"standard": {"banned": ["Llanowar Elves"]}}}),
        encoding="utf-8",
    )
    monkeypatch.setenv("MTGACOACH_BANLISTS_PATH", str(override_file))
    payload = rules.get_banlists_payload()
    assert payload["version"] == "2026-12-06"
    assert "llanowar elves" in payload["formats"]["standard"]["banned"]
    monkeypatch.delenv("MTGACOACH_BANLISTS_PATH", raising=False)

    catalog = {
        "Minsc & Boo, Timeless Heroes": {
            "name": "Minsc & Boo, Timeless Heroes",
            "type_line": "Legendary Planeswalker — Minsc",
            "cmc": 4,
            "color_identity": ["R", "G"],
            "rarity": "mythic",
            "legalities": {"brawl": "legal"},
        },
        "Ruby, Daring Tracker": {
            "name": "Ruby, Daring Tracker",
            "type_line": "Legendary Creature — Human Scout",
            "cmc": 2,
            "color_identity": ["R", "G"],
            "rarity": "uncommon",
            "legalities": {"brawl": "legal"},
        },
        "Lightning Bolt": {
            "name": "Lightning Bolt",
            "type_line": "Instant",
            "cmc": 1,
            "color_identity": ["R"],
            "rarity": "uncommon",
            "oracle_text": "Lightning Bolt deals 3 damage to any target.",
            "legalities": {"brawl": "legal", "standard": "not_legal", "timeless": "legal"},
        },
        "Llanowar Elves": {
            "name": "Llanowar Elves",
            "type_line": "Creature — Elf Druid",
            "cmc": 1,
            "color_identity": ["G"],
            "rarity": "common",
            "legalities": {"brawl": "legal", "standard": "legal"},
        },
        "Goblin Guide": {
            "name": "Goblin Guide",
            "type_line": "Creature — Goblin Scout",
            "cmc": 1,
            "color_identity": ["R"],
            "rarity": "rare",
            "legalities": {"brawl": "legal", "standard": "legal"},
        },
        "Kumano Faces Kakkazan": {
            "name": "Kumano Faces Kakkazan",
            "type_line": "Enchantment — Saga",
            "cmc": 1,
            "color_identity": ["R"],
            "rarity": "uncommon",
            "legalities": {"brawl": "legal", "standard": "legal"},
        },
        "Stomping Ground": {
            "name": "Stomping Ground",
            "type_line": "Land — Mountain Forest",
            "cmc": 0,
            "color_identity": ["R", "G"],
            "rarity": "rare",
            "legalities": {"brawl": "legal", "standard": "legal"},
        },
        "Counterspell": {
            "name": "Counterspell",
            "type_line": "Instant",
            "cmc": 2,
            "color_identity": ["U"],
            "rarity": "rare",
            "oracle_text": "Counter target spell.",
            "legalities": {"brawl": "legal", "standard": "not_legal"},
        },
        "Demonic Tutor": {
            "name": "Demonic Tutor",
            "type_line": "Sorcery",
            "cmc": 2,
            "color_identity": ["B"],
            "rarity": "mythic",
            "legalities": {"brawl": "banned", "timeless": "restricted"},
        },
    }

    brawl_deck = {
        "id": "web-brawl-1",
        "name": "Minsc Gruul",
        "format": "Competitive Brawl",
        "commander": [{"name": "Minsc & Boo, Timeless Heroes", "count": 1}],
        "main": [
            {"name": "Ruby, Daring Tracker", "count": 1},
            {"name": "Lightning Bolt", "count": 1},
            {"name": "Llanowar Elves", "count": 1},
            {"name": "Forest", "count": 48},
            {"name": "Mountain", "count": 48},
        ],
    }

    rep_comp = rules.check_deck_legality_web(brawl_deck, catalog_by_name=catalog)
    assert rep_comp["legal"] is False
    assert rep_comp["status"] == "banned_commander"
    assert rep_comp["pill_label"] == "Banned Commander"
    assert [s["name"] for s in rep_comp["suggested_commander_swaps"]] == ["Ruby, Daring Tracker"]

    # Control: casual Brawl allows Minsc & Boo
    rep_casual = rules.check_deck_legality_web(brawl_deck, format_name="Brawl", catalog_by_name=catalog)
    assert rep_casual["legal"] is True
    assert rep_casual["pill_label"] == "Legal"

    # Timeless 2x Demonic Tutor fails copy_limit
    rep_tl = rules.check_deck_legality_web(
        {
            "format": "Timeless",
            "main": [{"name": "Demonic Tutor", "count": 2}, {"name": "Swamp", "count": 58}],
        },
        catalog_by_name=catalog,
    )
    assert rep_tl["legal"] is False
    assert any(i["code"] == "copy_limit" for i in rep_tl["issues"])

    # build_banlist_alerts
    alerts = rules.build_banlist_alerts([brawl_deck], catalog_by_name=catalog)
    assert len(alerts) == 1
    assert alerts[0]["deck_id"] == "web-brawl-1"

    # tune_deck_web: enforces strategic thinking ON, filters illegal/off-color/unowned when owned_only=True
    llm_calls: list[dict[str, Any]] = []

    def _fake_tune_llm(system: str, user: str, **kwargs: Any) -> str:
        llm_calls.append(kwargs)
        return json.dumps(
            {
                "diagnosis": "Swap Ruby to Command Zone and upgrade lands.",
                "changes": [
                    {
                        "kind": "swap",
                        "pile": "main",
                        "cut_card": "Forest",
                        "add_card": "Stomping Ground",
                        "count": 1,
                        "reason": "Dual land.",
                    },
                    {
                        "kind": "add",
                        "pile": "main",
                        "cut_card": "",
                        "add_card": "Counterspell",
                        "count": 1,
                        "reason": "Off-color should be rejected.",
                    },
                    {
                        "kind": "add",
                        "pile": "main",
                        "cut_card": "",
                        "add_card": "Goblin Guide",
                        "count": 1,
                        "reason": "Unowned card should be rejected under owned_only=True.",
                    },
                    {
                        "kind": "add",
                        "pile": "main",
                        "cut_card": "",
                        "add_card": "Fake Card",
                        "count": 1,
                        "reason": "Hallucinated card should be rejected.",
                    },
                ],
            }
        )

    col = {
        "Minsc & Boo, Timeless Heroes": 1,
        "Ruby, Daring Tracker": 1,
        "Stomping Ground": 1,
        "Llanowar Elves": 4,
    }
    tuned = rules.tune_deck_web(
        brawl_deck,
        owned_only=True,
        collection=col,
        catalog_by_name=catalog,
        llm_complete_fn=_fake_tune_llm,
    )
    assert llm_calls and llm_calls[0]["call_class"] == "background.deck_study"
    assert llm_calls[0]["enable_thinking"] is True
    assert llm_calls[0]["thinking_token_budget"] == 1536
    assert llm_calls[0]["max_tokens"] == 3500
    assert llm_calls[0]["temperature"] == 0.2

    req_swaps = [c for c in tuned["changes"] if c["source"] == "legality"]
    assert req_swaps and req_swaps[0]["category"] == "required"
    assert req_swaps[0]["default_checked"] is True
    added_names = [c["add_card"] for c in tuned["changes"]]
    assert "Stomping Ground" in added_names
    assert "Counterspell" not in added_names
    assert "Goblin Guide" not in added_names
    assert "Fake Card" not in added_names

    # Optional WC check when owned_only=False
    tuned_wc = rules.tune_deck_web(
        brawl_deck,
        owned_only=False,
        collection=col,
        catalog_by_name=catalog,
        llm_complete_fn=_fake_tune_llm,
    )
    guide_rows = [c for c in tuned_wc["changes"] if c["add_card"] == "Goblin Guide"]
    assert len(guide_rows) == 1
    assert guide_rows[0]["category"] == "optional_wc"
    assert guide_rows[0]["wildcard_cost"] == 1

    # apply_modification_changes_web keeps exact 100 cards in Brawl and doesn't mutate input
    updated_piles = rules.apply_modification_changes_web(brawl_deck, tuned["changes"])
    assert (
        len(brawl_deck["commander"]) == 1
        and brawl_deck["commander"][0]["name"] == "Minsc & Boo, Timeless Heroes"
    )
    assert updated_piles["commander"] == [{"name": "Ruby, Daring Tracker", "count": 1}]
    rep_after = rules.check_deck_legality_web(
        {"format": "Competitive Brawl", **updated_piles}, catalog_by_name=catalog
    )
    assert rep_after["legal"] is True

    # brew_deck_web: banned-commander warning in Competitive Brawl + owned-only Standard brew
    brew_brawl = rules.brew_deck_web(
        ["Minsc & Boo, Timeless Heroes"],
        format_name="Competitive Brawl",
        wildcard_budget="owned_only",
        collection=col,
        catalog_by_name=catalog,
    )
    assert any("banned as a commander" in w.lower() for w in brew_brawl["warnings"])
    assert brew_brawl["legality"]["legal"] is True
    assert brew_brawl["export_text"].startswith(f"About\nName {brew_brawl['name']}\n\n")

    brew_std = rules.brew_deck_web(
        ["Llanowar Elves"],
        format_name="Standard",
        wildcard_budget="owned_only",
        collection={"Llanowar Elves": 4, "Kumano Faces Kakkazan": 4},
        catalog_by_name=catalog,
    )
    assert brew_std["legality"]["legal"] is True
    assert brew_std["wildcard_delta"]["total"] == 0
    assert sum(r["count"] for r in brew_std["piles"]["main"]) == 60
    assert brew_std["export_text"].startswith(f"About\nName {brew_std['name']}\n\n")

    # adapt_deck_web: replaces unowned Goblin Guide (4x) with owned cards (0 WC)
    unowned_std = {
        "name": "Red Aggro",
        "format": "Standard",
        "main": [
            {"name": "Goblin Guide", "count": 4},
            {"name": "Mountain", "count": 56},
        ],
    }
    adapted = rules.adapt_deck_web(
        unowned_std,
        collection={"Kumano Faces Kakkazan": 4},
        catalog_by_name=catalog,
    )
    assert adapted["ok"] is True
    assert adapted["wildcard_delta"]["total"] == 0
    assert adapted["legality"]["legal"] is True
    assert adapted["swaps"] and adapted["swaps"][0]["add_card"] == "Kumano Faces Kakkazan"
    assert adapted["export_text"].startswith("About\nName Red Aggro\n\n")


def test_competitive_brawl_not_legal_and_cumulative_tuner_guards():
    from arenamcp.deck_tuner import _deterministic_legality_changes, validate_tune_changes

    rules = _load_web_deck_rules()
    db = _FakeCardDB()
    db.cards[10] = _FakeCardInfo(
        "Casual Only Banned",
        arena_id=10,
        type_line="Sorcery",
        cmc=2,
        color_identity=["R"],
        rarity="rare",
        legalities={"brawl": "banned", "timeless": "legal"},
    )
    db.cards[11] = _FakeCardInfo(
        "Paper Legacy Only",
        arena_id=11,
        type_line="Instant",
        cmc=1,
        color_identity=["R"],
        rarity="rare",
        legalities={"brawl": "not_legal", "timeless": "not_legal"},
    )
    db.cards[12] = _FakeCardInfo(
        "Rare Red A",
        arena_id=12,
        type_line="Creature — Goblin",
        cmc=2,
        color_identity=["R"],
        rarity="rare",
        legalities={"standard": "legal", "brawl": "legal"},
    )
    db.cards[13] = _FakeCardInfo(
        "Rare Red B",
        arena_id=13,
        type_line="Creature — Dragon",
        cmc=4,
        color_identity=["R"],
        rarity="rare",
        legalities={"standard": "legal", "brawl": "legal"},
    )

    web_catalog = {
        info.name: {
            "name": info.name,
            "grp_id": info.arena_id,
            "rarity": info.rarity,
            "type_line": info.type_line,
            "colors": "".join(info.color_identity),
            "color_identity": "".join(info.color_identity),
            "legalities": dict(info.legalities),
        }
        for info in db.cards.values()
    }

    # Competitive Brawl allows casual-Brawl-banned cards absent from its own banlist,
    # while rejecting legalities["brawl"] == "not_legal".
    comp_casual_ok = {
        "deck_id": "d-comp-ok",
        "name": "Comp Ok",
        "format": "Competitive Brawl",
        "command_zone": [{"grp_id": 2, "count": 1}],
        "main": [{"grp_id": 10, "count": 1}, {"grp_id": 5, "count": 49}, {"grp_id": 6, "count": 49}],
        "sideboard": [],
        "companions": [],
    }
    assert check_deck_legality(comp_casual_ok, card_db=db).legal is True
    assert (
        rules.check_deck_legality_web(
            {
                "format": "Competitive Brawl",
                "commander": [{"name": "Ruby, Daring Tracker", "count": 1}],
                "main": [
                    {"name": "Casual Only Banned", "count": 1},
                    {"name": "Forest", "count": 49},
                    {"name": "Mountain", "count": 49},
                ],
            },
            catalog_by_name=web_catalog,
        )["legal"]
        is True
    )

    comp_not_legal = {
        "deck_id": "d-comp-bad",
        "name": "Comp Not Legal",
        "format": "Competitive Brawl",
        "command_zone": [{"grp_id": 2, "count": 1}],
        "main": [{"grp_id": 11, "count": 1}, {"grp_id": 5, "count": 49}, {"grp_id": 6, "count": 49}],
        "sideboard": [],
        "companions": [],
    }
    rep_bad = check_deck_legality(comp_not_legal, card_db=db)
    assert rep_bad.legal is False
    assert any(i.code == "not_legal" and i.card_name == "Paper Legacy Only" for i in rep_bad.issues)

    rep_bad_web = rules.check_deck_legality_web(
        {
            "format": "Competitive Brawl",
            "commander": [{"name": "Ruby, Daring Tracker", "count": 1}],
            "main": [
                {"name": "Paper Legacy Only", "count": 1},
                {"name": "Forest", "count": 49},
                {"name": "Mountain", "count": 49},
            ],
        },
        catalog_by_name=web_catalog,
    )
    assert rep_bad_web["legal"] is False
    assert any(
        i["code"] == "not_legal" and i["card_name"] == "Paper Legacy Only" for i in rep_bad_web["issues"]
    )

    # _deterministic_legality_changes emits copy_limit cuts.
    over_copy_std = {
        "deck_id": "d-over-copy",
        "name": "Too Many Elves",
        "format": "Standard",
        "command_zone": [],
        "main": [{"grp_id": 8, "count": 5}, {"grp_id": 5, "count": 55}],
        "sideboard": [],
        "companions": [],
    }
    over_rep = check_deck_legality(over_copy_std, card_db=db)
    det_cuts = _deterministic_legality_changes(over_rep)
    assert any(c["kind"] == "cut" and c["cut_card"] == "Llanowar Elves" and c["count"] == 1 for c in det_cuts)

    # validate_tune_changes rejects brawl not_legal in comp brawl & enforces cumulative
    # copy limits, pile availability, and wildcard budget across batch proposals.
    comp_report = check_deck_legality(comp_casual_ok, card_db=db)
    assert (
        validate_tune_changes(
            [{"kind": "add", "pile": "main", "add_card": "Paper Legacy Only", "count": 1, "reason": "test"}],
            deck=comp_casual_ok,
            legality_report=comp_report,
            card_db=db,
        )
        == []
    )

    std_deck = {
        "deck_id": "d-std-batch",
        "name": "Gruul Batch",
        "format": "Standard",
        "command_zone": [],
        "main": [{"grp_id": 8, "count": 3}, {"grp_id": 5, "count": 57}],
        "sideboard": [],
        "companions": [],
    }
    std_report = check_deck_legality(std_deck, card_db=db)
    std_col = {8: 4, 5: 60}
    validated = validate_tune_changes(
        [
            {
                "kind": "add",
                "pile": "main",
                "add_card": "Llanowar Elves",
                "count": 3,
                "reason": "add up to 4",
            },
            {
                "kind": "swap",
                "pile": "main",
                "cut_card": "Forest",
                "add_card": "Llanowar Elves",
                "count": 2,
                "reason": "would exceed 4",
            },
            {"kind": "add", "pile": "main", "add_card": "Rare Red A", "count": 1, "reason": "1st rare wc"},
            {
                "kind": "add",
                "pile": "main",
                "add_card": "Rare Red B",
                "count": 1,
                "reason": "2nd rare exceeds wc",
            },
        ],
        deck=std_deck,
        legality_report=std_report,
        card_db=db,
        collection=std_col,
        wildcards={"rare": 1},
        owned_only=False,
    )
    elves_adds = [c for c in validated if c["add_card"] == "Llanowar Elves"]
    assert sum(int(c["count"]) for c in elves_adds) == 1
    rare_adds = [c["add_card"] for c in validated if c["add_card"].startswith("Rare Red")]
    assert rare_adds == ["Rare Red A"]

    # Web tune_deck_web mirrors the same cumulative copy limit, pile, and wildcard budget guards.
    web_std = {
        "name": "Gruul Batch",
        "format": "Standard",
        "main": [{"name": "Llanowar Elves", "count": 3}, {"name": "Mountain", "count": 57}],
    }
    web_tuned = rules.tune_deck_web(
        web_std,
        owned_only=False,
        collection={"Llanowar Elves": 4, "Mountain": 60},
        wildcards={"rare": 1},
        catalog_by_name=web_catalog,
        llm_complete_fn=lambda _s, _u, **_kw: json.dumps(
            {
                "summary": "Batch checks",
                "changes": [
                    {
                        "kind": "add",
                        "pile": "main",
                        "add_card": "Llanowar Elves",
                        "count": 3,
                        "reason": "fill 4x",
                    },
                    {
                        "kind": "swap",
                        "pile": "main",
                        "cut_card": "Mountain",
                        "add_card": "Llanowar Elves",
                        "count": 1,
                        "reason": "5th copy",
                    },
                    {"kind": "add", "pile": "main", "add_card": "Rare Red A", "count": 1, "reason": "rare 1"},
                    {"kind": "add", "pile": "main", "add_card": "Rare Red B", "count": 1, "reason": "rare 2"},
                ],
            }
        ),
    )
    web_elves = [c for c in web_tuned["changes"] if c["add_card"] == "Llanowar Elves"]
    assert sum(int(c["count"]) for c in web_elves) == 1
    web_rares = [c["add_card"] for c in web_tuned["changes"] if c["add_card"].startswith("Rare Red")]
    assert web_rares == ["Rare Red A"]

    # Timeless restricted 1-copy cap & active banlist overrides in validate_tune_changes.
    timeless_deck = {
        "deck_id": "d-timeless",
        "name": "Timeless Burn",
        "format": "Timeless",
        "command_zone": [],
        "main": [{"grp_id": 4, "count": 1}, {"grp_id": 6, "count": 59}],
        "sideboard": [],
        "companions": [],
    }
    timeless_rep = check_deck_legality(timeless_deck, card_db=db)
    assert timeless_rep.legal is True
    assert (
        validate_tune_changes(
            [
                {
                    "kind": "add",
                    "pile": "main",
                    "add_card": "Demonic Tutor",
                    "count": 2,
                    "reason": "restricted",
                }
            ],
            deck=timeless_deck,
            legality_report=timeless_rep,
            card_db=db,
        )
        == []
    )
    # suggested_commander_swaps skips brawl=not_legal commanders in Competitive Brawl.
    db.cards[14] = _FakeCardInfo(
        "Paper Only Commander",
        arena_id=14,
        type_line="Legendary Creature — Human Warrior",
        cmc=3,
        color_identity=["R", "G"],
        rarity="rare",
        legalities={"brawl": "not_legal"},
    )
    web_catalog["Paper Only Commander"] = {
        "name": "Paper Only Commander",
        "grp_id": 14,
        "rarity": "rare",
        "type_line": "Legendary Creature — Human Warrior",
        "colors": "RG",
        "color_identity": "RG",
        "legalities": {"brawl": "not_legal"},
    }
    brawl_with_not_legal_cmd = {
        "deck_id": "d-cmd-swap",
        "name": "Swap Guard",
        "format": "Competitive Brawl",
        "command_zone": [{"grp_id": 1, "count": 1}],
        "main": [
            {"grp_id": 2, "count": 1},
            {"grp_id": 14, "count": 1},
            {"grp_id": 5, "count": 49},
            {"grp_id": 6, "count": 48},
        ],
        "sideboard": [],
        "companions": [],
    }
    rep_swap = check_deck_legality(brawl_with_not_legal_cmd, card_db=db)
    assert [s["name"] for s in rep_swap.suggested_commander_swaps] == ["Ruby, Daring Tracker"]
    web_swap = rules.check_deck_legality_web(
        {
            "format": "Competitive Brawl",
            "commander": [{"name": "Minsc & Boo, Timeless Heroes", "count": 1}],
            "main": [
                {"name": "Ruby, Daring Tracker", "count": 1},
                {"name": "Paper Only Commander", "count": 1},
                {"name": "Forest", "count": 49},
                {"name": "Mountain", "count": 48},
            ],
        },
        catalog_by_name=web_catalog,
    )
    assert [s["name"] for s in web_swap["suggested_commander_swaps"]] == ["Ruby, Daring Tracker"]
