"""Tests for Patreon tier entitlements, Multi-Account seats (up to 3), and anti-sharing leases."""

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
def isolated_db(tmp_path, monkeypatch):
    monkeypatch.setenv("CONFIG_PATH", str(Path(WEBSITE_DIR) / "config.yaml"))
    monkeypatch.setenv("ADMIN_PASSWORD", "test-admin-pw")
    import bug_reports
    import db
    import match_bundles
    import profiles

    test_db = tmp_path / "test_seats.db"
    monkeypatch.setattr(db, "DB_PATH", test_db)
    db.init_db()
    match_bundles.init_db()
    profiles.init_db()
    bug_reports.init_db()
    return db


def test_tier_resolution_og_patron_and_multi_account(isolated_db):
    import patreon

    included = [
        {
            "type": "tier",
            "id": "2122333",
            "attributes": {"title": "MTGA Coach OG Tier", "amount_cents": 1000},
        },
        {
            "type": "tier",
            "id": "30213244",
            "attributes": {"title": "MTGA Coach Patron", "amount_cents": 1500},
        },
        {
            "type": "tier",
            "id": "30213251",
            "attributes": {"title": "MTGA Coach Patron Multi-Account", "amount_cents": 2000},
        },
    ]

    assert patreon._resolve_tier_from_entitled([{"id": "2122333"}], included) == ("og", 1)
    assert patreon._resolve_tier_from_entitled([{"id": "30213244"}], included) == ("patron", 1)
    assert patreon._resolve_tier_from_entitled([{"id": "30213251"}], included) == ("multi_account", 3)
    # Even without included tier attributes, pinned Multi-Account ID resolves cleanly
    assert patreon._resolve_tier_from_entitled([{"id": "30213251"}], []) == ("multi_account", 3)
    # Amount-based fallback also recognizes $20+ pledge
    assert patreon._resolve_tier_from_entitled([], [], pledge_cents=2000) == ("multi_account", 3)


def test_seat_mint_limit_revoke_and_downgrade_enforcement(isolated_db, monkeypatch):
    import match_bundles
    import patreon
    import profiles
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    db = isolated_db
    primary_key = "sk-primary-multi-key-123456"
    db._ensure_db()
    patreon._record_key(
        "multi@example.com",
        "Multi Grinder",
        primary_key,
        "Patreon oauth (active_patron) (patron_id=p-multi)",
        tier_slug="multi_account",
        max_seats=3,
    )
    primary_owner = match_bundles.owner_of(primary_key)
    profiles.record_discord_identity(
        primary_owner,
        discord_user_id="123456789012345678",
        discord_handle="multi_mage",
        auth_source="subscriber",
    )

    minted = iter(["sk-seat-2-key-abcdef", "sk-seat-3-key-ghijkl"])
    deleted = []
    monkeypatch.setattr(patreon, "mint_seat_litellm_key", AsyncMock(side_effect=lambda *a, **k: next(minted)))
    monkeypatch.setattr(
        patreon,
        "delete_litellm_key",
        AsyncMock(side_effect=lambda k: deleted.append(k) or True),
    )

    async def fake_auth(request, required=True, check_csrf=False, allow_bearer=True):
        return {"owner": primary_owner, "primary_owner": primary_owner, "auth_source": "subscriber"}

    monkeypatch.setattr(profiles, "resolve_auth", fake_auth)

    app = FastAPI()
    app.include_router(profiles.router)
    client = TestClient(app)

    # Mint Seat 2 & Seat 3
    r2 = client.post("/v1/profile/seats", json={"label": "Alt 2", "expected_arena_account": "alt2"})
    assert r2.status_code == 200
    assert r2.json()["license_key"] == "sk-seat-2-key-abcdef"
    assert r2.json()["seat"]["seat_number"] == 2

    # Seat 2 validates via db.check_license
    seat2_check = db.check_license("sk-seat-2-key-abcdef")
    assert seat2_check is not None
    assert seat2_check["status"] == "active"
    assert seat2_check["seat_number"] == 2
    assert seat2_check["expected_arena_account"] == "alt2"

    r3 = client.post("/v1/profile/seats", json={"label": "Alt 3"})
    assert r3.status_code == 200
    assert r3.json()["seat"]["seat_number"] == 3

    # 4th seat rejected cleanly (max 3)
    r4 = client.post("/v1/profile/seats", json={"label": "Alt 4"})
    assert r4.status_code == 409

    # Downgrade from Multi-Account (3) -> Patron (1) revokes Seats 2 & 3 automatically
    asyncio.run(
        patreon.ensure_active_key(
            "multi@example.com",
            "Multi Grinder",
            "p-multi",
            "webhook membership",
            tier_slug="patron",
            max_seats=1,
        )
    )
    assert set(deleted) == {"sk-seat-2-key-abcdef", "sk-seat-3-key-ghijkl"}
    assert db.check_license("sk-seat-2-key-abcdef")["status"] == "revoked"
    assert db.check_license("sk-seat-3-key-ghijkl")["status"] == "revoked"
    # Seat 1 remains active!
    assert db.check_license(primary_key)["status"] == "active"
    # Now minting a seat is blocked with 403
    r_blocked = client.post("/v1/profile/seats", json={"label": "Denied"})
    assert r_blocked.status_code == 403


