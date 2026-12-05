"""Tests for Deck Builder v2 website APIs, legality enrichment, revisions, and AI endpoints."""

from __future__ import annotations

import asyncio
import json
import re
import sys
import time
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")
from fastapi.testclient import TestClient
from tests.website_app import WEBSITE_DIR, load_website_app

PATRON_KEY = "sk-patron-deckv2-1"
PATRON_KEY_2 = "sk-patron-deckv2-2"


@pytest.fixture()
def site(tmp_path: Path, monkeypatch):
    (tmp_path / "templates").symlink_to(WEBSITE_DIR / "templates", target_is_directory=True)
    (tmp_path / "static").symlink_to(WEBSITE_DIR / "static", target_is_directory=True)
    monkeypatch.setenv("DISCORD_INVITE_URL", "https://discord.gg/mtgacoach-test")
    app, db, patreon = load_website_app(tmp_path, monkeypatch)
    patreon._record_key("deck1@example.com", "Deck User One", PATRON_KEY, "Patreon test 1")
    patreon._record_key("deck2@example.com", "Deck User Two", PATRON_KEY_2, "Patreon test 2")
    profiles = sys.modules["profiles"]
    profiles._DECK_AI_RATE_BUCKETS.clear()
    with TestClient(app.app) as client:
        yield client, db, app, profiles


