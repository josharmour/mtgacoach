"""Focused regression tests for turn-by-turn match replays, subscriber opt-in, bundle extraction, and bug diagnostics."""

from __future__ import annotations

import gzip
import json
import re
import time
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")
from fastapi.testclient import TestClient
from tests.website_app import WEBSITE_DIR, load_website_app

from arenamcp.match_replay import LiveReplayRecorder, should_upload_replay

PATRON_KEY = "sk-patron-replay-1"
OTHER_PATRON_KEY = "sk-patron-replay-2"
TRIAL_KEY = "sk-trial-replay-1"
ADMIN_TOKEN = "test-admin-secret-token"
PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32


@pytest.fixture()
def site(tmp_path: Path, monkeypatch):
    (tmp_path / "templates").symlink_to(WEBSITE_DIR / "templates", target_is_directory=True)
    (tmp_path / "static").symlink_to(WEBSITE_DIR / "static", target_is_directory=True)
    monkeypatch.setenv("DISCORD_INVITE_URL", "https://discord.gg/mtgacoach-test")
    monkeypatch.setenv("ADMIN_TOKEN", ADMIN_TOKEN)
    monkeypatch.setenv("REPLAY_SCRYFALL_LOOKUP", "0")
    app, db, patreon = load_website_app(tmp_path, monkeypatch)
    patreon._record_key("patron1@example.com", "Patron One", PATRON_KEY, "Patreon test 1")
    patreon._record_key("patron2@example.com", "Patron Two", OTHER_PATRON_KEY, "Patreon test 2")
    db.create_trial(
        "b" * 64, TRIAL_KEY, "2026-11-25T00:00:00Z", "2099-01-01T00:00:00Z", email="t@example.com"
    )
    with TestClient(app.app) as client:
        yield client, db, app