def test_session_lease_anti_sharing_and_legitimate_controls(isolated_db):
    import abuse_protection

    db = isolated_db
    t0 = 1_700_000_000.0

    # 1. Seat 1 active from Home IP on Install A
    res1 = abuse_protection.check_and_record_session_lease(
        db.get_db,
        license_key="sk-seat1",
        subscription_group="user@example.com",
        install_id="inst-A",
        network_hash="net-home",
        enforce=True,
        now=t0,
    )
    assert res1["ok"] is True

    # 2. Control: Same Install A switches to Hotspot IP (VPN/Wi-Fi switch) -> ALLOWED
    res2 = abuse_protection.check_and_record_session_lease(
        db.get_db,
        license_key="sk-seat1",
        subscription_group="user@example.com",
        install_id="inst-A",
        network_hash="net-hotspot",
        enforce=True,
        now=t0 + 30,
    )
    assert res2["ok"] is True

    # 3. Control: Seat 2 active simultaneously from the SAME Hotspot/Household IP on Install B -> ALLOWED
    res3 = abuse_protection.check_and_record_session_lease(
        db.get_db,
        license_key="sk-seat2",
        subscription_group="user@example.com",
        install_id="inst-B",
        network_hash="net-hotspot",
        enforce=True,
        now=t0 + 60,
    )
    assert res3["ok"] is True

    # 4. Abuse case: Friend on Install C from DIFFERENT IP tries to use Seat 2 concurrently -> BLOCKED
    res4 = abuse_protection.check_and_record_session_lease(
        db.get_db,
        license_key="sk-seat2",
        subscription_group="user@example.com",
        install_id="inst-C",
        network_hash="net-friend-house",
        enforce=True,
        now=t0 + 120,
    )
    assert res4["ok"] is False
    assert res4["status"] == "blocked_concurrent_ip"

    # 5. Control: After 15+ minutes idle, switching to a new laptop at another location -> ALLOWED
    res5 = abuse_protection.check_and_record_session_lease(
        db.get_db,
        license_key="sk-seat1",
        subscription_group="user@example.com",
        install_id="inst-laptop",
        network_hash="net-hotel",
        enforce=True,
        now=t0 + 1200,
    )
    assert res5["ok"] is True


