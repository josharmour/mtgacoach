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