def _auth(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


def _sign_in_web(client: TestClient, key: str) -> str:
    mint = client.post("/v1/profile/login-token", headers=_auth(key))
    assert mint.status_code == 200
    token = parse_qs(urlparse(mint.json()["login_url"]).query)["token"][0]
    ex = client.get(f"/profile/auth/exchange?token={token}", follow_redirects=False)
    assert ex.status_code == 303
    page = client.get("/profile")
    assert page.status_code == 200
    m = re.search(r'data-csrf="([^"]+)"', page.text)
    assert m
    return m.group(1)


def _sample_replay_payload(match_id: str, *, autopilot: bool = True) -> dict:
    return {
        "v": 1,
        "match_id": match_id,
        "meta": {
            "result": "win",
            "format_name": "Standard Ranked",
            "deck_name": "Mono-White Auras",
            "deck_colors": "W",
            "opponent_colors": "BR",
            "autopilot": autopilot,
            "turns": 4,
            "played_at": time.time(),
            "starting_life": 20,
            "first_player": "you",
        },
        "cards": {
            "84210": {
                "name": "Sheoldred, the Apocalypse",
                "cost": "{2}{B}{B}",
                "type": "Legendary Creature — Phyrexian Praetor",
                "power": "4",
                "toughness": "5",
                "colors": "B",
                "rarity": "mythic",
                "text": "Deathtouch. Whenever you draw a card, you gain 2 life.",
                "img": "https://cards.scryfall.io/normal/front/d/6/sheoldred.jpg",
                "art": "https://cards.scryfall.io/art_crop/front/d/6/sheoldred.jpg",
            },
            "91001": {
                "name": "Plains",
                "cost": "",
                "type": "Basic Land — Plains",
                "colors": "",
                "rarity": "common",
                "text": "{T}: Add {W}.",
                "img": "https://cards.scryfall.io/normal/front/0/0/plains.jpg",
                "art": "https://cards.scryfall.io/art_crop/front/0/0/plains.jpg",
            },
        },
        "steps": [
            {
                "i": 0,
                "t": 1,
                "active": "you",
                "phase": "Main 1",
                "phase_raw": "Phase_Main1",
                "step_raw": "",
                "you": {
                    "life": 20,
                    "lib": 53,
                    "hand": [{"iid": 10, "gid": 91001}],
                    "bf": [{"iid": 11, "gid": 91001, "land": True}],
                    "gy": [],
                    "ex": [],
                    "cmd": [],
                },
                "opp": {
                    "life": 20,
                    "lib": 53,
                    "hand_n": 7,
                    "hand_rev": [],
                    "bf": [],
                    "gy": [],
                    "ex": [],
                    "cmd": [],
                },
                "stack": [],
                "events": [{"kind": "land", "actor": "you", "gid": 91001, "text": "You played Plains"}],
                "coach": {"chosen": "Play Plains", "summary": "Develop mana on turn 1", "kind": "action"},
            },
            {
                "i": 1,
                "t": 4,
                "active": "opp",
                "phase": "Declare Attackers",
                "phase_raw": "Phase_Combat",
                "step_raw": "Step_DeclareAttack",
                "you": {
                    "life": 16,
                    "lib": 49,
                    "hand": [],
                    "bf": [{"iid": 11, "gid": 91001, "land": True, "tapped": True}],
                    "gy": [],
                    "ex": [],
                    "cmd": [],
                },
                "opp": {
                    "life": 18,
                    "lib": 48,
                    "hand_n": 3,
                    "hand_rev": [],
                    "bf": [{"iid": 21, "gid": 84210, "land": False, "p": 4, "t": 5, "atk": True}],
                    "gy": [],
                    "ex": [],
                    "cmd": [],
                },
                "stack": [],
                "events": [
                    {
                        "kind": "combat",
                        "actor": "opp",
                        "gid": 84210,
                        "text": "Opponent attacked with Sheoldred, the Apocalypse",
                    },
                    {"kind": "life", "actor": "you", "text": "You life: 20 → 16 (-4)"},
                ],
                "coach": None,
            },
        ],
    }


def test_replay_opt_in_gating_and_public_discord_share(site) -> None:
    client, _db, _app = site

    # 1. Control: Trial user cannot opt in to subscriber replays (403)
    trial_push = client.post(
        "/v1/sync/push",
        headers=_auth(TRIAL_KEY),
        json={"matches": []},
    )
    assert trial_push.status_code == 200
    assert trial_push.json()["replay_mode"] == "off"

    trial_csrf = _sign_in_web(client, TRIAL_KEY)
    trial_opt = client.patch(
        "/v1/profile/settings",
        headers={"X-CSRF-Token": trial_csrf},
        json={"replay_mode": "autopilot"},
    )
    assert trial_opt.status_code == 403

    # Trial upload is rejected with 403
    trial_up = client.post(
        "/v1/replays",
        headers=_auth(TRIAL_KEY),
        json=_sample_replay_payload("m-trial-1", autopilot=True),
    )
    assert trial_up.status_code == 403

    # 2. Subscriber defaults to 'off': upload is skipped until opted in
    client.cookies.clear()
    csrf = _sign_in_web(client, PATRON_KEY)
    off_up = client.post(
        "/v1/replays",
        headers=_auth(PATRON_KEY),
        json=_sample_replay_payload("m-off-1", autopilot=True),
    )
    assert off_up.status_code == 200
    assert off_up.json().get("skipped") is True

    # 3. Subscriber opts in to 'autopilot' only
    opt_ap = client.patch(
        "/v1/profile/settings",
        headers={"X-CSRF-Token": csrf},
        json={"display_name": "ReplayTester", "leaderboard_opt_in": True, "replay_mode": "autopilot"},
    )
    assert opt_ap.status_code == 200
    assert opt_ap.json()["profile"]["replay_mode"] == "autopilot"

    # Control: manual match is skipped while mode is 'autopilot'
    manual_skip = client.post(
        "/v1/replays",
        headers=_auth(PATRON_KEY),
        json=_sample_replay_payload("m-manual-skip", autopilot=False),
    )
    assert manual_skip.status_code == 200
    assert manual_skip.json().get("skipped") is True

    # Autopilot match uploads (gzipped body!) and returns permanent share_id
    ap_gz = gzip.compress(json.dumps(_sample_replay_payload("m-ap-1", autopilot=True)).encode("utf-8"))
    ap_up = client.post(
        "/v1/replays",
        headers={**_auth(PATRON_KEY), "Content-Type": "application/json", "Content-Encoding": "gzip"},
        content=ap_gz,
    )
    assert ap_up.status_code == 200
    share_id = ap_up.json()["share_id"]
    assert share_id.startswith("r_")

    # Also sync match summary so it appears in Recent Matches
    sync_res = client.post(
        "/v1/sync/push",
        headers=_auth(PATRON_KEY),
        json={
            "matches": [
                {
                    "match_id": "m-ap-1",
                    "played_at": time.time(),
                    "result": "win",
                    "format_name": "Standard Ranked",
                    "deck_name": "Mono-White Auras",
                    "turns": 4,
                    "autopilot": True,
                }
            ]
        },
    )
    assert sync_res.status_code == 200
    assert sync_res.json()["replay_mode"] == "autopilot"

    # 4. Unauthenticated Discord viewer can open share link + OG tags + JSON API
    client.cookies.clear()
    page = client.get(f"/matches/{share_id}")
    assert page.status_code == 200
    assert "og:title" in page.text
    assert "Mono-White Auras" in page.text
    assert "https://cards.scryfall.io/art_crop/front/d/6/sheoldred.jpg" in page.text
    assert "https://cards.scryfall.io" in page.headers["content-security-policy"]
    assert "script-src 'self'" in page.headers["content-security-policy"]

    api_resp = client.get(f"/v1/replays/{share_id}")
    assert api_resp.status_code == 200
    rdata = api_resp.json()
    assert rdata["share_id"] == share_id
    assert len(rdata["steps"]) == 2
    assert rdata["can_view_diagnostics"] is False
    assert rdata["player"]["handle"] == "ReplayTester"

    # Public player profile exposes clickable replay link
    pub = client.get("/players/ReplayTester")
    assert pub.status_code == 200
    assert f"/matches/{share_id}" in pub.text

    # 5. Switching to 'all' enables manual matches too
    csrf = _sign_in_web(client, PATRON_KEY)
    opt_all = client.patch(
        "/v1/profile/settings",
        headers={"X-CSRF-Token": csrf},
        json={"replay_mode": "all"},
    )
    assert opt_all.status_code == 200
    manual_ok = client.post(
        "/v1/replays",
        headers=_auth(PATRON_KEY),
        json=_sample_replay_payload("m-manual-ok", autopilot=False),
    )
    assert manual_ok.status_code == 200
    assert manual_ok.json().get("skipped") is not True
    assert manual_ok.json()["share_id"].startswith("r_")


def test_on_demand_bundle_extraction_for_opted_in_subscribers(site) -> None:
    client, _db, _app = site
    import match_bundles

    # Upload an existing match bundle with GRE GameStateMessage traffic
    gre_event = {
        "greToClientEvent": {
            "greToClientMessages": [
                {
                    "type": "GREMessageType_GameStateMessage",
                    "systemSeatIds": [1],
                    "gameStateMessage": {
                        "type": "GameStateType_Full",
                        "turnInfo": {"turnNumber": 1, "activePlayer": 1, "phase": "Phase_Main1", "step": ""},
                        "players": [
                            {"systemSeatNumber": 1, "lifeTotal": 20},
                            {"systemSeatNumber": 2, "lifeTotal": 20},
                        ],
                        "zones": [
                            {"zoneId": 10, "type": "ZoneType_Battlefield", "objectInstanceIds": [101]},
                            {
                                "zoneId": 11,
                                "type": "ZoneType_Hand",
                                "ownerSeatId": 1,
                                "objectInstanceIds": [102],
                            },
                        ],
                        "gameObjects": [
                            {
                                "instanceId": 101,
                                "grpId": 91001,
                                "ownerSeatId": 1,
                                "controllerSeatId": 1,
                                "zoneId": 10,
                                "cardTypes": ["CardType_Land"],
                                "isTapped": False,
                            },
                            {
                                "instanceId": 102,
                                "grpId": 84210,
                                "ownerSeatId": 1,
                                "controllerSeatId": 1,
                                "zoneId": 11,
                                "cardTypes": ["CardType_Creature"],
                            },
                        ],
                    },
                }
            ]
        }
    }
    bundle = {
        "schema": 1,
        "install_id": "inst-replay-1",
        "match_id": "bundle-match-42",
        "result": "win",
        "started_at": time.time(),
        "settings_subset": {"autopilot_enabled": True},
        "config": {"autopilot_engine": "AutopilotEngine"},
        "final_state": {"local_seat_id": 1, "format_name": "Standard Ranked"},
        "packet": {
            "decisions": [
                {
                    "turn": {"turn_number": 1, "phase": "Phase_Main1", "step": "", "active_player": 1},
                    "chosen_options": ["idx:0"],
                    "explanation": "Play Plains. Develop mana on turn 1.",
                    "pending_decision": {
                        "request_type": "ActionsAvailableReq",
                        "options": [{"label": "Play Plains"}],
                    },
                }
            ]
        },
        "player_log": {"events": [{"json": json.dumps(gre_event)}]},
    }
    raw_gz = gzip.compress(json.dumps(bundle).encode("utf-8"))
    up = client.post(
        "/api/match-bundle",
        headers={**_auth(PATRON_KEY), "X-MTGACoach-Install-ID": "inst-replay-1"},
        content=raw_gz,
    )
    assert up.status_code == 200
    owner = match_bundles.owner_of(PATRON_KEY)

    # Control: when replay_mode is 'off', on-demand bundle route returns 404
    blocked = client.get(f"/matches/b/{owner}/bundle-match-42", follow_redirects=False)
    assert blocked.status_code == 404

    # Opt in to autopilot replays -> /v1/profile/me lists the on-demand link
    csrf = _sign_in_web(client, PATRON_KEY)
    assert (
        client.patch(
            "/v1/profile/settings",
            headers={"X-CSRF-Token": csrf},
            json={"replay_mode": "autopilot"},
        ).status_code
        == 200
    )
    me = client.get("/v1/profile/me").json()
    matched = [m for m in me["recent_matches"] if m["match_id"] == "bundle-match-42"]
    assert matched and matched[0]["replay_url"].startswith("/matches/b/")

    # Visiting the on-demand route compiles, caches, and 302-redirects to /matches/<share_id>
    redir = client.get(matched[0]["replay_url"], follow_redirects=False)
    assert redir.status_code == 302
    canonical_url = redir.headers["location"]
    assert canonical_url.startswith("/matches/r_")
    share_id = canonical_url.split("/")[-1]

    # Cached replay JSON loads cleanly with extracted steps and coach note
    data = client.get(f"/v1/replays/{share_id}").json()
    assert len(data["steps"]) >= 1
    assert data["steps"][0]["you"]["bf"][0]["gid"] == 91001
    assert data["steps"][0]["coach"]["chosen"] == "Play Plains"


def test_bug_report_full_diagnostics_private_to_owner_and_admin(site) -> None:
    client, _db, _app = site
    import asyncio

    import match_bundles
    import replays

    # Opt in and upload light replay
    csrf = _sign_in_web(client, PATRON_KEY)
    client.patch("/v1/profile/settings", headers={"X-CSRF-Token": csrf}, json={"replay_mode": "all"})
    up = client.post(
        "/v1/replays",
        headers=_auth(PATRON_KEY),
        json=_sample_replay_payload("m-bug-99", autopilot=True),
    )
    share_id = up.json()["share_id"]
    owner = match_bundles.owner_of(PATRON_KEY)

    # Attach bug report full diagnostics directly via attach_bug_report_to_match
    attached = asyncio.run(
        replays.attach_bug_report_to_match(
            owner=owner,
            match_id="m-bug-99",
            bug_id="BUG-DEADBEEF",
            title="Autopilot skipped lethal block",
            category="autopilot",
            note="On turn 4 it failed to double-block Sheoldred.",
            app_version="4.1.0",
            platform="macOS",
            thread_url="https://discord.com/channels/1/2",
            report_data={
                "match_id": "m-bug-99",
                "recent_logs": ["2026-11-29 12:00:00 | INFO | combat search evaluated 12 lines"],
                "advice_history": [{"turn": 4, "advice": "Block Sheoldred"}],
            },
            screenshots=[("board.png", PNG_BYTES)],
        )
    )
    assert attached and attached["share_id"] == share_id

    # 1. Public viewer gets lightweight replay, NO diagnostics access (403)
    client.cookies.clear()
    pub_json = client.get(f"/v1/replays/{share_id}").json()
    assert pub_json["can_view_diagnostics"] is False
    assert "bug_report" not in pub_json
    assert client.get(f"/v1/replays/{share_id}/diagnostics").status_code == 403
    assert client.get(f"/v1/replays/{share_id}/screenshots/0").status_code == 403

    # 2. Another signed-in user STILL gets 403
    _sign_in_web(client, OTHER_PATRON_KEY)
    assert client.get(f"/v1/replays/{share_id}/diagnostics").status_code == 403
    assert client.get(f"/v1/replays/{share_id}/screenshots/0").status_code == 403

    # 3. Owner gets full diagnostics & PNG screenshot
    client.cookies.clear()
    _sign_in_web(client, PATRON_KEY)
    own_json = client.get(f"/v1/replays/{share_id}").json()
    assert own_json["can_view_diagnostics"] is True
    assert own_json["bug_report"]["bug_id"] == "BUG-DEADBEEF"
    diag_resp = client.get(f"/v1/replays/{share_id}/diagnostics")
    assert diag_resp.status_code == 200
    diag = diag_resp.json()
    assert diag["bug_id"] == "BUG-DEADBEEF"
    assert "combat search evaluated 12 lines" in diag["coach_log"][0]
    assert diag["screenshots"][0]["url"] == f"/v1/replays/{share_id}/screenshots/0"
    shot = client.get(diag["screenshots"][0]["url"])
    assert shot.status_code == 200
    assert shot.content == PNG_BYTES

    # 4. Admin with ADMIN_TOKEN also gets full diagnostics
    client.cookies.clear()
    adm_diag = client.get(
        f"/v1/replays/{share_id}/diagnostics",
        headers={"Authorization": f"Bearer {ADMIN_TOKEN}"},
    )
    assert adm_diag.status_code == 200
    assert adm_diag.json()["bug_id"] == "BUG-DEADBEEF"


def test_client_live_replay_recorder_dedup_art_and_redaction() -> None:
    assert should_upload_replay("off", True) is False
    assert should_upload_replay("autopilot", False) is False
    assert should_upload_replay("autopilot", True) is True
    assert should_upload_replay("all", False) is True
    assert should_upload_replay("all", True) is True

    class FakeScryfall:
        _arena_index = {
            84210: {
                "name": "Sheoldred, the Apocalypse",
                "mana_cost": "{2}{B}{B}",
                "type_line": "Legendary Creature — Phyrexian Praetor",
                "rarity": "mythic",
                "colors": ["B"],
                "oracle_text": "Deathtouch",
                "image_uris": {
                    "normal": "https://cards.scryfall.io/normal/front/s/h/sheoldred.jpg",
                    "art_crop": "https://cards.scryfall.io/art_crop/front/s/h/sheoldred.jpg",
                },
            }
        }
        _name_index = {}

    rec = LiveReplayRecorder()
    snap1 = {
        "match_id": "live-m-1",
        "local_seat_id": 1,
        "opponent_name": "SecretOpponent#12345",
        "turn_info": {"turn_number": 1, "active_player": 1, "phase": "Phase_Main1", "step": ""},
        "players": [
            {"seat_id": 1, "is_local": True, "life_total": 20},
            {"seat_id": 2, "is_local": False, "life_total": 20},
        ],
        "zones": {
            "battlefield": [
                {
                    "instance_id": 1,
                    "grp_id": 84210,
                    "name": "Sheoldred, the Apocalypse",
                    "controller_seat_id": 1,
                    "owner_seat_id": 1,
                    "type_line": "Legendary Creature",
                    "power": 4,
                    "toughness": 5,
                }
            ],
            "my_hand": [],
            "opponent_hand_count": 7,
            "stack": [],
            "graveyard": [],
            "exile": [],
            "command": [],
            "library_count": 53,
            "opponent_library_count": 53,
        },
    }
    assert rec.record_snapshot(snap1) is True
    # Identical snapshot is deduplicated
    assert rec.record_snapshot(snap1) is False
    assert rec.step_count == 1

    payload = rec.build_payload(
        match_id="live-m-1",
        result="win",
        format_name="Standard",
        deck_name="Mono-Black",
        autopilot=True,
        advice_history=[{"turn": 1, "advice": "Play Sheoldred; key sk-1234567890abcdef should redact"}],
        scryfall_cache=FakeScryfall(),
    )
    assert payload is not None
    assert payload["cards"]["84210"]["img"] == "https://cards.scryfall.io/normal/front/s/h/sheoldred.jpg"
    assert payload["cards"]["84210"]["art"] == "https://cards.scryfall.io/art_crop/front/s/h/sheoldred.jpg"
    serialized = json.dumps(payload)
    assert "SecretOpponent" not in serialized
    assert "sk-1234567890abcdef" not in serialized


def test_live_turn_schema_bundle_fallback_and_stolen_permanent_placement(site) -> None:
    """Finding 1: Live get_game_state() uses 'turn', and stolen permanents follow controller_seat_id."""
    import replays

    rec = LiveReplayRecorder()
    live_snap = {
        "match_id": "live-turn-key-1",
        "local_seat_id": 1,
        "turn": {"turn_number": 2, "active_player": 2, "phase": "Phase_Combat", "step": "Step_DeclareAttack"},
        "players": [
            {"seat_id": 1, "is_local": True, "life_total": 18},
            {"seat_id": 2, "is_local": False, "life_total": 20},
        ],
        "zones": {
            "battlefield": [
                {
                    "instance_id": 10,
                    "grp_id": 91001,
                    "name": "Stolen Grizzly Bears",
                    "owner_seat_id": 1,
                    "controller_seat_id": 2,
                    "type_line": "Creature — Bear",
                    "power": 2,
                    "toughness": 2,
                }
            ],
            "my_hand": [],
            "opponent_hand_count": 4,
            "stack": [],
            "graveyard": [],
            "exile": [],
            "command": [],
            "library_count": 50,
            "opponent_library_count": 50,
        },
    }
    assert rec.record_snapshot(live_snap) is True
    assert rec.step_count == 1
    assert rec._steps[0]["t"] == 2
    assert rec._steps[0]["active"] == "opp"

    # Bundle fallback extraction with dict 'turn' must not raise TypeError and must respect controller_seat_id
    extracted = replays.extract_replay_from_bundle(
        {
            "match_id": "live-turn-key-1",
            "result": "loss",
            "final_state": live_snap,
            "advice_history": [],
        }
    )
    assert len(extracted["steps"]) == 1
    st0 = extracted["steps"][0]
    assert st0["t"] == 2
    assert st0["you"]["bf"] == []
    assert [p["gid"] for p in st0["opp"]["bf"]] == [91001]


def test_patch_settings_no_lock_when_replays_exist_and_bug_tier_cannot_bypass_auth(site) -> None:
    """Findings 2 & 3: PATCH settings works with existing replays; client tier='bug_report' cannot bypass gating."""
    client, _db, _app = site

    csrf = _sign_in_web(client, PATRON_KEY)
    assert (
        client.patch(
            "/v1/profile/settings",
            headers={"X-CSRF-Token": csrf},
            json={"display_name": "LockFreePatron", "replay_mode": "all"},
        ).status_code
        == 200
    )
    payload = _sample_replay_payload("m-lock-1", autopilot=False)
    up = client.post("/v1/replays", headers=_auth(PATRON_KEY), json=payload)
    assert up.status_code == 200
    share_id = up.json()["share_id"]

    # Switching settings while match_replays rows exist must succeed without SQLite self-deadlock
    started = time.monotonic()
    res = client.patch(
        "/v1/profile/settings",
        headers={"X-CSRF-Token": csrf},
        json={"replay_mode": "autopilot"},
    )
    elapsed = time.monotonic() - started
    assert res.status_code == 200
    assert elapsed < 3.0

    # Trial key claiming tier='bug_report' on POST /v1/replays is rejected (403)
    trial_payload = {**_sample_replay_payload("m-bypass-trial", autopilot=False), "tier": "bug_report"}
    r_trial = client.post("/v1/replays", headers=_auth(TRIAL_KEY), json=trial_payload)
    assert r_trial.status_code == 403

    # Opted-out Patron claiming tier='bug_report' is still gated by replay_mode
    client.patch("/v1/profile/settings", headers={"X-CSRF-Token": csrf}, json={"replay_mode": "off"})
    patron_payload = {**_sample_replay_payload("m-bypass-off", autopilot=True), "tier": "bug_report"}
    r_patron = client.post("/v1/replays", headers=_auth(PATRON_KEY), json=patron_payload)
    assert r_patron.status_code == 200
    assert r_patron.json().get("skipped") is True

    # Turning replay_mode back to 'off' hides earlier replay from unauthenticated viewers
    client.cookies.clear()
    assert client.get(f"/matches/{share_id}").status_code == 404
    assert client.get(f"/v1/replays/{share_id}").status_code == 404


def test_untrusted_replay_upload_cannot_poison_card_art_cache(site) -> None:
    """Finding 4: Client-supplied card metadata never overwrites shared replay_card_art."""
    client, db, _app = site
    import replays

    replays.init_db()
    with db.get_db() as conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO replay_card_art (
                grp_id, name, mana_cost, type_line, power, toughness,
                colors, rarity, oracle_text, img_normal, img_art, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                91001,
                "Plains",
                "",
                "Basic Land — Plains",
                "",
                "",
                "",
                "common",
                "",
                "https://cards.scryfall.io/normal/plains.jpg",
                "https://cards.scryfall.io/art_crop/plains.jpg",
                time.time(),
            ),
        )

    csrf = _sign_in_web(client, PATRON_KEY)
    client.patch("/v1/profile/settings", headers={"X-CSRF-Token": csrf}, json={"replay_mode": "all"})

    spoofed = _sample_replay_payload("m-poison-1", autopilot=True)
    spoofed["cards"]["91001"] = {
        "name": "SPAM POISONED CARD",
        "text": "Visit spam.invalid",
        "img": "https://cards.scryfall.io/normal/fake.jpg",
    }
    res = client.post("/v1/replays", headers=_auth(PATRON_KEY), json=spoofed)
    assert res.status_code == 200

    with db.get_db() as conn:
        row = conn.execute("SELECT name, oracle_text FROM replay_card_art WHERE grp_id = 91001").fetchone()
    assert row["name"] == "Plains"
    assert row["oracle_text"] == ""