def _auth_header(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


def _seed_catalog_and_minsc_deck(client: TestClient, now: float) -> tuple[str, str]:
    sync = client.post(
        "/v1/sync/push",
        headers=_auth_header(PATRON_KEY),
        json={
            "catalog_entries": [
                {
                    "name": "Minsc & Boo, Timeless Heroes",
                    "rarity": "mythic",
                    "grp_id": 1001,
                    "colors": "RG",
                    "mana_cost": "{2}{R}{G}",
                    "type_line": "Legendary Planeswalker — Minsc",
                },
                {
                    "name": "Ruby, Daring Tracker",
                    "rarity": "uncommon",
                    "grp_id": 1002,
                    "colors": "RG",
                    "mana_cost": "{R}{G}",
                    "type_line": "Legendary Creature — Human Scout",
                },
                {
                    "name": "Lightning Bolt",
                    "rarity": "rare",
                    "grp_id": 1003,
                    "colors": "R",
                    "mana_cost": "{R}",
                    "type_line": "Instant",
                },
                {
                    "name": "Llanowar Elves",
                    "rarity": "common",
                    "grp_id": 1004,
                    "colors": "G",
                    "mana_cost": "{G}",
                    "type_line": "Creature — Elf Druid",
                },
                {
                    "name": "Stomping Ground",
                    "rarity": "rare",
                    "grp_id": 1005,
                    "colors": "RG",
                    "mana_cost": "",
                    "type_line": "Land — Mountain Forest",
                },
                {
                    "name": "Counterspell",
                    "rarity": "uncommon",
                    "grp_id": 1006,
                    "colors": "U",
                    "mana_cost": "{U}{U}",
                    "type_line": "Instant",
                },
                {
                    "name": "Goblin Guide",
                    "rarity": "rare",
                    "grp_id": 1007,
                    "colors": "R",
                    "mana_cost": "{R}",
                    "type_line": "Creature — Goblin Scout",
                },
                {
                    "name": "Kumano Faces Kakkazan",
                    "rarity": "uncommon",
                    "grp_id": 1008,
                    "colors": "R",
                    "mana_cost": "{R}",
                    "type_line": "Enchantment — Saga",
                },
                {
                    "name": "Forest",
                    "rarity": "common",
                    "grp_id": 1009,
                    "colors": "G",
                    "type_line": "Basic Land — Forest",
                },
                {
                    "name": "Mountain",
                    "rarity": "common",
                    "grp_id": 1010,
                    "colors": "R",
                    "type_line": "Basic Land — Mountain",
                },
            ],
            "collection": {
                "cards_by_name": {
                    "Minsc & Boo, Timeless Heroes": 1,
                    "Ruby, Daring Tracker": 1,
                    "Lightning Bolt": 4,
                    "Llanowar Elves": 4,
                    "Stomping Ground": 1,
                    "Kumano Faces Kakkazan": 4,
                    "Forest": 60,
                    "Mountain": 60,
                },
                "wildcards": {"common": 10, "uncommon": 5, "rare": 2, "mythic": 1},
            },
            "decks": [
                {
                    "arena_deck_id": "arena-minsc-1",
                    "deck_identity": "ident-minsc-v1",
                    "name": "Minsc Gruul",
                    "format": "competitive_brawl",
                    "is_public": True,
                    "commander": [{"name": "Minsc & Boo, Timeless Heroes", "count": 1}],
                    "main": [
                        {"name": "Ruby, Daring Tracker", "count": 1},
                        {"name": "Lightning Bolt", "count": 1},
                        {"name": "Llanowar Elves", "count": 1},
                        {"name": "Forest", "count": 48},
                        {"name": "Mountain", "count": 48},
                    ],
                },
                {
                    "arena_deck_id": "arena-std-1",
                    "deck_identity": "ident-std-v1",
                    "name": "Gruul Basics",
                    "format": "standard",
                    "is_public": False,
                    "main": [
                        {"name": "Llanowar Elves", "count": 4},
                        {"name": "Kumano Faces Kakkazan", "count": 4},
                        {"name": "Forest", "count": 26},
                        {"name": "Mountain", "count": 26},
                    ],
                },
            ],
            "matches": [
                {
                    "match_id": "mb-1",
                    "played_at": now - 300,
                    "result": "loss",
                    "format_name": "Brawl_Ladder",
                    "deck_name": "Minsc Gruul",
                    "deck_identity": "ident-minsc-v1",
                    "opponent_colors": "UB",
                    "turns": 5,
                },
                {
                    "match_id": "mb-2",
                    "played_at": now - 200,
                    "result": "win",
                    "format_name": "Brawl_Ladder",
                    "deck_name": "Minsc Gruul",
                    "deck_identity": "ident-minsc-v1",
                    "opponent_colors": "W",
                    "turns": 6,
                },
            ],
        },
    )
    assert sync.status_code == 200

    decks_resp = client.get("/v1/decks", headers=_auth_header(PATRON_KEY))
    assert decks_resp.status_code == 200
    decks = {d["name"]: d for d in decks_resp.json()["decks"]}
    return decks["Minsc Gruul"]["id"], decks["Gruul Basics"]["id"]


def test_meta_banlists_endpoint(site) -> None:
    client, _db, _app, _profiles = site
    res = client.get("/v1/meta/banlists")
    assert res.status_code == 200
    assert res.headers["cache-control"] == "public, max-age=300"
    payload = res.json()
    assert payload["ok"] is True
    assert "minsc & boo, timeless heroes" in payload["formats"]["competitive_brawl"]["banned_as_commander"]
    assert payload["formats"]["brawl"]["banned_as_commander"] == []


def test_minsc_competitive_brawl_legality_and_banlist_alerts(site) -> None:
    client, _db, _app, _profiles = site
    now = time.time()
    minsc_id, std_id = _seed_catalog_and_minsc_deck(client, now)

    decks_res = client.get("/v1/decks", headers=_auth_header(PATRON_KEY))
    assert decks_res.status_code == 200
    body = decks_res.json()
    by_id = {d["id"]: d for d in body["decks"]}

    minsc = by_id[minsc_id]
    assert minsc["format"] == "competitive_brawl"
    assert minsc["legality"]["legal"] is False
    assert minsc["legality"]["status"] == "banned_commander"
    assert minsc["legality"]["pill_label"] == "Banned Commander"
    assert [s["name"] for s in minsc["legality"]["suggested_commander_swaps"]] == ["Ruby, Daring Tracker"]
    assert minsc["recent_form"] == ["W", "L"]

    std = by_id[std_id]
    assert std["legality"]["legal"] is True
    assert std["legality"]["pill_label"] == "Legal"

    alerts = body["banlist_alerts"]
    assert len(alerts) == 1
    assert alerts[0]["deck_id"] == minsc_id
    assert "Minsc & Boo, Timeless Heroes" in alerts[0]["banned_cards"]

    me = client.get("/v1/profile/me", headers=_auth_header(PATRON_KEY)).json()
    assert len(me["banlist_alerts"]) == 1
    assert me["banlist_alerts"][0]["deck_id"] == minsc_id
    me_minsc = next(d for d in me["decks"] if d["id"] == minsc_id)
    assert me_minsc["legality"]["pill_label"] == "Banned Commander"
    assert me_minsc["recent_form"] == ["W", "L"]


def test_strategic_llm_helper_payload_and_fail_open(site, monkeypatch) -> None:
    _client, _db, _app, profiles = site
    providers = sys.modules["providers"]
    state = sys.modules["state"]
    monkeypatch.delenv("LITELLM_URL", raising=False)
    monkeypatch.delenv("LITELLM_MASTER_KEY", raising=False)

    # No provider configured -> fails open to None
    state.router.providers = []
    assert asyncio.run(profiles._call_strategic_llm("sys", "usr")) is None

    captured: list[dict[str, Any]] = []

    class FakeResp:
        def __init__(self, status_code: int, payload: dict[str, Any]):
            self.status_code = status_code
            self._payload = payload

        def json(self) -> dict[str, Any]:
            return self._payload

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url: str, json: dict[str, Any], headers: dict[str, str], timeout: float):
            captured.append({"url": url, "json": json, "headers": headers})
            return FakeResp(200, {"choices": [{"message": {"content": '{"diagnosis": "ok"}'}}]})

    monkeypatch.setattr(profiles.httpx, "AsyncClient", FakeAsyncClient)
    state.router.providers = [
        providers.Provider(
            name="coach-gateway",
            base_url="https://api.example.test/v1",
            api_key="sk-test-gateway",
            models=["current"],
        )
    ]

    out = asyncio.run(profiles._call_strategic_llm("sys prompt", "usr prompt"))
    assert out == '{"diagnosis": "ok"}'
    assert len(captured) == 1
    req = captured[0]["json"]
    assert req["model"] == "current"
    assert req["temperature"] == 0.2
    assert req["max_tokens"] == 3500
    assert req["metadata"] == {"call_class": "background.deck_study"}
    assert req["extra_body"] == {
        "chat_template_kwargs": {"enable_thinking": True},
        "thinking_token_budget": 1536,
    }

    # HTTP error -> fails open to None
    class FailingAsyncClient(FakeAsyncClient):
        async def post(self, url: str, json: dict[str, Any], headers: dict[str, str], timeout: float):
            raise RuntimeError("upstream timeout")

    monkeypatch.setattr(profiles.httpx, "AsyncClient", FailingAsyncClient)
    assert asyncio.run(profiles._call_strategic_llm("sys", "usr")) is None