def test_secondary_seat_cannot_manage_seats_and_delete_clears_lease(isolated_db, monkeypatch):
    import abuse_protection
    import match_bundles
    import patreon
    import profiles
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    db = isolated_db
    primary_key = "sk-primary-seat1-111111"
    seat2_key = "sk-secondary-seat2-222222"
    patreon._record_key(
        "owner@example.com",
        "Primary Owner",
        primary_key,
        "Patreon oauth (active_patron) (patron_id=p-1)",
        tier_slug="multi_account",
        max_seats=3,
    )
    db.upsert_subscriber_seat(
        "owner@example.com",
        seat_number=2,
        label="Alt Box",
        license_key=seat2_key,
        expected_arena_account="alt_acct",
    )
    # Record an active lease for Seat 2 so we verify revoke clears it
    abuse_protection.check_and_record_session_lease(
        db.get_db,
        license_key=seat2_key,
        subscription_group="owner@example.com",
        install_id="inst-seat2",
        network_hash="net-home",
        enforce=True,
        now=1_700_000_000.0,
    )

    primary_owner = match_bundles.owner_of(primary_key)
    seat2_owner = match_bundles.owner_of(seat2_key)
    active_auth = {"owner": seat2_owner, "primary_owner": seat2_owner, "auth_source": "subscriber"}

    async def fake_auth(request, required=True, check_csrf=False, allow_bearer=True):
        return active_auth

    deleted = []
    monkeypatch.setattr(profiles, "resolve_auth", fake_auth)
    monkeypatch.setattr(
        patreon,
        "delete_litellm_key",
        AsyncMock(side_effect=lambda k: deleted.append(k) or True),
    )

    app = FastAPI()
    app.include_router(profiles.router)
    client = TestClient(app)

    # Secondary seat can view GET /v1/profile/seats, but only sees its own seat (Seat 1 is hidden)
    r_get = client.get("/v1/profile/seats")
    assert r_get.status_code == 200
    assert r_get.json()["is_primary_caller"] is False
    assert [s["seat_number"] for s in r_get.json()["seats"]] == [2]

    # Secondary seat MUST be denied POST and DELETE
    assert client.post("/v1/profile/seats", json={"label": "Sneaky"}).status_code == 403
    assert client.delete("/v1/profile/seats/2").status_code == 403

    # Switch to primary Seat 1
    active_auth["owner"] = primary_owner
    active_auth["primary_owner"] = primary_owner

    # Cannot delete Seat 1
    assert client.delete("/v1/profile/seats/1").status_code == 400

    # Gateway failure on POST returns 503 and does not corrupt DB
    monkeypatch.setattr(
        patreon,
        "mint_seat_litellm_key",
        AsyncMock(side_effect=RuntimeError("LiteLLM timeout")),
    )
    r_503 = client.post("/v1/profile/seats", json={"label": "Seat 3"})
    assert r_503.status_code == 503
    assert len(db.list_subscriber_seats("owner@example.com")) == 1

    # Deleting Seat 2 succeeds, deletes LiteLLM key, and clears its session_leases row
    r_del = client.delete("/v1/profile/seats/2")
    assert r_del.status_code == 200
    assert deleted == [seat2_key]
    with db.get_db() as conn:
        leases = conn.execute("SELECT * FROM session_leases WHERE license_key = ?", (seat2_key,)).fetchall()
    assert leases == []


def test_seats_csrf_enforced_for_cookie_sessions(isolated_db, monkeypatch):
    import match_bundles
    import patreon
    import profiles
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    primary_key = "sk-csrf-primary-999999"
    patreon._record_key(
        "csrf@example.com",
        "CSRF Tester",
        primary_key,
        "Patreon oauth (active_patron)",
        tier_slug="multi_account",
        max_seats=3,
    )
    owner = match_bundles.owner_of(primary_key)
    with isolated_db.get_db() as conn:
        profiles.ensure_profile(conn, owner, auth_source="subscriber")
    raw_session, csrf_token = profiles.create_web_session(owner, "subscriber")

    monkeypatch.setattr(patreon, "mint_seat_litellm_key", AsyncMock(return_value="sk-csrf-seat2"))

    app = FastAPI()
    app.include_router(profiles.router)
    client = TestClient(app)
    client.cookies.set("mc-session", raw_session)

    # Missing CSRF header rejected
    r_no_csrf = client.post("/v1/profile/seats", json={"label": "No CSRF"})
    assert r_no_csrf.status_code == 403

    # Valid CSRF header succeeds
    r_ok = client.post(
        "/v1/profile/seats",
        json={"label": "With CSRF"},
        headers={"X-CSRF-Token": csrf_token},
    )
    assert r_ok.status_code == 200
    assert r_ok.json()["license_key"] == "sk-csrf-seat2"


def test_minimal_patreon_webhook_preserves_multi_account_seats(isolated_db, monkeypatch):
    import hashlib
    import hmac
    import json

    import patreon
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    db = isolated_db
    primary_key = "sk-keep-multi-primary"
    seat2_key = "sk-keep-multi-seat2"
    patreon._record_key(
        "KeepMulti@Example.COM",
        "Multi Patron",
        primary_key,
        "Patreon oauth (active_patron) (patron_id=p-keep)",
        tier_slug="multi_account",
        max_seats=3,
    )
    db.upsert_subscriber_seat(
        "keepmulti@example.com",
        seat_number=2,
        label="Second Rig",
        license_key=seat2_key,
    )

    deleted = []
    monkeypatch.setattr(
        patreon,
        "delete_litellm_key",
        AsyncMock(side_effect=lambda k: deleted.append(k) or True),
    )
    monkeypatch.setattr(patreon, "PATREON_WEBHOOK_SECRET", "whsec-test")
    monkeypatch.setattr(patreon, "PATREON_CAMPAIGN_ID", "camp-test")

    # Minimal webhook without tier fields or pledge amount must NOT downgrade to patron/1
    payload = {
        "data": {
            "id": "m-1",
            "type": "member",
            "attributes": {
                "email": "keepmulti@example.com",
                "full_name": "Multi Patron",
                "patron_status": "active_patron",
            },
            "relationships": {
                "campaign": {"data": {"id": "camp-test", "type": "campaign"}},
                "user": {"data": {"id": "p-keep", "type": "user"}},
            },
        },
        "included": [],
    }
    raw = json.dumps(payload).encode("utf-8")
    sig = hmac.new(b"whsec-test", raw, hashlib.md5).hexdigest()

    app = FastAPI()
    app.include_router(patreon.router)
    client = TestClient(app)
    resp = client.post(
        "/patreon/webhook",
        content=raw,
        headers={
            "Content-Type": "application/json",
            "X-Patreon-Event": "members:update",
            "X-Patreon-Signature": sig,
        },
    )
    assert resp.status_code == 200, resp.text
    assert deleted == []
    sub = db.check_license(primary_key)
    assert sub["tier_slug"] == "multi_account"
    assert sub["max_seats"] == 3
    assert db.check_license(seat2_key)["status"] == "active"