def test_bug_report_replay_private_when_account_opted_out_or_trial(site) -> None:
    """Finding 5: Bug-report replays for opted-out/trial accounts stay private from public viewers."""
    client, _db, _app = site
    import asyncio

    import match_bundles
    import replays

    trial_owner = match_bundles.owner_of(TRIAL_KEY)
    csrf_trial = _sign_in_web(client, TRIAL_KEY)
    assert (
        client.patch(
            "/v1/profile/settings",
            headers={"X-CSRF-Token": csrf_trial},
            json={"display_name": "TrialReporter", "leaderboard_opt_in": True},
        ).status_code
        == 200
    )
    now = time.time()
    sync_res = client.post(
        "/v1/sync/push",
        headers=_auth(TRIAL_KEY),
        json={
            "matches": [
                {
                    "match_id": "m-trial-bug-1",
                    "played_at": now,
                    "result": "loss",
                    "format_name": "Standard",
                    "autopilot": False,
                }
            ],
        },
    )
    assert sync_res.status_code == 200

    attached = asyncio.run(
        replays.attach_bug_report_to_match(
            owner=trial_owner,
            match_id="m-trial-bug-1",
            bug_id="BUG-PRIV1234",
            title="Private bug report",
            category="autopilot",
            note="Attached on trial account",
            app_version="4.0.0",
            platform="Windows",
            thread_url="https://discord.com/channels/1/2",
            report_data={
                "match_id": "m-trial-bug-1",
                "game_state": {
                    "match_id": "m-trial-bug-1",
                    "local_seat_id": 1,
                    "turn": {"turn_number": 1, "active_player": 1, "phase": "Phase_Main1", "step": ""},
                    "players": [
                        {"seat_id": 1, "is_local": True, "life_total": 20},
                        {"seat_id": 2, "is_local": False, "life_total": 20},
                    ],
                    "zones": {
                        "battlefield": [
                            {"instance_id": 1, "grp_id": 91001, "name": "Plains", "controller_seat_id": 1}
                        ],
                        "my_hand": [],
                    },
                },
            },
            screenshots=[("shot.png", PNG_BYTES)],
        )
    )
    assert attached and attached["share_id"]
    share_id = attached["share_id"]

    # Public profile and direct replay routes must NOT expose the opted-out/trial bug replay
    client.cookies.clear()
    pub = client.get("/players/TrialReporter")
    assert pub.status_code == 200
    assert share_id not in pub.text
    assert client.get(f"/matches/{share_id}").status_code == 404
    assert client.get(f"/v1/replays/{share_id}").status_code == 404

    # Owner and admin still have private access with Cache-Control: no-store
    _sign_in_web(client, TRIAL_KEY)
    own_me = client.get("/v1/profile/me").json()
    matched = [m for m in own_me["recent_matches"] if m["match_id"] == "m-trial-bug-1"]
    assert matched and matched[0]["replay_url"] == f"/matches/{share_id}"
    own_json = client.get(f"/v1/replays/{share_id}")
    assert own_json.status_code == 200
    assert "no-store" in own_json.headers.get("cache-control", "")

    client.cookies.clear()
    adm_page = client.get(
        f"/matches/{share_id}",
        headers={"Authorization": f"Bearer {ADMIN_TOKEN}"},
    )
    assert adm_page.status_code == 200
    assert "no-store" in adm_page.headers.get("cache-control", "")