def test_modifications_auth_csrf_ratelimit_and_validation(site, monkeypatch) -> None:
    client, _db, _app, profiles = site
    now = time.time()
    minsc_id, _std_id = _seed_catalog_and_minsc_deck(client, now)

    # Unauthenticated -> 401
    assert client.post(f"/v1/decks/{minsc_id}/modifications", json={}).status_code == 401

    # Non-owner -> 404
    other = client.post(
        f"/v1/decks/{minsc_id}/modifications",
        headers=_auth_header(PATRON_KEY_2),
        json={},
    )
    assert other.status_code == 404

    # Cookie session requires CSRF
    mint = client.post("/v1/profile/login-token", headers=_auth_header(PATRON_KEY)).json()
    tok = parse_qs(urlparse(mint["login_url"]).query)["token"][0]
    client.get(f"/profile/auth/exchange?token={tok}", follow_redirects=False)
    prof_html = client.get("/profile").text
    csrf = re.search(r'data-csrf="([^"]+)"', prof_html).group(1)

    no_csrf = client.post(f"/v1/decks/{minsc_id}/modifications", json={})
    assert no_csrf.status_code == 403

    seen_prompts: list[tuple[str, str]] = []

    async def fake_llm(sys_p: str, usr_p: str) -> str:
        seen_prompts.append((sys_p, usr_p))
        return json.dumps(
            {
                "diagnosis": "Upgrade mana base against UB.",
                "changes": [
                    {
                        "kind": "swap",
                        "pile": "main",
                        "cut_card": "Forest",
                        "add_card": "Stomping Ground",
                        "count": 1,
                        "reason": "Owned dual land improves color fixing.",
                    },
                    {
                        "kind": "add",
                        "pile": "main",
                        "cut_card": "",
                        "add_card": "Counterspell",
                        "count": 1,
                        "reason": "Off-color must be rejected.",
                    },
                    {
                        "kind": "add",
                        "pile": "main",
                        "cut_card": "",
                        "add_card": "Goblin Guide",
                        "count": 1,
                        "reason": "Unowned must be rejected when owned_only=True.",
                    },
                    {
                        "kind": "add",
                        "pile": "main",
                        "cut_card": "",
                        "add_card": "Totally Fake Card",
                        "count": 1,
                        "reason": "Hallucinated card must be rejected.",
                    },
                ],
            }
        )

    monkeypatch.setattr(profiles, "_call_strategic_llm", fake_llm)

    res = client.post(
        f"/v1/decks/{minsc_id}/modifications",
        headers={"X-CSRF-Token": csrf},
        json={"goal": "fix commander and mana", "owned_only": True},
    )
    assert res.status_code == 200
    data = res.json()
    assert data["ok"] is True
    assert data["legal"] is False
    assert seen_prompts and "UB" in seen_prompts[0][1]  # recent loss opponent color passed to LLM

    changes = data["changes"]
    cmd_swaps = [c for c in changes if c["kind"] == "swap_commander"]
    assert cmd_swaps and cmd_swaps[0]["add_card"] == "Ruby, Daring Tracker"
    assert cmd_swaps[0]["cut_card"] == "Minsc & Boo, Timeless Heroes"
    assert cmd_swaps[0]["category"] == "required"
    assert cmd_swaps[0]["default_checked"] is True

    added_names = [c["add_card"] for c in changes]
    assert "Stomping Ground" in added_names
    assert "Counterspell" not in added_names
    assert "Goblin Guide" not in added_names
    assert "Totally Fake Card" not in added_names

    # Rate limit: 10 allowed per 60s, 11th returns 429
    profiles._DECK_AI_RATE_BUCKETS.clear()
    for _ in range(10):
        ok_call = client.post(
            f"/v1/decks/{minsc_id}/modifications",
            headers={"X-CSRF-Token": csrf},
            json={},
        )
        assert ok_call.status_code == 200
    limited = client.post(
        f"/v1/decks/{minsc_id}/modifications",
        headers={"X-CSRF-Token": csrf},
        json={},
    )
    assert limited.status_code == 429
    profiles._DECK_AI_RATE_BUCKETS.clear()