def test_mint_seat_litellm_key_retries_on_400_alias_collision(isolated_db, monkeypatch):
    import httpx
    import patreon

    calls = []

    class _FakeClient:
        async def post(self, url, headers=None, json=None):
            calls.append(json["key_alias"])
            req = httpx.Request("POST", url)
            if len(calls) == 1:
                return httpx.Response(400, text="duplicate key_alias", request=req)
            return httpx.Response(200, json={"key": "sk-retry-minted-key"}, request=req)

    monkeypatch.setattr(patreon, "_http", lambda: _FakeClient())
    monkeypatch.setattr(patreon, "LITELLM_MASTER_KEY", "sk-master-test")

    key = asyncio.run(patreon.mint_seat_litellm_key("retry@example.com", "Retry User", 2))
    assert key == "sk-retry-minted-key"
    assert len(calls) == 2
    assert calls[0] == "patreon-retry@example.com-seat2"
    assert calls[1].startswith("patreon-retry@example.com-seat2-")


def test_subscription_check_and_heartbeat_watch_vs_enforce_http(isolated_db, monkeypatch):
    import abuse_protection
    import patreon
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from routers import billing

    db = isolated_db
    primary_key = "sk-hb-test-key-12345"
    patreon._record_key(
        "hb@example.com",
        "HB Patron",
        primary_key,
        "Patreon oauth (active_patron)",
        tier_slug="patron",
        max_seats=1,
    )

    app = FastAPI()
    app.include_router(billing.router)
    client = TestClient(app)

    # Simulate verified Cloudflare tunnel origin hashing
    origin_net = {"hash": "net-home-1"}
    monkeypatch.setattr(
        abuse_protection,
        "request_origin",
        lambda req: {"network_hash": origin_net["hash"], "client_hash": "untrusted", "trusted_tunnel": True},
    )

    # Default mode is "watch": concurrent second IP is flagged but NOT blocked (HTTP 200)
    monkeypatch.delenv("MTGACOACH_SESSION_LEASE_MODE", raising=False)
    r1 = client.post(
        "/v1/session/heartbeat",
        headers={"Authorization": f"Bearer {primary_key}", "X-MTGACoach-Install-Id": "inst-1"},
    )
    assert r1.status_code == 200
    assert r1.json()["ok"] is True

    origin_net["hash"] = "net-other-2"
    r2 = client.post(
        "/v1/session/heartbeat",
        headers={"Authorization": f"Bearer {primary_key}", "X-MTGACoach-Install-Id": "inst-2"},
    )
    assert r2.status_code == 200
    assert r2.json()["status"] == "watch_concurrent_ip"

    # In "enforce" mode, concurrent second IP returns HTTP 409 with kind="subscriber"
    monkeypatch.setenv("MTGACOACH_SESSION_LEASE_MODE", "enforce")
    r3 = client.post(
        "/v1/session/heartbeat",
        headers={"Authorization": f"Bearer {primary_key}", "X-MTGACoach-Install-Id": "inst-2"},
    )
    assert r3.status_code == 409
    assert r3.json()["ok"] is False
    assert r3.json()["kind"] == "subscriber"

    r4 = client.post(
        "/v1/subscription/check",
        json={"license_key": primary_key},
        headers={"X-MTGACoach-Install-Id": "inst-2"},
    )
    assert r4.status_code == 409
    assert r4.json()["status"] == "concurrent_use_blocked"
    assert r4.json()["kind"] == "subscriber"