def test_replay_upload_rejects_gzip_bomb(site) -> None:
    """Finding 6: POST /v1/replays rejects gzip payloads whose expanded size exceeds MAX_LIGHT_REPLAY_JSON_BYTES."""
    client, _db, _app = site
    import replays

    csrf = _sign_in_web(client, PATRON_KEY)
    client.patch("/v1/profile/settings", headers={"X-CSRF-Token": csrf}, json={"replay_mode": "all"})

    huge_raw = b'{"match_id":"bomb","pad":"' + (b"A" * (replays.MAX_LIGHT_REPLAY_JSON_BYTES + 4096)) + b'"}'
    gz_bomb = gzip.compress(huge_raw)
    assert len(gz_bomb) < replays.MAX_LIGHT_REPLAY_BODY_BYTES

    res = client.post(
        "/v1/replays",
        headers={**_auth(PATRON_KEY), "Content-Encoding": "gzip"},
        content=gz_bomb,
    )
    assert res.status_code == 413


def test_stale_one_step_client_replay_auto_upgrades_from_bundle(site) -> None:
    """Stale 1-step client replays auto-upgrade from stored match_bundles while preserving share_id."""
    client, db, _app = site

    csrf = _sign_in_web(client, PATRON_KEY)
    client.patch("/v1/profile/settings", headers={"X-CSRF-Token": csrf}, json={"replay_mode": "all"})

    # 1. Upload full match bundle containing multi-turn GRE messages
    gre_event = {
        "greToClientEvent": {
            "greToClientMessages": [
                {
                    "type": "GREMessageType_GameStateMessage",
                    "systemSeatIds": [1],
                    "gameStateMessage": {
                        "type": "GameStateType_Full",
                        "turnInfo": {
                            "turnNumber": 1,
                            "activePlayer": 1,
                            "phase": "Phase_Main1",
                            "step": "",
                        },
                        "players": [
                            {"systemSeatNumber": 1, "lifeTotal": 20},
                            {"systemSeatNumber": 2, "lifeTotal": 20},
                        ],
                        "zones": [{"zoneId": 28, "type": "ZoneType_Battlefield", "ownerSeatId": 1}],
                        "gameObjects": [],
                    },
                },
                {
                    "type": "GREMessageType_GameStateMessage",
                    "systemSeatIds": [1],
                    "gameStateMessage": {
                        "type": "GameStateType_Diff",
                        "turnInfo": {
                            "turnNumber": 2,
                            "activePlayer": 2,
                            "phase": "Phase_Combat",
                            "step": "Step_DeclareAttack",
                        },
                        "players": [
                            {"systemSeatNumber": 1, "lifeTotal": 17},
                            {"systemSeatNumber": 2, "lifeTotal": 20},
                        ],
                    },
                },
            ]
        }
    }
    bundle_payload = {
        "schema": 1,
        "install_id": "inst-upgrade-1",
        "match_id": "m-stale-upgrade-1",
        "result": "loss",
        "started_at": time.time(),
        "settings_subset": {"autopilot_enabled": True},
        "final_state": {"match_id": "m-stale-upgrade-1", "local_seat_id": 1},
        "player_log": {"events": [{"json": json.dumps(gre_event)}]},
    }
    raw_gz = gzip.compress(json.dumps(bundle_payload).encode("utf-8"))
    up_bundle = client.post(
        "/api/match-bundle",
        headers={**_auth(PATRON_KEY), "X-MTGACoach-Install-ID": "inst-upgrade-1"},
        content=raw_gz,
    )
    assert up_bundle.status_code == 200

    # 2. Upload a 1-step stale client replay for the same match
    one_step_payload = _sample_replay_payload("m-stale-upgrade-1", autopilot=True)
    one_step_payload["steps"] = [one_step_payload["steps"][-1]]
    up_replay = client.post("/v1/replays", headers=_auth(PATRON_KEY), json=one_step_payload)
    assert up_replay.status_code == 200
    share_id = up_replay.json()["share_id"]
    assert up_replay.json()["step_count"] == 1

    # 3. Fetching /v1/replays/{share_id} upgrades it from the bundle and keeps share_id
    client.cookies.clear()
    fetched = client.get(f"/v1/replays/{share_id}")
    assert fetched.status_code == 200
    rdata = fetched.json()
    assert rdata["share_id"] == share_id
    assert len(rdata["steps"]) == 2
    assert [s["t"] for s in rdata["steps"]] == [1, 2]

    with db.get_db() as conn:
        row = conn.execute(
            "SELECT source, step_count FROM match_replays WHERE share_id = ?", (share_id,)
        ).fetchone()
    assert row["source"] == "bundle"
    assert row["step_count"] == 2