def test_apply_modifications_preserves_arena_id_queues_and_tracks_progression(site) -> None:
    client, _db, _app, _profiles = site
    now = time.time()
    minsc_id, _std_id = _seed_catalog_and_minsc_deck(client, now)

    # Non-owner cannot apply
    assert (
        client.post(
            f"/v1/decks/{minsc_id}/modifications/apply",
            headers=_auth_header(PATRON_KEY_2),
            json={"changes": [{"kind": "cut", "pile": "main", "cut_card": "Forest", "count": 1}]},
        ).status_code
        == 404
    )

    # Apply commander swap + Stomping Ground swap; ignore unchecked item
    apply_res = client.post(
        f"/v1/decks/{minsc_id}/modifications/apply",
        headers=_auth_header(PATRON_KEY),
        json={
            "queue_for_arena": True,
            "changes": [
                {
                    "kind": "swap_commander",
                    "pile": "commander",
                    "cut_card": "Minsc & Boo, Timeless Heroes",
                    "add_card": "Ruby, Daring Tracker",
                    "count": 1,
                    "checked": True,
                },
                {
                    "kind": "swap",
                    "pile": "main",
                    "cut_card": "Forest",
                    "add_card": "Stomping Ground",
                    "count": 1,
                    "checked": True,
                },
                {
                    "kind": "cut",
                    "pile": "main",
                    "cut_card": "Lightning Bolt",
                    "count": 1,
                    "checked": False,
                },
            ],
        },
    )
    assert apply_res.status_code == 200
    applied = apply_res.json()
    assert applied["ok"] is True
    assert applied["applied_count"] == 2
    deck = applied["deck"]
    assert deck["arena_deck_id"] == "arena-minsc-1"
    assert deck["sync_to_arena_status"] == "pending"
    assert deck["legality"]["legal"] is True
    assert deck["legality"]["pill_label"] == "Legal"
    assert [c["name"] for c in deck["commander"]] == ["Ruby, Daring Tracker"]
    assert any(c["name"] == "Lightning Bolt" for c in deck["main"])
    assert deck["export_text"].startswith("About\nName Minsc Gruul\n\n")

    # Pending decks queue returns arena_deck_id
    pending = client.get("/v1/sync/pending-decks", headers=_auth_header(PATRON_KEY)).json()["decks"]
    assert len(pending) == 1
    assert pending[0]["id"] == minsc_id
    assert pending[0]["arena_deck_id"] == "arena-minsc-1"
    assert pending[0]["export_text"].startswith("About\nName Minsc Gruul\n\n")

    # Revision progression shows before (1W-1L) and after (2W-0L) once new matches arrive
    new_ident = deck["deck_identity"]
    after_ts = time.time() + 1.0
    client.post(
        "/v1/sync/push",
        headers=_auth_header(PATRON_KEY),
        json={
            "matches": [
                {
                    "match_id": "mb-3",
                    "played_at": after_ts,
                    "result": "win",
                    "format_name": "Brawl_Ladder",
                    "deck_name": "Minsc Gruul",
                    "deck_identity": new_ident,
                },
                {
                    "match_id": "mb-4",
                    "played_at": after_ts + 10,
                    "result": "win",
                    "format_name": "Brawl_Ladder",
                    "deck_name": "Minsc Gruul",
                    "deck_identity": new_ident,
                },
            ]
        },
    )

    refreshed = client.get("/v1/decks", headers=_auth_header(PATRON_KEY)).json()["decks"]
    minsc_after = next(d for d in refreshed if d["id"] == minsc_id)
    assert minsc_after["recent_form"] == ["W", "W", "W", "L"]
    prog = minsc_after["revision_progression"]
    assert prog["has_progression"] is True
    assert prog["before"]["wins"] == 1 and prog["before"]["losses"] == 1
    assert prog["after"]["wins"] == 2 and prog["after"]["losses"] == 0
    assert "Before edit" in prog["summary_text"] and "After edit" in prog["summary_text"]

    # Public deck detail page renders 200 cleanly with the enriched context
    detail = client.get(f"/decks/{minsc_after['slug']}")
    assert detail.status_code == 200

    # PATCH /v1/decks/{id} also records a deck_revisions entry when deck_identity changes
    patch_res = client.patch(
        f"/v1/decks/{minsc_id}",
        headers=_auth_header(PATRON_KEY),
        json={"name": "Ruby Gruul Revised", "main": deck["main"][:-1]},
    )
    assert patch_res.status_code == 200
    assert patch_res.json()["deck"]["revision_progression"]["revision_count"] >= 2


