"""Tests for Deck Builder v2 web UI templates, CSP compliance, and static assets."""

from __future__ import annotations

import re
import shutil
import subprocess
import time
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")
from fastapi.testclient import TestClient
from tests.website_app import WEBSITE_DIR, load_website_app

PATRON_KEY = "sk-patron-uiv2-1"
PATRON_KEY_2 = "sk-patron-uiv2-2"


@pytest.fixture()
def site(tmp_path: Path, monkeypatch):
    (tmp_path / "templates").symlink_to(WEBSITE_DIR / "templates", target_is_directory=True)
    (tmp_path / "static").symlink_to(WEBSITE_DIR / "static", target_is_directory=True)
    monkeypatch.setenv("DISCORD_INVITE_URL", "https://discord.gg/mtgacoach-test")
    app, db, patreon = load_website_app(tmp_path, monkeypatch)
    patreon._record_key("uiv2_1@example.com", "UIv2 User One", PATRON_KEY, "Patreon test 1")
    patreon._record_key("uiv2_2@example.com", "UIv2 User Two", PATRON_KEY_2, "Patreon test 2")
    with TestClient(app.app) as client:
        yield client, db, app


def _auth_header(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


def _login_session(client: TestClient, api_key: str) -> str:
    client.cookies.clear()
    mint = client.post("/v1/profile/login-token", headers=_auth_header(api_key))
    assert mint.status_code == 200
    tok = parse_qs(urlparse(mint.json()["login_url"]).query)["token"][0]
    ex = client.get(f"/profile/auth/exchange?token={tok}", follow_redirects=False)
    assert ex.status_code == 303
    return tok


def _assert_csp_clean(resp) -> None:
    html = resp.text
    assert "script-src 'self'" in resp.headers.get("content-security-policy", "")
    assert not re.search(r"<script(?![^>]*\bsrc=)[^>]*>", html, re.I), "Inline <script> is forbidden"
    assert not re.search(r"\bon[a-z]+\s*=", html, re.I), "Inline event handlers are forbidden"
    assert 'style="' not in html.lower(), "Inline style= attributes are forbidden"


def _seed_banned_and_legal_decks(client: TestClient) -> tuple[str, str, str, str]:
    now = time.time()
    sync = client.post(
        "/v1/sync/push",
        headers=_auth_header(PATRON_KEY),
        json={
            "catalog_entries": [
                {
                    "name": "Minsc & Boo, Timeless Heroes",
                    "rarity": "mythic",
                    "grp_id": 2001,
                    "colors": "RG",
                    "mana_cost": "{2}{R}{G}",
                    "type_line": "Legendary Planeswalker — Minsc",
                },
                {
                    "name": "Ruby, Daring Tracker",
                    "rarity": "uncommon",
                    "grp_id": 2002,
                    "colors": "RG",
                    "mana_cost": "{R}{G}",
                    "type_line": "Legendary Creature — Human Scout",
                },
                {
                    "name": "Forest",
                    "rarity": "common",
                    "grp_id": 2003,
                    "colors": "G",
                    "type_line": "Basic Land — Forest",
                },
                {
                    "name": "Mountain",
                    "rarity": "common",
                    "grp_id": 2004,
                    "colors": "R",
                    "type_line": "Basic Land — Mountain",
                },
            ],
            "collection": {
                "cards_by_name": {
                    "Minsc & Boo, Timeless Heroes": 1,
                    "Ruby, Daring Tracker": 1,
                    "Forest": 60,
                    "Mountain": 60,
                },
                "wildcards": {"common": 5, "uncommon": 3, "rare": 2, "mythic": 1},
            },
            "decks": [
                {
                    "arena_deck_id": "arena-minsc-ui",
                    "deck_identity": "ident-minsc-ui-1",
                    "name": "Minsc UI Brawl",
                    "format": "competitive_brawl",
                    "is_public": True,
                    "commander": [{"name": "Minsc & Boo, Timeless Heroes", "count": 1}],
                    "main": [
                        {"name": "Ruby, Daring Tracker", "count": 1},
                        {"name": "Forest", "count": 49},
                        {"name": "Mountain", "count": 49},
                    ],
                },
                {
                    "arena_deck_id": "arena-legal-ui",
                    "deck_identity": "ident-legal-ui-1",
                    "name": "Gruul Legal Standard",
                    "format": "standard",
                    "is_public": True,
                    "main": [
                        {"name": "Forest", "count": 30},
                        {"name": "Mountain", "count": 30},
                    ],
                },
            ],
            "matches": [
                {
                    "match_id": "uiv2-m1",
                    "played_at": now - 60,
                    "result": "loss",
                    "format_name": "Brawl_Ladder",
                    "deck_name": "Minsc UI Brawl",
                    "deck_identity": "ident-minsc-ui-1",
                }
            ],
        },
    )
    assert sync.status_code == 200
    decks = {d["name"]: d for d in client.get("/v1/decks", headers=_auth_header(PATRON_KEY)).json()["decks"]}
    return (
        decks["Minsc UI Brawl"]["id"],
        decks["Minsc UI Brawl"]["slug"],
        decks["Gruul Legal Standard"]["id"],
        decks["Gruul Legal Standard"]["slug"],
    )


def test_profile_renders_four_tabs_banlist_banner_and_three_builder_modes(site) -> None:
    client, _db, _app = site
    _login_session(client, PATRON_KEY)

    # Without banlist alerts: banner exists and has hidden attribute
    clean_resp = client.get("/profile")
    assert clean_resp.status_code == 200
    _assert_csp_clean(clean_resp)
    html = clean_resp.text

    # 4 unified tabs, no old Discover Decks top tab
    tab_ids = re.findall(r'role="tab"[^>]*id="([^"]+)"', html)
    assert tab_ids == ["tab-decks", "tab-builder", "tab-overview", "tab-leaderboard"]
    assert "Discover Decks" not in re.findall(r'role="tab"[^>]*>([^<]+)<', html)
    assert 'id="panel-discover"' not in html

    # Initial visibility matches My Decks active, others hidden="until-found"
    assert 'id="tab-decks" data-tab="decks" aria-selected="true" focusgroupstart' in html
    assert 'id="panel-decks" aria-labelledby="tab-decks" tabindex="0"' in html
    assert 'id="panel-builder" aria-labelledby="tab-builder" hidden="until-found"' in html
    assert 'id="panel-overview" aria-labelledby="tab-overview" hidden="until-found"' in html
    assert 'id="panel-leaderboard" aria-labelledby="tab-leaderboard" hidden="until-found"' in html

    # Version bump on assets
    assert "/static/css/profile.css?v=11" in html
    assert "/static/js/profile.js?v=11" in html

    # Banlist banner hidden when 0 alerts
    assert re.search(r'<div id="banlist-alert-banner"[^>]*\bhidden\b', html)

    # Upgraded My Decks table + top-mounted inline modifications panel + deck filter bar
    for col in (
        "Deck",
        "Legality",
        "Record",
        "Wildcards",
        "Actions",
    ):
        assert f"<th>{col}</th>" in html
    assert html.index('id="modifications-panel"') < html.index('id="my-decks-table"')
    assert 'data-deck-filter="active"' in html
    assert 'data-deck-filter="unplayed_arena"' in html
    assert 'data-deck-filter="archived"' in html
    assert 'data-deck-filter="all"' in html
    for elem_id in (
        "modifications-panel",
        "mod-edit-manual-btn",
        "mod-goal",
        "mod-owned-only",
        "mod-run-btn",
        "mod-diagnosis",
        "mod-list",
        "mod-apply-btn",
        "my-decks-search",
    ):
        assert f'id="{elem_id}"' in html

    # 3 Builder modes inside #panel-builder
    assert re.findall(r'data-builder-mode="([^"]+)"', html) == ["meta", "brew", "manual"]
    for elem_id in (
        "discover-format",
        "discover-craft",
        "discover-sort",
        "discover-search",
        "discover-table",
        "discover-body",
        "brew-seed-1",
        "brew-seed-2",
        "brew-seed-3",
        "brew-format",
        "brew-budget",
        "brew-archetype",
        "brew-submit-btn",
        "brew-banned-warning",
        "brew-result",
        "builder-name",
        "builder-format",
        "builder-archetype",
        "builder-card-search",
        "builder-import-text",
        "builder-card-list",
        "builder-save-btn",
        "builder-save-sync-btn",
    ):
        assert f'id="{elem_id}"' in html

    # Now seed a banned commander deck and confirm Banlist Alert banner renders visibly
    minsc_id, _minsc_slug, _std_id, _std_slug = _seed_banned_and_legal_decks(client)
    alert_resp = client.get("/profile")
    assert alert_resp.status_code == 200
    _assert_csp_clean(alert_resp)
    banner_match = re.search(r'<div id="banlist-alert-banner"[^>]*>', alert_resp.text)
    assert banner_match and "hidden" not in banner_match.group(0)
    assert "Minsc UI Brawl" in alert_resp.text
    assert f'data-deck-id="{minsc_id}"' in alert_resp.text


def test_deck_detail_renders_legality_pill_progression_and_owner_vs_non_owner_actions(site) -> None:
    client, _db, _app = site
    minsc_id, minsc_slug, _std_id, std_slug = _seed_banned_and_legal_decks(client)

    # Apply a modification in place so revision_progression has_progression becomes True
    apply_res = client.post(
        f"/v1/decks/{minsc_id}/modifications/apply",
        headers=_auth_header(PATRON_KEY),
        json={
            "queue_for_arena": False,
            "changes": [
                {
                    "kind": "swap_commander",
                    "pile": "commander",
                    "cut_card": "Minsc & Boo, Timeless Heroes",
                    "add_card": "Ruby, Daring Tracker",
                    "count": 1,
                    "checked": True,
                }
            ],
        },
    )
    assert apply_res.status_code == 200

    # Owner view of updated Minsc deck -> Legal pill, revision progression, Show Modifications panel
    _login_session(client, PATRON_KEY)
    owner_minsc = client.get(f"/decks/{minsc_slug}")
    assert owner_minsc.status_code == 200
    _assert_csp_clean(owner_minsc)
    assert "/static/css/profile.css?v=11" in owner_minsc.text
    assert "/static/js/profile.js?v=11" in owner_minsc.text
    assert 'id="detail-legality-pill"' in owner_minsc.text
    assert "Legal</span>" in owner_minsc.text
    assert 'id="detail-revision-progression"' in owner_minsc.text
    assert "Revision Progression:" in owner_minsc.text
    assert 'id="detail-modifications-panel"' in owner_minsc.text
    assert 'id="detail-mod-apply-btn"' in owner_minsc.text
    assert "Save &amp; Queue for Arena (In Place)" in owner_minsc.text
    assert 'id="detail-adapt-btn"' not in owner_minsc.text

    # Non-owner view (PATRON_KEY_2 signed in) -> Adapt button, no modifications panel
    _login_session(client, PATRON_KEY_2)
    other_std = client.get(f"/decks/{std_slug}")
    assert other_std.status_code == 200
    _assert_csp_clean(other_std)
    assert 'id="detail-legality-pill"' in other_std.text
    assert 'id="detail-adapt-btn"' in other_std.text
    assert "Adapt to My Collection (0 WC)" in other_std.text
    assert 'id="detail-adapt-result"' in other_std.text
    assert 'id="detail-modifications-panel"' not in other_std.text


def test_banned_commander_pill_rendered_on_detail_page(site) -> None:
    client, _db, _app = site
    _minsc_id, minsc_slug, _std_id, _std_slug = _seed_banned_and_legal_decks(client)
    _login_session(client, PATRON_KEY)

    detail = client.get(f"/decks/{minsc_slug}")
    assert detail.status_code == 200
    _assert_csp_clean(detail)
    assert "legality-pill bad" in detail.text
    assert "Banned Commander" in detail.text


def test_static_assets_serve_200_and_js_css_invariants(site) -> None:
    client, _db, _app = site
    js_resp = client.get("/static/js/profile.js")
    css_resp = client.get("/static/css/profile.css")
    assert js_resp.status_code == 200
    assert css_resp.status_code == 200

    js_text = js_resp.text
    css_text = css_resp.text

    assert "innerHTML" not in js_text
    assert "About\\nName " in js_text
    assert "/modifications/apply" in js_text
    assert "/v1/decks/brew" in js_text
    assert "/adapt" in js_text
    assert 'initialHash === "discover"' in js_text

    for selector in (
        ".banlist-banner",
        ".legality-pill.good",
        ".legality-pill.bad",
        ".legality-pill.warn",
        ".form-dots",
        ".form-dot.win",
        ".form-dot.loss",
        ".mod-card",
        ".builder-mode-pills",
        ".brew-finish-bar",
        ".deck-filter-bar",
        ".row-menu-pop",
    ):
        assert selector in css_text

    # Optional Node syntax check if node is installed on the host
    node_bin = shutil.which("node")
    if node_bin:
        check = subprocess.run(
            [node_bin, "--check", str(WEBSITE_DIR / "static" / "js" / "profile.js")],
            capture_output=True,
            text=True,
            check=False,
        )
        assert check.returncode == 0, check.stderr

    # Docker isolation: zero imports of arenamcp under website/
    for py_file in WEBSITE_DIR.rglob("*.py"):
        src = py_file.read_text(encoding="utf-8")
        assert not re.search(r"\b(?:from|import)\s+arenamcp\b", src), str(py_file)