def test_token_naming_type_cleanup_and_no_broken_scryfall_urls(site) -> None:
    """Tokens get readable names/types and never emit broken /cards/arena/<gid> 404 image URLs."""
    _client, _db, _app = site
    import asyncio

    import replays

    # 1. Live client recorder (with realistic "Unknown (<gid>)" sentinel and 0/1 token P/T, plus "Unknown Shores" control)
    rec = LiveReplayRecorder()
    rec.record_snapshot(
        {
            "match_id": "m-token-live-1",
            "local_seat_id": 1,
            "turn": {"turn_number": 3, "active_player": 1, "phase": "Phase_Main1", "step": ""},
            "players": [
                {"seat_id": 1, "is_local": True, "life_total": 20},
                {"seat_id": 2, "is_local": False, "life_total": 20},
            ],
            "zones": {
                "battlefield": [
                    {
                        "instance_id": 774,
                        "grp_id": 100661,
                        "name": "Unknown (100661)",
                        "owner_seat_id": 1,
                        "controller_seat_id": 1,
                        "object_kind": "TOKEN",
                        "card_types": ["CardType_Artifact"],
                        "subtypes": ["Mutagen"],
                    },
                    {
                        "instance_id": 775,
                        "grp_id": 100662,
                        "name": "Unknown (100662)",
                        "owner_seat_id": 1,
                        "controller_seat_id": 1,
                        "object_kind": "TOKEN",
                        "card_types": ["CardType_Creature"],
                        "subtypes": ["Plant"],
                        "power": 0,
                        "toughness": 1,
                    },
                    {
                        "instance_id": 776,
                        "grp_id": 55501,
                        "name": "Unknown Shores",
                        "owner_seat_id": 1,
                        "controller_seat_id": 1,
                        "object_kind": "CARD",
                        "card_types": ["CardType_Land"],
                    },
                ],
                "my_hand": [],
            },
        }
    )
    payload = rec.build_payload(match_id="m-token-live-1", result="win")
    assert payload is not None
    tok_live = payload["cards"]["100661"]
    assert tok_live["name"] == "Mutagen Token"
    assert tok_live["type"] == "Token Artifact — Mutagen"
    assert tok_live.get("is_token") is True
    plant_tok = payload["cards"]["100662"]
    assert plant_tok["name"] == "0/1 Plant Token"
    assert plant_tok["power"] == "0"
    assert plant_tok["toughness"] == "1"
    assert payload["cards"]["55501"]["name"] == "Unknown Shores"

    # 2. Server bundle extraction + enrichment with "Unknown (<gid>)" in final_state
    gre_token_event = {
        "greToClientEvent": {
            "greToClientMessages": [
                {
                    "type": "GREMessageType_GameStateMessage",
                    "systemSeatIds": [1],
                    "gameStateMessage": {
                        "type": "GameStateType_Full",
                        "turnInfo": {
                            "turnNumber": 1,
                            "activePlayer": 1,
                            "phase": "Phase_Main1",
                            "step": "",
                        },
                        "players": [
                            {"systemSeatNumber": 1, "lifeTotal": 20},
                            {"systemSeatNumber": 2, "lifeTotal": 20},
                        ],
                        "zones": [{"zoneId": 28, "type": "ZoneType_Battlefield", "ownerSeatId": 1}],
                        "gameObjects": [
                            {
                                "instanceId": 774,
                                "grpId": 100661,
                                "zoneId": 28,
                                "ownerSeatId": 1,
                                "controllerSeatId": 1,
                                "type": "GameObjectType_Token",
                                "cardTypes": ["CardType_Artifact"],
                                "subtypes": ["SubType_Mutagen"],
                            }
                        ],
                    },
                }
            ]
        }
    }
    bundle = {
        "match_id": "m-token-bundle-1",
        "result": "win",
        "player_log": {"events": [{"json": json.dumps(gre_token_event)}]},
        "final_state": {
            "match_id": "m-token-bundle-1",
            "local_seat_id": 1,
            "zones": {
                "battlefield": [
                    {
                        "instance_id": 774,
                        "grp_id": 100661,
                        "name": "Unknown (100661)",
                        "object_kind": "TOKEN",
                    }
                ]
            },
        },
    }
    ext = replays.extract_replay_from_bundle(bundle)
    enriched = asyncio.run(replays.enrich_cards_with_scryfall(ext["cards"]))
    tok_ext = enriched["100661"]
    assert tok_ext["name"] == "Mutagen Token"
    assert tok_ext["type"] == "Token Artifact — Mutagen"
    assert tok_ext.get("is_token") is True
    assert tok_ext["img"] == ""
    assert tok_ext["art"] == ""