def test_brew_deck_endpoint_legal_and_banned_commander_warning(site) -> None:
    client, _db, _app, _profiles = site
    _seed_catalog_and_minsc_deck(client, time.time())

    # Standard owned-only brew
    std_brew = client.post(
        "/v1/decks/brew",
        headers=_auth_header(PATRON_KEY),
        json={
            "seed_cards": ["Llanowar Elves"],
            "format": "standard",
            "wildcard_budget": "owned_only",
        },
    )
    assert std_brew.status_code == 200
    sb = std_brew.json()
    assert sb["ok"] is True
    assert sb["legality"]["legal"] is True
    assert sb["wildcard_delta"]["total"] == 0
    assert sum(c["count"] for c in sb["piles"]["main"]) == 60
    assert sb["export_text"].startswith(f"About\nName {sb['name']}\n\n")

    # Competitive Brawl brew seeded with Minsc & Boo warns and promotes legal commander
    brawl_brew = client.post(
        "/v1/decks/brew",
        headers=_auth_header(PATRON_KEY),
        json={
            "seed_cards": ["Minsc & Boo, Timeless Heroes"],
            "format": "competitive_brawl",
            "wildcard_budget": "owned_only",
        },
    )
    assert brawl_brew.status_code == 200
    bb = brawl_brew.json()
    assert bb["ok"] is True
    assert bb["legality"]["legal"] is True
    assert any("banned as a commander" in w.lower() for w in bb["warnings"])
    assert bb["piles"]["commander"][0]["name"] == "Ruby, Daring Tracker"
    assert bb["export_text"].startswith(f"About\nName {bb['name']}\n\n")


def test_adapt_deck_endpoint_zero_wildcards_and_visibility(site) -> None:
    client, _db, _app, _profiles = site
    _seed_catalog_and_minsc_deck(client, time.time())

    # User 2 creates a public deck containing unowned Goblin Guide + a private deck
    pub_res = client.post(
        "/v1/decks",
        headers=_auth_header(PATRON_KEY_2),
        json={
            "name": "Netdeck Red",
            "format": "standard",
            "is_public": True,
            "main": [
                {"name": "Goblin Guide", "count": 4},
                {"name": "Mountain", "count": 56},
            ],
        },
    )
    assert pub_res.status_code == 201
    pub_id = pub_res.json()["deck"]["id"]

    priv_res = client.post(
        "/v1/decks",
        headers=_auth_header(PATRON_KEY_2),
        json={
            "name": "Secret Red",
            "format": "standard",
            "is_public": False,
            "main": [
                {"name": "Goblin Guide", "count": 4},
                {"name": "Mountain", "count": 56},
            ],
        },
    )
    assert priv_res.status_code == 201
    priv_id = priv_res.json()["deck"]["id"]

    # User 1 cannot adapt User 2's private deck -> 404
    assert (
        client.post(
            f"/v1/decks/{priv_id}/adapt",
            headers=_auth_header(PATRON_KEY),
            json={},
        ).status_code
        == 404
    )

    # User 1 adapts User 2's public deck -> 0-WC legal list using owned Kumano Faces Kakkazan
    adapted_res = client.post(
        f"/v1/decks/{pub_id}/adapt",
        headers=_auth_header(PATRON_KEY),
        json={},
    )
    assert adapted_res.status_code == 200
    adapted = adapted_res.json()
    assert adapted["ok"] is True
    assert adapted["wildcard_delta"]["total"] == 0
    assert adapted["legality"]["legal"] is True
    assert adapted["swaps"]
    assert adapted["swaps"][0]["cut_card"] == "Goblin Guide"
    assert adapted["swaps"][0]["add_card"] == "Kumano Faces Kakkazan"
    assert adapted["export_text"].startswith("About\nName Netdeck Red\n\n")


