"""Tests for Patreon -> Discord identity bridge, one-click leaderboard opt-in, and bug prefill."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

WEBSITE_DIR = str(Path(__file__).resolve().parents[1] / "website")
if WEBSITE_DIR not in sys.path:
    sys.path.insert(0, WEBSITE_DIR)


@pytest.fixture()
def isolated_website_db(tmp_path, monkeypatch):
    monkeypatch.setenv("CONFIG_PATH", str(Path(WEBSITE_DIR) / "config.yaml"))
    monkeypatch.setenv("ADMIN_PASSWORD", "test-admin-pw")
    import bug_reports
    import db
    import match_bundles
    import profiles

    test_db = tmp_path / "test_mtgacoach.db"
    monkeypatch.setattr(db, "DB_PATH", test_db)
    db.init_db()
    match_bundles.init_db()
    profiles.init_db()
    bug_reports.init_db()
    return test_db


def test_extract_patreon_discord_id_positive_and_negative():
    import patreon

    assert (
        patreon._extract_patreon_discord_id(
            {"social_connections": {"discord": {"user_id": "244670121795125250"}}}
        )
        == "244670121795125250"
    )
    assert patreon._extract_patreon_discord_id({"social_connections": {"discord": {"user_id": None}}}) == ""
    assert (
        patreon._extract_patreon_discord_id({"social_connections": {"discord": {"user_id": "not-digits"}}})
        == ""
    )
    assert patreon._extract_patreon_discord_id({"social_connections": {}}) == ""
    assert patreon._extract_patreon_discord_id({}) == ""


def test_sync_patreon_discord_saves_privately_without_overwriting_display_name(
    isolated_website_db, monkeypatch
):
    import bug_reports
    import db
    import patreon

    monkeypatch.setattr(
        bug_reports,
        "lookup_discord_user_by_id",
        AsyncMock(
            return_value={
                "user_id": "987654321012345678",
                "username": "milsen_ace",
                "display_name": "Milsen Ace",
                "in_guild": True,
            }
        ),
    )

    owner = "df45298700001111"
    resolved = asyncio.run(
        patreon.sync_patreon_discord_for_owner(owner, "987654321012345678", auth_source="subscriber")
    )
    assert resolved == "milsen_ace"

    with db.get_db() as conn:
        row = dict(conn.execute("SELECT * FROM player_profiles WHERE owner = ?", (owner,)).fetchone())
    # Private Discord fields stored; public display_name stays empty until user opts in!
    assert row["discord_user_id"] == "987654321012345678"
    assert row["discord_handle"] == "milsen_ace"
    assert row["display_name"] == ""
    assert row["is_patron"] == 1


def test_one_click_use_discord_as_display_name_and_missing_control(isolated_website_db, monkeypatch):
    import profiles
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    owner_with = "aaaa111122223333"
    owner_without = "bbbb111122223333"
    profiles.record_discord_identity(
        owner_with,
        discord_user_id="111222333444555666",
        discord_handle="cool_mage",
        auth_source="subscriber",
    )
    with profiles._get_db().get_db() as conn:
        profiles.ensure_profile(conn, owner_without, auth_source="subscriber")

    active_owner = {"owner": owner_with, "auth_source": "subscriber"}

    async def fake_resolve_auth(request, required=True, check_csrf=False, allow_bearer=True):
        return active_owner

    monkeypatch.setattr(profiles, "resolve_auth", fake_resolve_auth)
    monkeypatch.setattr(profiles, "_notify_discord_feed", lambda: None)

    app = FastAPI()
    app.include_router(profiles.router)
    client = TestClient(app)

    # Positive case: one-click opt-in sets display_name from saved Discord handle
    resp = client.patch("/v1/profile/settings", json={"use_discord_as_display_name": True})
    assert resp.status_code == 200
    prof = resp.json()["profile"]
    assert prof["display_name"] == "cool_mage"
    assert prof["leaderboard_opt_in"] is True

    # Negative control: profile without linked Discord gets 422 cleanly
    active_owner["owner"] = owner_without
    resp2 = client.patch("/v1/profile/settings", json={"use_discord_as_display_name": True})
    assert resp2.status_code == 422
    assert "No Discord username" in resp2.json()["detail"]


def test_bug_report_me_prefills_from_patreon_discord(isolated_website_db, monkeypatch):
    import bug_reports
    import match_bundles
    import profiles
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    test_key = "sk-patron-prefill-test"
    owner = match_bundles.owner_of(test_key)
    profiles.record_discord_identity(
        owner,
        discord_user_id="555666777888999000",
        discord_handle="",
        auth_source="subscriber",
    )
    monkeypatch.setattr(
        bug_reports,
        "lookup_discord_user_by_id",
        AsyncMock(
            return_value={
                "user_id": "555666777888999000",
                "username": "prefilled_user",
                "display_name": "Prefilled",
                "in_guild": True,
            }
        ),
    )

    app = FastAPI()
    app.include_router(bug_reports.router)
    app.dependency_overrides[match_bundles.authorize_upload] = lambda: {
        "license_key": test_key,
        "source": "subscriber",
    }
    client = TestClient(app)

    resp = client.get("/api/bug-reports/me")
    assert resp.status_code == 200
    body = resp.json()
    assert body["discord_handle"] == "prefilled_user"
    assert body["discord_user_id"] == "555666777888999000"


def test_public_player_and_leaderboard_never_leak_private_discord_fields(isolated_website_db, monkeypatch):
    import db
    import profiles
    import state
    from fastapi import FastAPI
    from fastapi.templating import Jinja2Templates
    from fastapi.testclient import TestClient

    tmpls = Jinja2Templates(directory=str(Path(WEBSITE_DIR) / "templates"))
    tmpls.env.globals["get_discord_invite_url"] = state.get_discord_invite_url
    monkeypatch.setattr(state, "templates", tmpls)

    owner = "cccc111122223333"
    profiles.record_discord_identity(
        owner,
        discord_user_id="999888777666555444",
        discord_handle="secret_discord_name",
        auth_source="subscriber",
    )
    with db.get_db() as conn:
        conn.execute(
            "UPDATE player_profiles SET display_name = 'PublicMage', leaderboard_opt_in = 1 WHERE owner = ?",
            (owner,),
        )
        conn.execute(
            """
            INSERT INTO player_matches (owner, match_id, deck_name, result, format_name, played_at)
            VALUES (?, 'm-priv-1', 'Mono-Red', 'win', 'Standard', 1700000000)
            """,
            (owner,),
        )

    app = FastAPI()
    app.include_router(profiles.router)
    client = TestClient(app)

    r_lb = client.get("/v1/leaderboard")
    assert r_lb.status_code == 200
    assert "999888777666555444" not in r_lb.text
    assert "secret_discord_name" not in r_lb.text

    r_player = client.get("/players/PublicMage")
    assert r_player.status_code == 200
    assert "999888777666555444" not in r_player.text
    assert "secret_discord_name" not in r_player.text


def test_backfill_patreon_discord_members_matches_mixed_case_email(isolated_website_db, monkeypatch):
    import bug_reports
    import db
    import httpx
    import match_bundles
    import patreon

    key = "sk-mixed-case-backfill"
    patreon._record_key(
        "MixedCase@Example.COM",
        "Mixed Patron",
        key,
        "Patreon oauth (active_patron)",
    )
    owner = match_bundles.owner_of(key)

    class _FakeClient:
        async def get(self, url, headers=None, params=None):
            req = httpx.Request("GET", url)
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "id": "mem-1",
                            "attributes": {
                                "email": "mixedcase@example.com",
                                "patron_status": "active_patron",
                            },
                            "relationships": {"user": {"data": {"id": "u-1", "type": "user"}}},
                        }
                    ],
                    "included": [
                        {
                            "id": "u-1",
                            "type": "user",
                            "attributes": {
                                "email": "mixedcase@example.com",
                                "social_connections": {"discord": {"user_id": "222333444555666777"}},
                            },
                        }
                    ],
                },
                request=req,
            )

    monkeypatch.setattr(patreon, "_http", lambda: _FakeClient())
    monkeypatch.setattr(patreon, "PATREON_CREATOR_TOKEN", "tok-test")
    monkeypatch.setattr(patreon, "PATREON_CAMPAIGN_ID", "camp-1")
    monkeypatch.setattr(
        bug_reports,
        "lookup_discord_user_by_id",
        AsyncMock(
            return_value={
                "user_id": "222333444555666777",
                "username": "mixed_discord",
                "display_name": "Mixed",
                "in_guild": True,
            }
        ),
    )

    stats = asyncio.run(patreon.backfill_patreon_discord_members())
    assert stats["ok"] is True
    assert stats["updated"] == 1
    with db.get_db() as conn:
        row = dict(conn.execute("SELECT * FROM player_profiles WHERE owner = ?", (owner,)).fetchone())
    assert row["discord_user_id"] == "222333444555666777"
    assert row["discord_handle"] == "mixed_discord"


def test_submit_bug_report_uses_saved_patreon_discord_user_id(isolated_website_db, tmp_path, monkeypatch):
    import base64
    import gzip
    import json

    import bug_reports
    import match_bundles
    import profiles
    import state
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    test_key = "sk-bug-saved-uid"
    owner = match_bundles.owner_of(test_key)
    profiles.record_discord_identity(
        owner,
        discord_user_id="333444555666777888",
        discord_handle="saved_reporter",
        auth_source="subscriber",
    )

    monkeypatch.setattr(bug_reports, "bug_reports_root", lambda: tmp_path / "bugs")
    monkeypatch.setattr(
        bug_reports,
        "lookup_discord_user_by_id",
        AsyncMock(
            return_value={
                "user_id": "333444555666777888",
                "username": "saved_reporter",
                "display_name": "Saved Reporter",
                "in_guild": True,
            }
        ),
    )
    monkeypatch.setattr(
        bug_reports,
        "verify_discord_member",
        AsyncMock(side_effect=AssertionError("Should use saved discord_user_id, not handle lookup")),
    )
    monkeypatch.setattr(state, "get_discord_bot_token", lambda: "bot-token")
    monkeypatch.setattr(state, "get_discord_guild_id", lambda: "guild-1")
    monkeypatch.setattr(state, "get_discord_bug_reports_channel_id", lambda: "chan-1")
    monkeypatch.setattr(state, "get_discord_fixed_tag_id", lambda: "")
    monkeypatch.setattr(state, "get_discord_bug_tag_ids", lambda: {})

    posted_calls = []

    async def fake_post_files(path, token, payload_json, files):
        posted_calls.append((path, payload_json))
        return {"id": "thread-999"}

    monkeypatch.setattr(bug_reports, "_discord_post_with_files", fake_post_files)
    monkeypatch.setattr(bug_reports, "_attach_replay_link_to_discord_message", AsyncMock(return_value=None))

    app = FastAPI()
    app.include_router(bug_reports.router)
    app.dependency_overrides[match_bundles.authorize_upload] = lambda: {
        "license_key": test_key,
        "source": "subscriber",
    }
    client = TestClient(app)

    gz = gzip.compress(json.dumps({"game_state": {"match_id": "m-bug-1"}}).encode("utf-8"))
    resp = client.post(
        "/api/bug-reports",
        json={
            "title": "Saved Discord ID bug test",
            "note": "Testing bug submission with omitted discord_handle so saved Patreon ID is used.",
            "category": "desktop",
            "report_gz_b64": base64.b64encode(gz).decode("ascii"),
            "force_new": True,
        },
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["discord_username"] == "saved_reporter"
    assert len(posted_calls) == 1