def test_token_copy_sharing_grp_id_with_real_card(site) -> None:
    """Token copies sharing a grp_id with a printed card must not poison is_token on the card."""
    _client, _db, _app = site
    import replays

    # Live recorder: token copy registered before real card (and real card before token copy)
    rec = LiveReplayRecorder()
    rec.record_snapshot(
        {
            "match_id": "m-tok-copy-1",
            "local_seat_id": 1,
            "turn": {"turn_number": 2, "active_player": 1, "phase": "Phase_Main1", "step": ""},
            "players": [
                {"seat_id": 1, "is_local": True, "life_total": 20},
                {"seat_id": 2, "is_local": False, "life_total": 20},
            ],
            "zones": {
                "battlefield": [
                    {
                        "instance_id": 101,
                        "grp_id": 88001,
                        "name": "Llanowar Elves",
                        "owner_seat_id": 1,
                        "controller_seat_id": 1,
                        "object_kind": "TOKEN",
                        "card_types": ["CardType_Creature"],
                        "subtypes": ["Elf", "Druid"],
                    },
                    {
                        "instance_id": 102,
                        "grp_id": 88001,
                        "name": "Llanowar Elves",
                        "owner_seat_id": 1,
                        "controller_seat_id": 1,
                        "object_kind": "CARD",
                        "card_types": ["CardType_Creature"],
                        "subtypes": ["Elf", "Druid"],
                    },
                ],
                "my_hand": [],
            },
        }
    )
    payload = rec.build_payload(match_id="m-tok-copy-1", result="win")
    assert payload is not None
    assert "is_token" not in payload["cards"]["88001"]
    assert payload["cards"]["88001"]["name"] == "Llanowar Elves"

    # Server extractor: real card and token copy share grpId 88001 (token emitted both before and after)
    gre_copy = {
        "greToClientEvent": {
            "greToClientMessages": [
                {
                    "type": "GREMessageType_GameStateMessage",
                    "systemSeatIds": [1],
                    "gameStateMessage": {
                        "type": "GameStateType_Full",
                        "turnInfo": {"turnNumber": 1, "activePlayer": 1, "phase": "Phase_Main1", "step": ""},
                        "players": [
                            {"systemSeatNumber": 1, "lifeTotal": 20},
                            {"systemSeatNumber": 2, "lifeTotal": 20},
                        ],
                        "zones": [{"zoneId": 28, "type": "ZoneType_Battlefield", "ownerSeatId": 1}],
                        "gameObjects": [
                            {
                                "instanceId": 201,
                                "grpId": 88001,
                                "zoneId": 28,
                                "ownerSeatId": 1,
                                "controllerSeatId": 1,
                                "type": "GameObjectType_Token",
                                "cardTypes": ["CardType_Creature"],
                                "subtypes": ["SubType_Elf"],
                            },
                            {
                                "instanceId": 202,
                                "grpId": 88001,
                                "zoneId": 28,
                                "ownerSeatId": 1,
                                "controllerSeatId": 1,
                                "type": "GameObjectType_Card",
                                "cardTypes": ["CardType_Creature"],
                                "subtypes": ["SubType_Elf"],
                            },
                        ],
                    },
                }
            ]
        }
    }
    ext = replays.extract_replay_from_bundle(
        {
            "match_id": "m-tok-copy-2",
            "player_log": {"events": [{"json": json.dumps(gre_copy)}]},
            "final_state": {
                "match_id": "m-tok-copy-2",
                "local_seat_id": 1,
                "zones": {"battlefield": [{"grp_id": 88001, "name": "Llanowar Elves"}]},
            },
        }
    )
    assert "is_token" not in ext["cards"]["88001"]
    assert ext["cards"]["88001"]["name"] == "Llanowar Elves"


def _make_bundle_payload(match_id: str, turns: list[int]) -> bytes:
    msgs = []
    for idx, tnum in enumerate(turns):
        gsm: dict = {
            "type": "GameStateType_Full" if idx == 0 else "GameStateType_Diff",
            "turnInfo": {
                "turnNumber": tnum,
                "activePlayer": 1 if idx % 2 == 0 else 2,
                "phase": "Phase_Main1" if idx % 2 == 0 else "Phase_Combat",
                "step": "" if idx % 2 == 0 else "Step_DeclareAttack",
            },
            "players": [
                {"systemSeatNumber": 1, "lifeTotal": 20 - idx},
                {"systemSeatNumber": 2, "lifeTotal": 20},
            ],
        }
        if idx == 0:
            gsm["zones"] = [{"zoneId": 28, "type": "ZoneType_Battlefield", "ownerSeatId": 1}]
            gsm["gameObjects"] = []
        msgs.append(
            {"type": "GREMessageType_GameStateMessage", "systemSeatIds": [1], "gameStateMessage": gsm}
        )
    bundle = {
        "schema": 1,
        "install_id": "inst-ctrl-1",
        "match_id": match_id,
        "result": "win",
        "started_at": time.time(),
        "settings_subset": {"autopilot_enabled": True},
        "final_state": {"match_id": match_id, "local_seat_id": 1},
        "player_log": {"events": [{"json": json.dumps({"greToClientEvent": {"greToClientMessages": msgs}})}]},
    }
    return gzip.compress(json.dumps(bundle).encode("utf-8"))