def test_v2_modifications_validation_wildcards_and_discover_catalog_enrichment(site) -> None:
    client, _db, _app, _profiles = site
    now = time.time()
    minsc_id, std_id = _seed_catalog_and_minsc_deck(client, now)

    # Seed catalog cards with explicit color_identity & legalities (empty colors case + brawl not_legal).
    sync_extra = client.post(
        "/v1/sync/push",
        headers=_auth_header(PATRON_KEY),
        json={
            "catalog_entries": [
                {
                    "name": "Golos, Tireless Pilgrim",
                    "rarity": "mythic",
                    "grp_id": 2001,
                    "colors": "",
                    "color_identity": "WUBRG",
                    "mana_cost": "{5}",
                    "type_line": "Legendary Artifact Creature — Scout",
                    "legalities": {"brawl": "banned", "historic": "legal"},
                },
                {
                    "name": "Force of Will",
                    "rarity": "mythic",
                    "grp_id": 2002,
                    "colors": "U",
                    "color_identity": "U",
                    "mana_cost": "{3}{U}{U}",
                    "type_line": "Instant",
                    "legalities": {"brawl": "not_legal", "timeless": "legal"},
                },
                {
                    "name": "Monastery Swiftspear",
                    "rarity": "uncommon",
                    "grp_id": 2003,
                    "colors": "R",
                    "color_identity": "R",
                    "mana_cost": "{R}",
                    "type_line": "Creature — Human Monk",
                    "legalities": {"standard": "legal", "brawl": "legal"},
                },
            ],
            "decks": [
                {
                    "arena_deck_id": "arena-discover-brawl",
                    "deck_identity": "ident-discover-1",
                    "name": "Discover Comp Brawl Test",
                    "format": "competitive_brawl",
                    "is_public": True,
                    "commander": [{"name": "Ruby, Daring Tracker", "count": 1}],
                    "main": [
                        {"name": "Golos, Tireless Pilgrim", "count": 1},
                        {"name": "Force of Will", "count": 1},
                        {"name": "Forest", "count": 48},
                        {"name": "Mountain", "count": 49},
                    ],
                }
            ],
            "matches": [
                {
                    "match_id": "mb-disc-1",
                    "played_at": now - 100,
                    "result": "win",
                    "format_name": "Brawl_Ladder",
                    "deck_name": "Discover Comp Brawl Test",
                    "deck_identity": "ident-discover-1",
                    "opponent_colors": "U",
                    "turns": 5,
                }
            ],
        },
    )
    assert sync_extra.status_code == 200

    # /v1/decks/discover must enrich rows with card_catalog_cache color_identity & legalities.
    discover = client.get("/v1/decks/discover?format=competitive_brawl", headers=_auth_header(PATRON_KEY))
    assert discover.status_code == 200
    by_name = {d["name"]: d for d in discover.json()["decks"]}
    disc_deck = by_name["Discover Comp Brawl Test"]
    assert disc_deck["legality"]["legal"] is False
    issue_msgs = " | ".join(str(i.get("message") or "") for i in disc_deck["legality"]["issues"])
    assert "Force of Will" in issue_msgs
    assert "Golos, Tireless Pilgrim" in issue_msgs

    # /v1/leaderboard?tab=decks and /players/{handle} also enrich public decks via catalog_by_name.
    lb_decks = client.get(
        "/v1/leaderboard?tab=decks&format=competitive_brawl", headers=_auth_header(PATRON_KEY)
    )
    assert lb_decks.status_code == 200
    lb_by_name = {d["name"]: d for d in lb_decks.json()["entries"]}
    lb_disc = lb_by_name["Discover Comp Brawl Test"]
    assert lb_disc["legality"]["legal"] is False
    lb_issue_msgs = " | ".join(str(i.get("message") or "") for i in lb_disc["legality"]["issues"])
    assert "Force of Will" in lb_issue_msgs
    assert "Golos, Tireless Pilgrim" in lb_issue_msgs
    assert lb_disc.get("author_profile_url")
    player_page = client.get(lb_disc["author_profile_url"])
    assert player_page.status_code == 200
    assert "Discover Comp Brawl Test" in player_page.text

    # /v1/decks/{id}/modifications/apply validation guards (422s).
    too_many = [{"kind": "add", "pile": "main", "add_card": "Mountain", "count": 1} for _ in range(51)]
    r_51 = client.post(
        f"/v1/decks/{std_id}/modifications/apply",
        headers=_auth_header(PATRON_KEY),
        json={"changes": too_many},
    )
    assert r_51.status_code == 422

    for bad_change in (
        {"kind": "transmogrify", "pile": "main", "add_card": "Mountain", "count": 1},
        {"kind": "add", "pile": "graveyard", "add_card": "Mountain", "count": 1},
        {"kind": "add", "pile": "main", "add_card": "Mountain", "count": 0},
        {"kind": "add", "pile": "main", "add_card": "Mountain", "count": 300},
    ):
        r_bad = client.post(
            f"/v1/decks/{std_id}/modifications/apply",
            headers=_auth_header(PATRON_KEY),
            json={"changes": [bad_change]},
        )
        assert r_bad.status_code == 422

    # Rejects adding a brawl=not_legal card into Competitive Brawl.
    r_illegal = client.post(
        f"/v1/decks/{minsc_id}/modifications/apply",
        headers=_auth_header(PATRON_KEY),
        json={"changes": [{"kind": "add", "pile": "main", "add_card": "Force of Will", "count": 1}]},
    )
    assert r_illegal.status_code == 422
    assert "not legal" in r_illegal.json()["detail"].lower()

    # Unowned non-basic addition requires explicit confirm_wildcards=true.
    unowned_swap = {
        "kind": "swap",
        "pile": "main",
        "cut_card": "Mountain",
        "add_card": "Monastery Swiftspear",
        "count": 1,
    }
    r_need_confirm = client.post(
        f"/v1/decks/{std_id}/modifications/apply",
        headers=_auth_header(PATRON_KEY),
        json={"changes": [unowned_swap]},
    )
    assert r_need_confirm.status_code == 422
    assert "wildcard confirmation required" in r_need_confirm.json()["detail"].lower()

    r_confirmed = client.post(
        f"/v1/decks/{std_id}/modifications/apply",
        headers=_auth_header(PATRON_KEY),
        json={"changes": [unowned_swap], "confirm_wildcards": True},
    )
    assert r_confirmed.status_code == 200
    applied_body = r_confirmed.json()
    assert applied_body["ok"] is True
    assert any(c["name"] == "Monastery Swiftspear" for c in applied_body["deck"]["main"])


def test_bronze_limited_rank_full_sync_archival_dedup_and_precon_alert_filtering(site) -> None:
    client, db, _app, profiles = site
    now = time.time()

    # 1. Seed a Bronze rank where Arena protobuf omits limitedClass/constructedClass
    push = client.post(
        "/v1/sync/push",
        headers=_auth_header(PATRON_KEY),
        json={
            "ranks": {
                "constructedClass": "Platinum",
                "constructedLevel": 2,
                "constructedStep": 0,
                "limitedLevel": 4,
            },
            "decks": [
                {
                    "arena_deck_id": "keep-1",
                    "deck_identity": "id-keep-1",
                    "name": "Active Red",
                    "format": "standard",
                    "main": [{"name": "Mountain", "count": 60}],
                },
                {
                    "arena_deck_id": "gone-1",
                    "deck_identity": "id-gone-1",
                    "name": "Deleted From Arena",
                    "format": "standard",
                    "main": [{"name": "Mountain", "count": 60}],
                },
                {
                    "arena_deck_id": "draft-1",
                    "deck_identity": "id-draft-1",
                    "name": "Draft Deck",
                    "format": "limited",
                    "main": [{"name": "Mountain", "count": 40}],
                },
            ],
            "matches": [
                {
                    "match_id": "m-keep-1",
                    "played_at": now - 120,
                    "result": "win",
                    "format_name": "Ladder",
                    "deck_name": "Active Red",
                    "deck_identity": "id-keep-1",
                },
                {
                    "match_id": "m-draft-1",
                    "played_at": now - 60,
                    "result": "loss",
                    "format_name": "PremierDraft",
                    "deck_name": "Draft Deck",
                    "deck_identity": "id-draft-1",
                },
            ],
        },
    )
    assert push.status_code == 200

    # Also seed 20 unplayed precons including one with a banned card (Karn) and a duplicate arena_deck_id
    with db.get_db() as conn:
        owner = next(
            r["owner"]
            for r in conn.execute("SELECT owner FROM synced_decks WHERE arena_deck_id = 'keep-1'").fetchall()
        )
        # Simulate a legacy database before idx_synced_decks_owner_arena_id existed,
        # insert a duplicate keep-1 row + revision referencing the duplicate ID
        conn.execute("DROP INDEX IF EXISTS idx_synced_decks_owner_arena_id")
        dup_id = "dup-keep-row-1"
        conn.execute(
            """
            INSERT INTO synced_decks (
                id, owner, slug, arena_deck_id, deck_identity, list_hash, name, format,
                main_json, sideboard_json, commander_json, companion_json, is_public, source,
                wins, losses, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, '[]', '[]', '[]', 0, 'arena', 0, 0, ?, ?)
            """,
            (
                dup_id,
                owner,
                "dupkeep123",
                "keep-1",
                "id-keep-1",
                "lh-keep",
                "Active Red",
                "standard",
                json.dumps([{"name": "Mountain", "count": 60}]),
                now - 10,
                now - 10,
            ),
        )
        conn.execute(
            "INSERT INTO deck_revisions (owner, deck_id, old_identity, new_identity, changes_summary, created_at) VALUES (?, ?, 'a', 'b', 'dup test', ?)",
            (owner, dup_id, now),
        )
        for idx in range(18):
            main = (
                [{"name": "Karn, the Great Creator", "count": 4}, {"name": "Mountain", "count": 56}]
                if idx == 0
                else [{"name": "Mountain", "count": 60}]
            )
            conn.execute(
                """
                INSERT INTO synced_decks (
                    id, owner, slug, arena_deck_id, deck_identity, list_hash, name, format,
                    main_json, sideboard_json, commander_json, companion_json, is_public, source,
                    wins, losses, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, '[]', '[]', '[]', 0, 'arena', 0, 0, ?, ?)
                """,
                (
                    f"precon-{idx}",
                    owner,
                    f"preconslug{idx}",
                    f"precon-aid-{idx}",
                    f"id-precon-{idx}",
                    f"lh-precon-{idx}",
                    f"Precon Deck {idx}",
                    "explorer" if idx == 0 else "standard",
                    json.dumps(main),
                    now - idx,
                    now - idx,
                ),
            )

    # Running init_db() deduplicates duplicate (owner, arena_deck_id) rows, repoints revisions,
    # and recreates the partial unique index idx_synced_decks_owner_arena_id.
    profiles.init_db()
    with db.get_db() as conn:
        idx_row = conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'index' AND name = 'idx_synced_decks_owner_arena_id'"
        ).fetchone()
        assert idx_row is not None
        keep_rows = conn.execute("SELECT id FROM synced_decks WHERE arena_deck_id = 'keep-1'").fetchall()
        assert len(keep_rows) == 1
        survivor_id = keep_rows[0]["id"]
        rev_row = conn.execute(
            "SELECT deck_id FROM deck_revisions WHERE changes_summary = 'dup test'"
        ).fetchone()
        assert rev_row["deck_id"] == survivor_id

    # 2. Full Arena sync with active_arena_deck_ids excluding 'gone-1' archives 'gone-1'
    sync2 = client.post(
        "/v1/sync/push",
        headers=_auth_header(PATRON_KEY),
        json={
            "full_arena_sync": True,
            "active_arena_deck_ids": ["keep-1", *[f"precon-aid-{i}" for i in range(18)]],
            "decks": [
                {
                    "arena_deck_id": "keep-1",
                    "deck_identity": "id-keep-1",
                    "name": "Active Red",
                    "format": "standard",
                    "main": [{"name": "Mountain", "count": 60}],
                }
            ],
        },
    )
    assert sync2.status_code == 200

    me = client.get("/v1/profile/me", headers=_auth_header(PATRON_KEY)).json()
    assert me["profile"]["constructed_rank"] == "Platinum 2"
    assert me["profile"]["limited_rank"] == "Bronze 4"

    # Banlist alert should NOT fire for unplayed precons (Karn precon) when active decks exist
    assert me["banlist_alerts"] == []

    by_name = {d["name"]: d for d in me["decks"]}
    assert by_name["Active Red"]["deck_bucket"] == "active"
    assert by_name["Active Red"]["in_arena"] is True
    assert by_name["Deleted From Arena"]["deck_bucket"] == "archived"
    assert by_name["Deleted From Arena"]["in_arena"] is False
    assert by_name["Draft Deck"]["deck_bucket"] == "limited"
    assert by_name["Precon Deck 0"]["deck_bucket"] == "unplayed_arena"
    assert me["deck_counts"]["active"] == 1
    assert me["deck_counts"]["archived"] == 1
    assert me["deck_counts"]["limited"] == 1