def test_auto_upgrade_controls_privacy_no_downgrade_and_html_path(site, monkeypatch) -> None:
    """Verify multi-step control, 1-step client_checked idempotency, privacy, no-downgrade, and HTML upgrade."""
    import match_bundles
    import replays

    monkeypatch.setattr(match_bundles, "MIN_UPLOAD_INTERVAL_S", 0.0)
    client, db, _app = site
    csrf = _sign_in_web(client, PATRON_KEY)
    client.patch("/v1/profile/settings", headers={"X-CSRF-Token": csrf}, json={"replay_mode": "all"})

    # A) Multi-step client replay must NOT auto-upgrade even when bundle has more turns
    up_a = client.post(
        "/api/match-bundle",
        headers={**_auth(PATRON_KEY), "X-MTGACoach-Install-ID": "inst-ctrl-1"},
        content=_make_bundle_payload("m-ctrl-multi", [1, 2, 3, 4]),
    )
    assert up_a.status_code == 200
    multi = _sample_replay_payload("m-ctrl-multi", autopilot=True)
    assert len(multi["steps"]) == 2
    r_multi = client.post("/v1/replays", headers=_auth(PATRON_KEY), json=multi)
    sid_multi = r_multi.json()["share_id"]

    client.cookies.clear()
    got_multi = client.get(f"/v1/replays/{sid_multi}")
    assert got_multi.status_code == 200
    assert len(got_multi.json()["steps"]) == 2
    with db.get_db() as conn:
        row_m = conn.execute(
            "SELECT source, step_count FROM match_replays WHERE share_id = ?", (sid_multi,)
        ).fetchone()
    assert row_m["source"] == "client"
    assert row_m["step_count"] == 2

    # B) Genuinely 1-step bundle marks client -> client_checked and avoids re-parsing on second GET
    up_b = client.post(
        "/api/match-bundle",
        headers={**_auth(PATRON_KEY), "X-MTGACoach-Install-ID": "inst-ctrl-1"},
        content=_make_bundle_payload("m-ctrl-1step", [1]),
    )
    assert up_b.status_code == 200
    one_step = _sample_replay_payload("m-ctrl-1step", autopilot=True)
    one_step["steps"] = [one_step["steps"][-1]]
    sid_1 = client.post("/v1/replays", headers=_auth(PATRON_KEY), json=one_step).json()["share_id"]

    calls = 0
    orig_extract = replays.extract_replay_from_bundle

    def _counting_extract(*args, **kwargs):
        nonlocal calls
        calls += 1
        return orig_extract(*args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(replays, "extract_replay_from_bundle", _counting_extract)
        assert client.get(f"/v1/replays/{sid_1}").status_code == 200
        assert calls == 1
        assert client.get(f"/v1/replays/{sid_1}").status_code == 200
        assert calls == 1  # Not re-parsed once marked client_checked
    with db.get_db() as conn:
        row_1 = conn.execute(
            "SELECT source, step_count FROM match_replays WHERE share_id = ?", (sid_1,)
        ).fetchone()
    assert row_1["source"] == "client_checked"

    # C) HTML GET /matches/{share_id} upgrades 1-step replay AND preserves client deck metadata + colors
    up_c = client.post(
        "/api/match-bundle",
        headers={**_auth(PATRON_KEY), "X-MTGACoach-Install-ID": "inst-ctrl-1"},
        content=_make_bundle_payload("m-html-up", [1, 2, 3]),
    )
    assert up_c.status_code == 200
    html_one = _sample_replay_payload("m-html-up", autopilot=True)
    html_one["meta"]["deck_name"] = "Azorius Tempo"
    html_one["meta"]["deck_colors"] = "WU"
    html_one["meta"]["opponent_colors"] = "BR"
    html_one["steps"] = [html_one["steps"][-1]]
    sid_html = client.post("/v1/replays", headers=_auth(PATRON_KEY), json=html_one).json()["share_id"]

    page = client.get(f"/matches/{sid_html}")
    assert page.status_code == 200
    assert "replay.css?v=5" in page.text
    assert "replay.js?v=5" in page.text
    got_html_json = client.get(f"/v1/replays/{sid_html}").json()
    assert len(got_html_json["steps"]) == 3
    assert got_html_json["meta"]["deck_name"] == "Azorius Tempo"
    assert got_html_json["meta"]["deck_colors"] == "WU"
    assert got_html_json["meta"]["opponent_colors"] == "BR"

    # D) Late 1-step client upload must NOT downgrade an existing multi-step bundle replay
    downgrade = client.post("/v1/replays", headers=_auth(PATRON_KEY), json=html_one)
    assert downgrade.status_code == 200
    assert downgrade.json()["step_count"] == 3
    with db.get_db() as conn:
        row_h = conn.execute(
            "SELECT source, step_count FROM match_replays WHERE share_id = ?", (sid_html,)
        ).fetchone()
    assert row_h["source"] == "bundle"
    assert row_h["step_count"] == 3
    assert len(client.get(f"/v1/replays/{sid_html}").json()["steps"]) == 3

    # E) Private 1-step replay returns 404 to unauthenticated callers and remains un-upgraded
    up_e = client.post(
        "/api/match-bundle",
        headers={**_auth(PATRON_KEY), "X-MTGACoach-Install-ID": "inst-ctrl-1"},
        content=_make_bundle_payload("m-priv-1", [1, 2]),
    )
    assert up_e.status_code == 200
    priv_one = _sample_replay_payload("m-priv-1", autopilot=True)
    priv_one["steps"] = [priv_one["steps"][-1]]
    sid_priv = client.post("/v1/replays", headers=_auth(PATRON_KEY), json=priv_one).json()["share_id"]
    csrf = _sign_in_web(client, PATRON_KEY)
    client.patch("/v1/profile/settings", headers={"X-CSRF-Token": csrf}, json={"replay_mode": "off"})

    client.cookies.clear()
    assert client.get(f"/v1/replays/{sid_priv}").status_code == 404
    assert client.get(f"/matches/{sid_priv}").status_code == 404
    with db.get_db() as conn:
        row_p = conn.execute(
            "SELECT source, step_count FROM match_replays WHERE share_id = ?", (sid_priv,)
        ).fetchone()
    assert row_p["source"] == "client"
    assert row_p["step_count"] == 1


def test_enrich_cards_with_scryfall_not_found_and_token_copy(site, monkeypatch) -> None:
    """Mock Scryfall HTTP responses to verify 404 suppression, ability lookup, and token copies."""
    import asyncio

    import replays

    _client, _db, app = site
    monkeypatch.setenv("REPLAY_SCRYFALL_LOOKUP", "1")

    class _FakeResp:
        def __init__(self, status_code: int, body: dict | None = None) -> None:
            self.status_code = status_code
            self._body = body or {}

        def json(self) -> dict:
            return self._body

    class _FakeHttpClient:
        async def post(self, url: str, **kwargs) -> _FakeResp:
            assert url == replays.SCRYFALL_COLLECTION_URL
            return _FakeResp(
                200,
                {
                    "data": [
                        {
                            "name": "Llanowar Elves",
                            "mana_cost": "{G}",
                            "type_line": "Creature — Elf Druid",
                            "colors": ["G"],
                            "rarity": "common",
                            "oracle_text": "{T}: Add {G}.",
                            "image_uris": {
                                "normal": "https://cards.scryfall.io/normal/front/l/e/elves.jpg",
                                "art_crop": "https://cards.scryfall.io/art_crop/front/l/e/elves.jpg",
                            },
                        }
                    ],
                    "not_found": [
                        {"name": "Nonexistent Card"},
                        {"name": "Fake Ability Source"},
                    ],
                },
            )

        async def get(self, url: str, **kwargs) -> _FakeResp:
            if url.endswith("/999888"):
                return _FakeResp(404)
            return _FakeResp(404)

        async def aclose(self) -> None:
            return None

    monkeypatch.setattr(app.state, "http_client", _FakeHttpClient())
    cards = {
        # Numeric gid card whose name 404s in /cards/collection -> must NOT get /cards/arena/777111 URL
        "777111": {"name": "Nonexistent Card", "img": "", "art": ""},
        # Ability whose stripped name 404s -> must NOT get /cards/named URL
        "777222": {"name": "Fake Ability Source ability", "img": "", "art": ""},
        # Unnamed card returning 404 from /cards/arena/999888 -> no /cards/arena/999888 URL
        "999888": {"name": "Unknown (999888)", "img": "", "art": ""},
        # Synthesized token -> skipped completely
        "100661": {"name": "Mutagen Token", "is_token": True, "img": "", "art": ""},
        # Token copy with printed card name -> resolved from /cards/collection
        "n:token_elves": {"name": "Llanowar Elves", "is_token": True, "img": "", "art": ""},
    }
    enriched = asyncio.run(replays.enrich_cards_with_scryfall(cards))
    assert enriched["777111"]["img"] == ""
    assert enriched["777222"]["img"] == ""
    assert enriched["999888"]["img"] == ""
    assert enriched["100661"]["img"] == ""
    assert enriched["n:token_elves"]["img"] == "https://cards.scryfall.io/normal/front/l/e/elves.jpg"


def test_linked_arena_account_replays_and_profile_routing_preserve_anonymous_handle(site) -> None:
    """Single-key multi-Arena routing binds profile settings & replays to each linked account
    while keeping un-named linked accounts as 'Player #XXXX' by default."""
    client, db, _app = site
    import match_bundles
    import replays

    now = time.time()
    root_owner = match_bundles.owner_of(PATRON_KEY)
    acct1_hash = "111111111111111111111111"
    acct2_hash = "222222222222222222222222"

    # 1. Primary Arena account binds to root_owner and enables replays + custom handle.
    r1 = client.post(
        "/v1/sync/push",
        headers={**_auth(PATRON_KEY), "X-Arena-Account-Id": acct1_hash},
        json={
            "arena_account_id": acct1_hash,
            "matches": [
                {
                    "match_id": "m-acct1-1",
                    "played_at": now - 120,
                    "result": "win",
                    "format_name": "Ladder",
                    "deck_name": "Mono-White Auras",
                    "autopilot": True,
                }
            ],
        },
    )
    assert r1.status_code == 200
    s1 = client.patch(
        "/v1/profile/settings",
        headers={**_auth(PATRON_KEY), "X-Arena-Account-Id": acct1_hash},
        json={"display_name": "ArmourPrimary", "leaderboard_opt_in": True, "replay_mode": "all"},
    )
    assert s1.status_code == 200
    assert s1.json()["profile"]["display_name"] == "ArmourPrimary"

    # 2. Second Arena account under the same key auto-provisions a linked profile
    #    that stays anonymous ("Player #XXXX") until the user explicitly opts into a custom name.
    r2 = client.post(
        "/v1/sync/push",
        headers={**_auth(PATRON_KEY), "X-Arena-Account-Id": acct2_hash},
        json={
            "arena_account_id": acct2_hash,
            "matches": [
                {
                    "match_id": "m-acct2-new",
                    "played_at": now - 60,
                    "result": "win",
                    "format_name": "Brawl Ladder",
                    "deck_name": "Elspeth Brawl",
                    "autopilot": True,
                },
                {
                    "match_id": "m-acct2-legacy",
                    "played_at": now - 90,
                    "result": "loss",
                    "format_name": "Brawl Ladder",
                    "deck_name": "Elspeth Brawl",
                    "autopilot": True,
                },
            ],
        },
    )
    assert r2.status_code == 200

    me2_anon = client.get(
        "/v1/profile/me",
        headers={**_auth(PATRON_KEY), "X-Arena-Account-Id": acct2_hash},
    )
    assert me2_anon.status_code == 200
    prof2 = me2_anon.json()["profile"]
    assert prof2["owner"] != root_owner
    assert prof2["display_name"] == ""
    assert prof2["effective_handle"].startswith("Player #")
    assert prof2["replay_mode"] == "all"

    # 3. Updating settings from Account 2 edits Account 2 (not Account 1) and never 409s on itself.
    s2 = client.patch(
        "/v1/profile/settings",
        headers={**_auth(PATRON_KEY), "X-Arena-Account-Id": acct2_hash},
        json={"display_name": "ArmourAlt", "leaderboard_opt_in": True, "replay_mode": "all"},
    )
    assert s2.status_code == 200
    assert s2.json()["profile"]["display_name"] == "ArmourAlt"
    # Re-saving the same handle on Account 2 succeeds (no spurious 409) and leaves Account 1 untouched.
    s2_again = client.patch(
        "/v1/profile/settings",
        headers={**_auth(PATRON_KEY), "X-Arena-Account-Id": acct2_hash},
        json={"display_name": "ArmourAlt"},
    )
    assert s2_again.status_code == 200
    me1_check = client.get(
        "/v1/profile/me",
        headers={**_auth(PATRON_KEY), "X-Arena-Account-Id": acct1_hash},
    )
    assert me1_check.json()["profile"]["display_name"] == "ArmourPrimary"

    # 4. Replay uploaded with Account 2's arena_account_id stores directly under child_owner.
    up2 = client.post(
        "/v1/replays",
        headers={**_auth(PATRON_KEY), "X-Arena-Account-Id": acct2_hash},
        json=_sample_replay_payload("m-acct2-new"),
    )
    assert up2.status_code == 200
    share_new = up2.json()["share_id"]
    with db.get_db() as conn:
        row_new = conn.execute(
            "SELECT owner FROM match_replays WHERE share_id = ?", (share_new,)
        ).fetchone()
    assert row_new["owner"] == prof2["owner"]

    # 5. Legacy replay uploaded under root_owner (no arena_account_id) STILL attaches to Account 2's match list.
    up_legacy = client.post(
        "/v1/replays",
        headers=_auth(PATRON_KEY),
        json=_sample_replay_payload("m-acct2-legacy"),
    )
    assert up_legacy.status_code == 200
    share_legacy = up_legacy.json()["share_id"]

    me2_after = client.get(
        "/v1/profile/me",
        headers={**_auth(PATRON_KEY), "X-Arena-Account-Id": acct2_hash},
    ).json()
    by_mid = {m["match_id"]: m for m in me2_after["recent_matches"]}
    assert by_mid["m-acct2-new"]["replay_url"] == f"/matches/{share_new}"
    assert by_mid["m-acct2-legacy"]["replay_url"] == f"/matches/{share_legacy}"

    # 6. Opposite privacy controls:
    # (a) Clearing display_name reverts to "Player #XXXX".
    s2_clear = client.patch(
        "/v1/profile/settings",
        headers={**_auth(PATRON_KEY), "X-Arena-Account-Id": acct2_hash},
        json={"display_name": "", "replay_mode": "off"},
    )
    assert s2_clear.status_code == 200
    assert s2_clear.json()["profile"]["effective_handle"].startswith("Player #")
    # (b) With replay_mode="off", new replay upload on Account 2 is skipped, and public lookup omits replays.
    up_skip = client.post(
        "/v1/replays",
        headers={**_auth(PATRON_KEY), "X-Arena-Account-Id": acct2_hash},
        json=_sample_replay_payload("m-acct2-skipped"),
    )
    assert up_skip.status_code == 200
    assert up_skip.json().get("skipped") is True
    with db.get_db() as conn:
        pub_links = replays.lookup_match_replay_links(
            conn,
            prof2["owner"],
            [{"match_id": "m-acct2-new", "autopilot": True}],
            is_patron=True,
            replay_mode="off",
            include_private=False,
        )
    assert pub_links == {}
    # (c) Unrelated owner never sees linked replays.
    with db.get_db() as conn:
        other_links = replays.lookup_match_replay_links(
            conn,
            "unrelated_owner99",
            [{"match_id": "m-acct2-new", "autopilot": True}],
            is_patron=True,
            replay_mode="all",
            include_private=True,
        )
    assert other_links == {}