def test_strategic_llm_prefers_litellm_env_before_router_fallback(site, monkeypatch) -> None:
    _client, _db, _app, profiles = site
    state = sys.modules["state"]
    state.router.providers = []

    captured: list[dict[str, Any]] = []

    class FakeResp:
        status_code = 200

        def json(self) -> dict[str, Any]:
            return {"choices": [{"message": {"content": '{"diagnosis": "litellm ok"}'}}]}

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url: str, json: dict[str, Any], headers: dict[str, str], timeout: float):
            captured.append({"url": url, "json": json, "headers": headers})
            return FakeResp()

    monkeypatch.setenv("LITELLM_URL", "http://10.0.0.10:8444")
    monkeypatch.setenv("LITELLM_MASTER_KEY", "sk-litellm-test")
    monkeypatch.setattr(profiles.httpx, "AsyncClient", FakeAsyncClient)

    out = asyncio.run(profiles._call_strategic_llm("sys", "usr"))
    assert out == '{"diagnosis": "litellm ok"}'
    assert captured[0]["url"] == "http://10.0.0.10:8444/v1/chat/completions"
    assert captured[0]["headers"]["Authorization"] == "Bearer sk-litellm-test"
    assert captured[0]["json"]["extra_body"]["thinking_token_budget"] == 1536

    # Non-200 from LITELLM_URL falls back cleanly to state.router
    providers = sys.modules["providers"]
    fallback_urls: list[str] = []

    class _RouterResp:
        def __init__(self, status_code: int, payload: dict[str, Any]):
            self.status_code = status_code
            self._payload = payload

        def json(self) -> dict[str, Any]:
            return self._payload

    class FallbackClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url: str, json: dict[str, Any], headers: dict[str, str], timeout: float):
            fallback_urls.append(url)
            if "10.0.0.10:8444" in url:
                return _RouterResp(503, {})
            return _RouterResp(200, {"choices": [{"message": {"content": '{"diagnosis": "fallback ok"}'}}]})

    state.router.providers = [
        providers.Provider(
            name="coach-fallback",
            base_url="https://fallback.example.test/v1",
            api_key="sk-fallback",
            models=["current"],
        )
    ]
    monkeypatch.setattr(profiles.httpx, "AsyncClient", FallbackClient)
    fallback_out = asyncio.run(profiles._call_strategic_llm("sys", "usr"))
    assert fallback_out == '{"diagnosis": "fallback ok"}'
    assert len(fallback_urls) == 2
    assert "10.0.0.10:8444" in fallback_urls[0]
    assert "fallback.example.test" in fallback_urls[1]
