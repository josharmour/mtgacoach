"""Patreon signup -> LiteLLM virtual keys.

The LiteLLM gateway (api.mtgacoach.com, see gateway/) is the single source of
truth for customer keys. This module makes Patreon membership events mint and
revoke real LiteLLM ``sk-`` keys; the local subscribers table is kept as
email<->key bookkeeping only (its legacy ``mc_`` keys are dead against the
gateway).

Flows:
- ``POST /patreon/webhook``  — pledge created/updated -> mint key (emailed if
  SMTP is configured); pledge deleted/lapsed -> delete key at the gateway.
- ``GET /patreon/callback``  — OAuth "get your license key" page: verifies the
  patron has an active pledge, then shows (minting if needed) their key.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import html
import json
import logging
import os
import re
import secrets
import smtplib
import time
from email.message import EmailMessage
from typing import Any, Optional
from urllib.parse import urlencode

import db
import httpx
from abuse_protection import PATRON_LIMITS, TRIAL_LIMITS
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

logger = logging.getLogger(__name__)

router = APIRouter()

PATREON_CLIENT_ID = os.environ.get("PATREON_CLIENT_ID", "")
PATREON_CAMPAIGN_ID = os.environ.get("PATREON_CAMPAIGN_ID", "1310866")
PATREON_CLIENT_SECRET = os.environ.get("PATREON_CLIENT_SECRET", "")
PATREON_WEBHOOK_SECRET = os.environ.get("PATREON_WEBHOOK_SECRET", "")
PATREON_CREATOR_TOKEN = os.environ.get("PATREON_CREATOR_TOKEN", "")
PATREON_OG_TIER_ID = os.environ.get("PATREON_OG_TIER_ID", "2122333").strip()
PATREON_MULTI_ACCOUNT_TIER_IDS = {
    t.strip() for t in os.environ.get("PATREON_MULTI_ACCOUNT_TIER_IDS", "30213251").split(",") if t.strip()
}
PATREON_MULTI_ACCOUNT_MIN_CENTS = int(os.environ.get("PATREON_MULTI_ACCOUNT_MIN_CENTS", "1900"))
PATREON_MULTI_ACCOUNT_MAX_SEATS = int(os.environ.get("PATREON_MULTI_ACCOUNT_MAX_SEATS", "3"))
_creator_user_id: Optional[str] = None

# LiteLLM gateway admin API. The website container runs on the same NAS as the
# gateway, so the default talks to it directly (no Cloudflare in the path).
LITELLM_URL = os.environ.get("LITELLM_URL", "http://10.0.0.2:8444").rstrip("/")
LITELLM_MASTER_KEY = os.environ.get("LITELLM_MASTER_KEY", "")

# What a patron key is allowed to do — mirrors the manually-migrated keys.
PATRON_KEY_MODELS = ["current-standard"]
PATRON_KEY_BUDGET = float(os.environ.get("MTGACOACH_PATRON_BUDGET", "25"))
PATRON_KEY_BUDGET_DURATION = "30d"

# Free trial keys: same models as patrons, a fraction of the budget, and a
# hard key lifetime enforced by LiteLLM itself via ``duration``.
TRIAL_KEY_DURATION = "7d"
TRIAL_KEY_BUDGET = float(
    os.environ.get(
        "MTGACOACH_TRIAL_BUDGET",
        str(PATRON_KEY_BUDGET * 0.25 if PATRON_KEY_BUDGET > 0 else 5.0),
    )
)

# Optional key-delivery email. Unset SMTP_HOST = skip emailing (the OAuth
# callback page is the primary delivery path either way).
SMTP_HOST = os.environ.get("SMTP_HOST", "")
SMTP_PORT = int(os.environ.get("SMTP_PORT", "587"))
SMTP_USER = os.environ.get("SMTP_USER", "")
SMTP_PASS = os.environ.get("SMTP_PASS", "")
SUPPORT_EMAIL = "support@mtgacoach.com"
SMTP_FROM = os.environ.get("SMTP_FROM") or SUPPORT_EMAIL

_USER_AGENT = "mtgacoach-website/1.0"

_http_client: Optional[httpx.AsyncClient] = None


def _http() -> httpx.AsyncClient:
    global _http_client
    if _http_client is None:
        _http_client = httpx.AsyncClient(timeout=30.0, headers={"User-Agent": _USER_AGENT})
    return _http_client


# ---------------------------------------------------------------------------
# LiteLLM key admin
# ---------------------------------------------------------------------------


def _admin_headers() -> dict[str, str]:
    if not LITELLM_MASTER_KEY:
        raise RuntimeError("LITELLM_MASTER_KEY is not configured")
    return {"Authorization": f"Bearer {LITELLM_MASTER_KEY}"}


async def mint_litellm_key(email: str, name: str, patron_id: str) -> str:
    """Create a scoped LiteLLM virtual key for a patron and return it."""
    payload: dict[str, Any] = {
        "models": PATRON_KEY_MODELS,
        "key_alias": f"patreon-{email}",
        **PATRON_LIMITS,
        "max_budget": PATRON_KEY_BUDGET,
        "budget_duration": PATRON_KEY_BUDGET_DURATION,
        "metadata": {
            "email": email,
            "name": name,
            "patron_id": patron_id,
            "source": "patreon",
        },
    }
    for attempt in (1, 2):
        resp = await _http().post(f"{LITELLM_URL}/key/generate", json=payload, headers=_admin_headers())
        if resp.status_code == 200:
            key = resp.json().get("key", "")
            if not key:
                raise RuntimeError(f"LiteLLM /key/generate returned no key: {resp.text[:200]}")
            logger.info(f"LiteLLM key minted for {email} (alias {payload['key_alias']})")
            return key
        # key_alias must be unique gateway-wide; a stale alias from an earlier
        # key (e.g. re-subscribe after cancel) collides — retry once suffixed.
        if attempt == 1 and resp.status_code == 400:
            payload["key_alias"] = f"patreon-{email}-{secrets.token_hex(3)}"
            continue
        raise RuntimeError(f"LiteLLM /key/generate failed: {resp.status_code} {resp.text[:300]}")
    raise RuntimeError("unreachable")


async def mint_trial_key(machine_id: str, context: Optional[dict[str, str]] = None) -> str:
    """Create a 7-day free-trial LiteLLM key for a machine and return it.

    LiteLLM enforces expiry (``duration``) and spend cap (``max_budget``)
    gateway-side, so a leaked trial key dies on its own. ``context`` (app
    version, install, coarse origin) is stored in the key metadata.
    """
    payload: dict[str, Any] = {
        "models": PATRON_KEY_MODELS,
        "key_alias": f"trial-{machine_id[:12]}",
        **TRIAL_LIMITS,
        "duration": TRIAL_KEY_DURATION,
        "max_budget": TRIAL_KEY_BUDGET,
        "metadata": {
            **(context or {}),
            "trial": True,
            "machine_id": machine_id,
            "source": "trial",
        },
    }
    for attempt in (1, 2):
        resp = await _http().post(f"{LITELLM_URL}/key/generate", json=payload, headers=_admin_headers())
        if resp.status_code == 200:
            key = resp.json().get("key", "")
            if not key:
                raise RuntimeError(f"LiteLLM /key/generate returned no key: {resp.text[:200]}")
            logger.info(f"LiteLLM trial key minted (alias {payload['key_alias']})")
            return key
        # key_alias must be unique gateway-wide; a stale alias from an earlier
        # trial key (e.g. expired but not yet purged) collides — retry once
        # suffixed.
        if attempt == 1 and resp.status_code == 400:
            payload["key_alias"] = f"trial-{machine_id[:12]}-{secrets.token_hex(3)}"
            continue
        raise RuntimeError(f"LiteLLM /key/generate failed: {resp.status_code} {resp.text[:300]}")
    raise RuntimeError("unreachable")


async def delete_litellm_key(key: str) -> bool:
    """Best-effort delete of a gateway key. Returns True if it was deleted."""
    try:
        resp = await _http().post(f"{LITELLM_URL}/key/delete", json={"keys": [key]}, headers=_admin_headers())
        if resp.status_code == 200:
            return True
        if resp.status_code == 404:
            # LiteLLM /key/info also returns archived records. Confirm absence
            # using the live-key list before treating a repeated delete as done.
            check = await _http().get(
                f"{LITELLM_URL}/key/list",
                params={"key_hash": hashlib.sha256(key.encode()).hexdigest()},
                headers=_admin_headers(),
            )
            if check.status_code == 200 and check.json().get("keys") == []:
                return True
        logger.warning(f"LiteLLM /key/delete {key[:12]}...: {resp.status_code} {resp.text[:200]}")
    except Exception as e:
        logger.warning(f"LiteLLM /key/delete {key[:12]}... errored: {e}")
    return False


# ---------------------------------------------------------------------------
# Subscriber bookkeeping (email <-> key)
# ---------------------------------------------------------------------------


def _subscriber_by_email(email: str) -> Optional[dict]:
    with db.get_db() as conn:
        row = conn.execute("SELECT * FROM subscribers WHERE lower(email) = lower(?)", (email,)).fetchone()
    return dict(row) if row else None


def _record_key(
    email: str,
    name: str,
    key: str,
    notes: str,
    *,
    tier_slug: str = "patron",
    max_seats: int = 1,
) -> None:
    """Insert or replace the subscriber row for email with the new key and tier."""
    now = time.time()
    seats = max(1, int(max_seats or 1))
    with db.get_db() as conn:
        existing = conn.execute(
            "SELECT license_key FROM subscribers WHERE lower(email) = lower(?)", (email,)
        ).fetchone()
        if existing:
            conn.execute(
                "UPDATE subscribers SET license_key = ?, status = 'active', "
                "expires_at = NULL, notes = ?, tier_slug = ?, max_seats = ? WHERE lower(email) = lower(?)",
                (key, notes, tier_slug, seats, email),
            )
        else:
            conn.execute(
                "INSERT INTO subscribers (license_key, email, name, status, created_at, expires_at, notes, tier_slug, max_seats) "
                "VALUES (?, ?, ?, 'active', ?, NULL, ?, ?, ?)",
                (key, email, name, now, notes, tier_slug, seats),
            )


async def mint_seat_litellm_key(
    email: str,
    name: str,
    seat_number: int,
    *,
    label: str = "",
) -> str:
    """Create a scoped LiteLLM virtual key for an additional Multi-Account seat."""
    seat_label = (label or f"{name or email} (Seat {seat_number})").strip()[:48]
    base_alias = f"patreon-{email.strip().lower()}-seat{int(seat_number)}"
    alias = base_alias
    for attempt in (1, 2):
        payload: dict[str, Any] = {
            "models": PATRON_KEY_MODELS,
            "key_alias": alias,
            **PATRON_LIMITS,
            "max_budget": PATRON_KEY_BUDGET,
            "budget_duration": PATRON_KEY_BUDGET_DURATION,
            "metadata": {
                "email": email,
                "name": seat_label,
                "seat_number": int(seat_number),
                "source": "patreon-seat",
            },
        }
        resp = await _http().post(f"{LITELLM_URL}/key/generate", json=payload, headers=_admin_headers())
        if resp.status_code == 200:
            key = resp.json().get("key", "")
            if key:
                return key
        logger.warning(f"LiteLLM seat key generate attempt {attempt} failed: {resp.status_code} {resp.text[:200]}")
        if resp.status_code == 400 and attempt == 1:
            # Archived alias collision after revoke + re-mint: retry once with unique suffix.
            alias = f"{base_alias}-{secrets.token_hex(3)}"
            continue
        await asyncio.sleep(1)
    raise RuntimeError(f"Failed to mint LiteLLM seat key for {email} seat {seat_number}")


async def enforce_seat_limit(email: str, max_seats: int) -> int:
    """Revoke and delete gateway keys for any active seat_number > *max_seats*."""
    limit = max(1, int(max_seats or 1))
    revoked = 0
    for seat in db.list_subscriber_seats(email, include_revoked=False):
        if int(seat["seat_number"]) > limit:
            key = str(seat.get("license_key") or "")
            if key.startswith("sk-"):
                if not await delete_litellm_key(key):
                    raise HTTPException(503, "Gateway seat key revocation failed; retry required")
            db.revoke_subscriber_seat(email, int(seat["seat_number"]))
            revoked += 1
            logger.info("Patreon: revoked excess seat %s for %s (max_seats=%s)", seat["seat_number"], email, limit)
    return revoked


def _resolve_tier_from_entitled(
    tier_refs: list[dict[str, Any]],
    included: list[dict[str, Any]],
    pledge_cents: Optional[int] = None,
) -> tuple[str, int]:
    """Map Patreon entitled tier IDs / amounts to ``(tier_slug, max_seats)``."""
    tiers_by_id = {
        str(item.get("id")): (item.get("attributes") or {})
        for item in included or []
        if item.get("type") == "tier" and item.get("id")
    }
    env_multi = os.environ.get("PATREON_MULTI_ACCOUNT_TIER_IDS")
    multi_ids = (
        {t.strip() for t in env_multi.split(",") if t.strip()}
        if env_multi is not None
        else set(PATREON_MULTI_ACCOUNT_TIER_IDS)
    )
    og_id = (os.environ.get("PATREON_OG_TIER_ID", "") or PATREON_OG_TIER_ID).strip()

    saw_og = False
    for ref in tier_refs or []:
        tid = str(ref.get("id") or "").strip()
        if not tid:
            continue
        attrs = tiers_by_id.get(tid) or {}
        title = str(attrs.get("title") or "").strip().lower()
        amt = int(attrs.get("amount_cents") or 0)
        if tid in multi_ids or "multi" in title or amt >= PATREON_MULTI_ACCOUNT_MIN_CENTS:
            return "multi_account", PATREON_MULTI_ACCOUNT_MAX_SEATS
        if (og_id and tid == og_id) or re.search(r"\bog\b", title):
            saw_og = True

    if pledge_cents is not None and int(pledge_cents) >= PATREON_MULTI_ACCOUNT_MIN_CENTS:
        return "multi_account", PATREON_MULTI_ACCOUNT_MAX_SEATS
    if saw_og:
        return "og", 1
    return "patron", 1


def _extract_tier_from_identity(identity: dict[str, Any]) -> tuple[str, int]:
    """Extract ``(tier_slug, max_seats)`` for our campaign from Patreon OAuth ``/identity``."""
    data = identity.get("data") or {}
    refs = data.get("relationships", {}).get("memberships", {}).get("data", [])
    member_ids = {r.get("id") for r in refs if r.get("type") == "member"}
    included = identity.get("included") or []
    for member in included:
        if member.get("type") != "member" or member.get("id") not in member_ids:
            continue
        campaign = member.get("relationships", {}).get("campaign", {}).get("data") or {}
        if campaign.get("type") != "campaign" or campaign.get("id") != PATREON_CAMPAIGN_ID:
            continue
        attrs = member.get("attributes") or {}
        if attrs.get("patron_status") != "active_patron":
            continue
        entitled = (member.get("relationships") or {}).get("currently_entitled_tiers", {}).get("data") or []
        pledge_cents = attrs.get("currently_entitled_amount_cents")
        return _resolve_tier_from_entitled(entitled, included, pledge_cents)
    return "patron", 1


def _check_patron_identity(sub: dict, patron_id: str, *, verified_oauth: bool = False) -> None:
    """Do not let an email change transfer another patron's existing key."""
    match = re.search(r"(?:^|\()patron_id=([^()]+)\)", str(sub.get("notes") or ""))
    if match:
        if match.group(1) != patron_id:
            raise HTTPException(409, "Subscriber identity mismatch; contact support")
    elif sub["license_key"].startswith("sk-"):
        if not verified_oauth:
            raise HTTPException(409, "Subscriber identity requires verified OAuth; contact support")
        # Only the verified-email OAuth flow can bind a historical subscriber.
        with db.get_db() as conn:
            conn.execute(
                "UPDATE subscribers SET notes = COALESCE(notes, '') || ? WHERE license_key = ?",
                (f" (patron_id={patron_id})", sub["license_key"]),
            )


async def ensure_active_key(
    email: str,
    name: str,
    patron_id: str,
    source: str,
    *,
    tier_slug: Optional[str] = "patron",
    max_seats: Optional[int] = 1,
) -> str:
    """Return the patron's working sk- key, minting/replacing and syncing seat limits as needed.

    Passing ``tier_slug=None`` / ``max_seats=None`` (e.g. from minimal webhooks
    that omit tier fields) preserves the existing subscriber's tier and seat
    allowance instead of silently downgrading them.
    """
    sub = _subscriber_by_email(email)
    if sub:
        _check_patron_identity(sub, patron_id, verified_oauth=source.startswith("oauth ("))

    resolved_tier = tier_slug if tier_slug is not None else ((sub.get("tier_slug") if sub else None) or "patron")
    resolved_seats = max(
        1,
        int(max_seats if max_seats is not None else ((sub.get("max_seats") if sub else None) or 1)),
    )

    if sub and sub["status"] == "active" and sub["license_key"].startswith("sk-"):
        if tier_slug is not None or max_seats is not None:
            if sub.get("tier_slug") != resolved_tier or int(sub.get("max_seats") or 1) != resolved_seats:
                db.update_subscriber(sub["license_key"], tier_slug=resolved_tier, max_seats=resolved_seats)
            await enforce_seat_limit(email, resolved_seats)
        return sub["license_key"]

    # Anything else — new patron, legacy mc_ key, or revoked/expired row —
    # gets a fresh gateway key. A revoked row's old sk- key was already
    # deleted at the gateway; delete defensively anyway.
    if sub and sub["license_key"].startswith("sk-"):
        if not await delete_litellm_key(sub["license_key"]):
            raise HTTPException(503, "Gateway key revocation failed; retry required")

    key = await mint_litellm_key(email, name, patron_id)
    _record_key(
        email,
        name,
        key,
        f"Patreon {source} (patron_id={patron_id})",
        tier_slug=resolved_tier,
        max_seats=resolved_seats,
    )
    if tier_slug is not None or max_seats is not None:
        await enforce_seat_limit(email, resolved_seats)
    logger.info(
        f"Patreon: active key ensured for {email} via {source} (tier={resolved_tier}, max_seats={resolved_seats})"
    )
    asyncio.get_running_loop().create_task(_email_key(email, name, key))
    return key


async def revoke_access(email: str, reason: str, patron_id: str) -> None:
    sub = _subscriber_by_email(email)
    if not sub:
        return
    _check_patron_identity(sub, patron_id)
    # Delete any additional multi-account seat keys first.
    for seat in db.list_subscriber_seats(email, include_revoked=False):
        skey = str(seat.get("license_key") or "")
        if skey.startswith("sk-"):
            if not await delete_litellm_key(skey):
                raise HTTPException(503, "Gateway seat key revocation failed; retry required")
        db.revoke_subscriber_seat(email, int(seat["seat_number"]))
    if sub["license_key"].startswith("sk-"):
        if not await delete_litellm_key(sub["license_key"]):
            raise HTTPException(503, "Gateway key revocation failed; retry required")
    db.revoke_subscriber(sub["license_key"])
    logger.info(f"Patreon: revoked {email} ({reason})")


# ---------------------------------------------------------------------------
# Key-delivery email (optional)
# ---------------------------------------------------------------------------


def _send_email_sync(to_addr: str, name: str, key: str) -> None:
    msg = EmailMessage()
    msg["Subject"] = "Your mtgacoach license key"
    msg["From"] = SMTP_FROM
    msg["Reply-To"] = SUPPORT_EMAIL
    msg["To"] = to_addr
    msg.set_content(
        f"Welcome{', ' + name if name else ''}!\n\n"
        f"Your mtgacoach license key:\n\n    {key}\n\n"
        "Enter it in the mtgacoach app under Settings -> License Key.\n"
        "You can always retrieve it again at https://mtgacoach.com/subscribe\n"
        'via "Already a patron? Get your license key".\n\n'
        "Thanks for supporting mtgacoach!\n"
    )
    with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=20) as smtp:
        smtp.starttls()
        if SMTP_USER:
            smtp.login(SMTP_USER, SMTP_PASS)
        smtp.send_message(msg)


async def _email_key(to_addr: str, name: str, key: str) -> None:
    if not SMTP_HOST:
        logger.info(f"SMTP not configured; not emailing key to {to_addr}")
        return
    try:
        await asyncio.to_thread(_send_email_sync, to_addr, name, key)
        logger.info(f"Emailed license key to {to_addr}")
    except Exception as e:
        logger.error(f"Failed to email key to {to_addr}: {e}")


def send_trial_code_email(to_addr: str, code: str, *, product: str = "mtgacoach") -> None:
    """Deliver a trial signup's 6-digit verification code.

    Unlike the fire-and-forget key email this must succeed before the caller
    proceeds, so failures propagate to the endpoint (which answers 503).
    """
    msg = EmailMessage()
    msg["Subject"] = f"Your {product} verification code"
    msg["From"] = SMTP_FROM
    msg["Reply-To"] = SUPPORT_EMAIL
    msg["To"] = to_addr
    msg.set_content(
        f"Your {product} verification code is:\n\n"
        f"    {code}\n\n"
        f"Enter this 6-digit code in the 'Start your free trial' window in the {product} app.\n"
        "Do not paste it into the Subscriber key box — once verified, your free trial\n"
        "activates automatically and no key entry is needed.\n"
        "The code is valid for 15 minutes.\n\n"
        "If you didn't request this, you can ignore this email.\n"
    )
    with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=20) as smtp:
        smtp.starttls()
        if SMTP_USER:
            smtp.login(SMTP_USER, SMTP_PASS)
        smtp.send_message(msg)


def send_trial_expired_email(to_addr: str, *, product: str = "mtgacoach") -> None:
    """Notify a trial user who signed up with an email address that their free trial has expired."""
    msg = EmailMessage()
    msg["Subject"] = f"Your {product} free trial has expired"
    msg["From"] = SMTP_FROM
    msg["Reply-To"] = SUPPORT_EMAIL
    msg["To"] = to_addr
    msg.set_content(
        f"Your 7-day {product} free trial has expired.\n\n"
        "To keep coaching, subscribe on Patreon at:\n\n"
        "    https://mtgacoach.com/subscribe\n\n"
        "Once subscribed, your license key will be emailed to you (or you can "
        'retrieve it at https://mtgacoach.com/subscribe via "Already a patron? '
        'Get your license key") and paste it in the app under Setup & Repair.\n\n'
        f"Thanks for trying {product}!\n"
    )
    with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=20) as smtp:
        smtp.starttls()
        if SMTP_USER:
            smtp.login(SMTP_USER, SMTP_PASS)
        smtp.send_message(msg)


def _now_iso() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


async def maybe_email_expired_trial(trial: dict) -> bool:
    """Send a one-time expiration email if this trial has a verified email and hasn't been notified yet."""
    if not trial or not SMTP_HOST:
        return False
    email = str(trial.get("email") or "").strip().lower()
    machine_id = str(trial.get("machine_id") or "").strip()
    if (
        not email
        or not int(trial.get("email_verified") or 0)
        or not machine_id
        or trial.get("expired_email_sent_at")
    ):
        return False
    # Skip if this email already belongs to an active subscriber.
    sub = _subscriber_by_email(email)
    if sub and sub.get("status") == "active":
        return False
    sent_at = _now_iso()
    if not db.claim_trial_expired_email(machine_id, sent_at):
        return False
    try:
        await asyncio.to_thread(send_trial_expired_email, email)
        logger.info(f"Emailed trial expiration notice to {email} (machine {machine_id[:12]}...)")
        return True
    except Exception as e:
        db.clear_trial_expired_email_claim(machine_id)
        logger.error(f"Failed to email trial expiration notice to {email}: {e}")
        return False


async def sweep_expired_trial_emails() -> int:
    """Find any expired trials with a verified email that haven't been emailed yet and notify them."""
    if not SMTP_HOST:
        return 0
    rows = db.list_expired_trials_needing_email(_now_iso())
    sent = 0
    for row in rows:
        if await maybe_email_expired_trial(row):
            sent += 1
    return sent


# ---------------------------------------------------------------------------
# Webhook
# ---------------------------------------------------------------------------


@router.post("/patreon/webhook")
async def patreon_webhook(request: Request):
    """Handle Patreon webhook events for membership changes."""
    body_bytes = await request.body()

    if not PATREON_WEBHOOK_SECRET:
        logger.error("Patreon webhook secret is not configured")
        raise HTTPException(503, "Webhook is not configured")
    signature = request.headers.get("X-Patreon-Signature", "")
    expected = hmac.new(PATREON_WEBHOOK_SECRET.encode(), body_bytes, hashlib.md5).hexdigest()
    if not hmac.compare_digest(signature, expected):
        logger.warning("Patreon webhook: invalid signature")
        raise HTTPException(403, "Invalid signature")

    event_type = request.headers.get("X-Patreon-Event", "")
    supported_events = {
        "members:create",
        "members:update",
        "members:delete",
        "members:pledge:create",
        "members:pledge:update",
        "members:pledge:delete",
    }
    if event_type not in supported_events:
        return {"ok": True, "ignored": "unsupported event"}
    logger.info("Patreon webhook: %s", event_type)

    try:
        data = json.loads(body_bytes)
        member = data["data"]
        if member.get("type") != "member":
            raise ValueError("Expected a v2 member")
        campaign = member["relationships"]["campaign"]["data"]
        if campaign.get("type") != "campaign" or campaign.get("id") != PATREON_CAMPAIGN_ID:
            raise ValueError("Unexpected campaign")
        attrs = member["attributes"]
        # Included can contain the creator as well as the patron. Never choose
        # a user by array position, or confuse a member ID with a user ID.
        user_ref = member["relationships"]["user"]["data"]
        if user_ref.get("type") != "user" or not user_ref.get("id"):
            raise ValueError("Missing member user relationship")
        patron_id = user_ref["id"]
        user_attrs = next(
            (
                item.get("attributes", {})
                for item in data.get("included", [])
                if item.get("type") == "user" and item.get("id") == patron_id
            ),
            {},
        )
        patron_email = attrs.get("email") or user_attrs.get("email")
        patron_name = attrs.get("full_name") or user_attrs.get("full_name") or ""
        status = attrs.get("patron_status")
        if not isinstance(patron_email, str) or not patron_email.strip():
            raise ValueError("Missing member email; check webhook scopes")
        # Missing fields must not silently revoke a working subscription.
        if "patron_status" not in attrs or status not in (
            "active_patron",
            "declined_patron",
            "former_patron",
            None,
        ):
            raise ValueError("Missing or unknown membership status")
    except (ValueError, KeyError, TypeError, AttributeError, StopIteration):
        logger.warning("Patreon webhook: incomplete or invalid v2 member payload")
        raise HTTPException(400, "Incomplete or invalid v2 member payload")

    # All v2 triggers carry member state. A pledge cancellation can still have
    # paid access remaining: active_patron must win over the event name.
    # Gateway failures propagate as 5xx so Patreon can retry delivery.
    if status == "active_patron":
        rels = member.get("relationships") or {}
        has_tier_info = ("currently_entitled_tiers" in rels) or (
            attrs.get("currently_entitled_amount_cents") is not None
        )
        if has_tier_info:
            entitled = (rels.get("currently_entitled_tiers") or {}).get("data") or []
            tier_slug, max_seats = _resolve_tier_from_entitled(
                entitled,
                data.get("included") or [],
                attrs.get("currently_entitled_amount_cents"),
            )
        else:
            # Minimal webhooks without tier fields must not downgrade Multi-Account patrons.
            tier_slug, max_seats = None, None
        license_key = await ensure_active_key(
            patron_email,
            patron_name,
            patron_id,
            "webhook membership",
            tier_slug=tier_slug,
            max_seats=max_seats,
        )
        discord_uid = _extract_patreon_discord_id(user_attrs)
        if discord_uid:
            import match_bundles

            await sync_patreon_discord_for_owner(
                match_bundles.owner_of(license_key), discord_uid, auth_source="subscriber"
            )
    else:
        await revoke_access(patron_email, "membership inactive", patron_id)

    return {"ok": True}


def _extract_patreon_discord_id(user_attrs: dict[str, Any] | None) -> str:
    """Extract Discord user ID from Patreon v2 ``social_connections``, if linked."""
    if not isinstance(user_attrs, dict):
        return ""
    social = user_attrs.get("social_connections")
    if not isinstance(social, dict):
        return ""
    discord_conn = social.get("discord")
    if not isinstance(discord_conn, dict):
        return ""
    uid = str(discord_conn.get("user_id") or "").strip()
    return uid if uid.isdigit() else ""


async def sync_patreon_discord_for_owner(
    owner: str,
    discord_user_id: str,
    *,
    auth_source: str = "",
) -> str:
    """Resolve *discord_user_id* via our Discord bot and save it on *owner*'s profile.

    Never raises and never alters public ``display_name`` (users opt in explicitly).
    Returns the resolved Discord username (or ``""`` if unavailable).
    """
    uid = str(discord_user_id or "").strip()
    if not owner or not uid:
        return ""
    username = ""
    try:
        import bug_reports

        info = await bug_reports.lookup_discord_user_by_id(uid)
        if info:
            username = str(info.get("username") or "").strip()
    except Exception as exc:
        logger.debug("Discord lookup from Patreon social_connections failed: %s", exc)
    try:
        import profiles

        profiles.record_discord_identity(
            owner,
            discord_user_id=uid,
            discord_handle=username,
            auth_source=auth_source,
        )
    except Exception as exc:
        logger.debug("Saving Patreon Discord identity failed: %s", exc)
    return username


async def backfill_patreon_discord_members() -> dict[str, Any]:
    """Fetch campaign members via PATREON_CREATOR_TOKEN and backfill Discord IDs/handles."""
    token = PATREON_CREATOR_TOKEN or os.environ.get("PATREON_CREATOR_TOKEN", "")
    campaign_id = PATREON_CAMPAIGN_ID or os.environ.get("PATREON_CAMPAIGN_ID", "")
    if not token or not campaign_id:
        return {"ok": False, "error": "PATREON_CREATOR_TOKEN or PATREON_CAMPAIGN_ID not configured"}

    import match_bundles

    url: Optional[str] = (
        f"https://www.patreon.com/api/oauth2/v2/campaigns/{campaign_id}/members"
        "?include=user"
        "&fields%5Bmember%5D=email,full_name,patron_status"
        "&fields%5Buser%5D=email,full_name,social_connections"
        "&page%5Bcount%5D=100"
    )
    pages = 0
    seen_members = 0
    linked_discord = 0
    updated_owners: list[dict[str, str]] = []

    while url and pages < 20:
        pages += 1
        resp = await _http().get(url, headers={"Authorization": f"Bearer {token}"})
        if resp.status_code != 200:
            return {
                "ok": False,
                "error": f"Patreon members API returned HTTP {resp.status_code}: {resp.text[:200]}",
                "pages": pages,
                "updated": len(updated_owners),
            }
        payload = resp.json()
        users_by_id = {
            str(item.get("id")): (item.get("attributes") or {})
            for item in payload.get("included") or []
            if item.get("type") == "user" and item.get("id")
        }
        for member in payload.get("data") or []:
            seen_members += 1
            attrs = member.get("attributes") or {}
            uref = (member.get("relationships") or {}).get("user", {}).get("data") or {}
            uattrs = users_by_id.get(str(uref.get("id") or ""), {})
            discord_uid = _extract_patreon_discord_id(uattrs)
            if not discord_uid:
                continue
            linked_discord += 1
            email = str(attrs.get("email") or uattrs.get("email") or "").strip().lower()
            if not email:
                continue
            sub = _subscriber_by_email(email)
            if not sub or not str(sub.get("license_key") or "").startswith("sk-"):
                continue
            owner = match_bundles.owner_of(sub["license_key"])
            uname = await sync_patreon_discord_for_owner(owner, discord_uid, auth_source="subscriber")
            updated_owners.append({"owner": owner[:8], "name": str(sub.get("name") or ""), "discord": uname or discord_uid})

        url = ((payload.get("links") or {}).get("next") or "").strip() or None

    return {
        "ok": True,
        "pages": pages,
        "seen_members": seen_members,
        "linked_discord": linked_discord,
        "updated": len(updated_owners),
        "details": updated_owners,
    }


# ---------------------------------------------------------------------------
# OAuth callback ("Already a patron? Get your license key")
# ---------------------------------------------------------------------------


def _membership_allows_key(identity: dict) -> tuple[bool, str]:
    """Only a linked, active membership in our own campaign permits recovery."""
    data = identity.get("data") or {}
    if data.get("type") != "user" or not data.get("id"):
        return False, "invalid_identity"
    refs = data.get("relationships", {}).get("memberships", {}).get("data", [])
    member_ids = {r.get("id") for r in refs if r.get("type") == "member"}
    included = identity.get("included") or []
    for member in included:
        if member.get("type") != "member" or member.get("id") not in member_ids:
            continue
        campaign = member.get("relationships", {}).get("campaign", {}).get("data") or {}
        if campaign.get("type") != "campaign" or not campaign.get("id"):
            continue
        matches = bool(PATREON_CAMPAIGN_ID) and campaign["id"] == PATREON_CAMPAIGN_ID
        if matches and member.get("attributes", {}).get("patron_status") == "active_patron":
            return True, "active_patron"
    return False, "no_verified_campaign_membership"


def _is_free_campaign_member(identity: dict) -> bool:
    """True when the OAuth user is a non-paying follower/free member of our campaign."""
    data = identity.get("data") or {}
    if data.get("type") != "user" or not data.get("id") or not PATREON_CAMPAIGN_ID:
        return False
    refs = data.get("relationships", {}).get("memberships", {}).get("data", [])
    member_ids = {r.get("id") for r in refs if r.get("type") == "member"}
    for member in identity.get("included") or []:
        if member.get("type") != "member" or member.get("id") not in member_ids:
            continue
        campaign = member.get("relationships", {}).get("campaign", {}).get("data") or {}
        if campaign.get("type") != "campaign" or campaign.get("id") != PATREON_CAMPAIGN_ID:
            continue
        attrs = member.get("attributes") or {}
        if attrs.get("patron_status") != "active_patron" and (
            attrs.get("is_follower") is True or attrs.get("patron_status") is None
        ):
            return True
    return False


async def _is_campaign_creator(patron_id: str) -> bool:
    """True when the OAuth user is the campaign creator verified by PATREON_CREATOR_TOKEN."""
    global _creator_user_id
    if not patron_id:
        return False
    token = PATREON_CREATOR_TOKEN or os.environ.get("PATREON_CREATOR_TOKEN", "")
    if not token:
        return False
    if not _creator_user_id:
        try:
            resp = await _http().get(
                "https://www.patreon.com/api/oauth2/v2/identity",
                headers={"Authorization": f"Bearer {token}"},
            )
            if resp.status_code == 200:
                cid = str((resp.json().get("data") or {}).get("id") or "").strip()
                if cid:
                    _creator_user_id = cid
        except Exception as exc:
            logger.warning(f"Creator identity lookup failed: {exc}")
            return False
    return bool(_creator_user_id) and hmac.compare_digest(str(patron_id), str(_creator_user_id))


def _safe_next_url(raw: str) -> str:
    val = str(raw or "").strip()
    if (
        not val
        or not val.startswith("/")
        or val.startswith("//")
        or "\\" in val
        or any(ch in val for ch in ("\r", "\n", "\t"))
    ):
        return ""
    return val


@router.get("/patreon/login")
async def patreon_login(request: Request):
    if not PATREON_CLIENT_ID:
        raise HTTPException(503, "Patreon login is not configured")
    state = secrets.token_urlsafe(32)
    next_url = _safe_next_url(request.query_params.get("next") or "")
    response = RedirectResponse(
        "https://www.patreon.com/oauth2/authorize?"
        + urlencode(
            {
                "response_type": "code",
                "client_id": PATREON_CLIENT_ID,
                "redirect_uri": "https://mtgacoach.com/patreon/callback",
                "scope": "identity identity[email] identity.memberships",
                "state": state,
            }
        )
    )
    response.set_cookie(
        "__Host-patreon-state", state, max_age=600, secure=True, httponly=True, samesite="lax", path="/"
    )
    if next_url:
        response.set_cookie(
            "__Host-patreon-next",
            next_url,
            max_age=600,
            secure=True,
            httponly=True,
            samesite="lax",
            path="/",
        )
    response.headers["Cache-Control"] = "no-store"
    return response


_PAGE_STYLE = """
<style>
    body { font-family: "Iowan Old Style", "Palatino Linotype", Palatino, Georgia, serif;
           background: #16130f; color: #e6ddcc; line-height: 1.65;
           display: flex; justify-content: center; align-items: center; min-height: 100vh; margin: 0; }
    .card { border-top: 1px solid #353026; border-bottom: 1px solid #353026;
            padding: 48px 32px; text-align: center; max-width: 520px; }
    h1 { font-weight: 500; font-style: italic; color: #d4a13c; margin: 0 0 12px; }
    h1.err { color: #b3543f; }
    p { color: #97907f; margin: 12px 0; }
    a { color: #d4a13c; }
    .key { font-family: ui-monospace, "SF Mono", Menlo, Consolas, monospace;
           color: #e6ddcc; background: #221e17; border: 1px solid #353026;
           padding: 16px; word-break: break-all; margin: 20px 0; cursor: pointer; font-size: 0.9rem; }
    .key:hover { border-color: #d4a13c; }
    code { font-family: ui-monospace, "SF Mono", Menlo, Consolas, monospace;
           background: #221e17; padding: 1px 6px; font-size: 0.9em; color: #e6ddcc; }
</style>
"""


def _error_page(title: str, message: str, status: int = 400) -> HTMLResponse:
    return HTMLResponse(
        f"<html><head><title>mtgacoach</title>{_PAGE_STYLE}</head><body>"
        f'<div class="card"><h1 class="err">{title}</h1><p>{message}</p></div>'
        "</body></html>",
        status_code=status,
    )


@router.get("/patreon/callback")
async def patreon_callback(request: Request):
    response = await _patreon_callback(request)
    response.delete_cookie("__Host-patreon-state", secure=True, httponly=True, samesite="lax", path="/")
    response.delete_cookie("__Host-patreon-next", secure=True, httponly=True, samesite="lax", path="/")
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


async def _patreon_callback(request: Request):
    """Patron links their Patreon account and gets their license key."""
    state = request.query_params.get("state", "")
    expected = request.cookies.get("__Host-patreon-state", "")
    if not state or not expected or not hmac.compare_digest(state.encode(), expected.encode()):
        return _error_page("Login expired", "Start again from the subscribe page.", status=403)
    code = request.query_params.get("code", "")
    if not code:
        return _error_page("Error", "No authorization code received.")

    try:
        token_resp = await _http().post(
            "https://www.patreon.com/api/oauth2/token",
            data={
                "code": code,
                "grant_type": "authorization_code",
                "client_id": PATREON_CLIENT_ID,
                "client_secret": PATREON_CLIENT_SECRET,
                "redirect_uri": "https://mtgacoach.com/patreon/callback",
            },
        )
        token_resp.raise_for_status()
        access_token = token_resp.json().get("access_token", "")
        if not access_token:
            logger.error("Patreon OAuth returned no access token")
            return _error_page("Error", "Could not authenticate with Patreon.")

        identity_resp = await _http().get(
            "https://www.patreon.com/api/oauth2/v2/identity"
            "?fields%5Buser%5D=email,full_name,is_email_verified,social_connections"
            "&include=memberships.campaign,memberships.currently_entitled_tiers"
            "&fields%5Bcampaign%5D=url"
            "&fields%5Btier%5D=title,amount_cents"
            "&fields%5Bmember%5D=patron_status,is_follower,currently_entitled_amount_cents",
            headers={"Authorization": f"Bearer {access_token}"},
        )
        identity_resp.raise_for_status()
        identity = identity_resp.json()
        user_data = identity.get("data", {}).get("attributes", {})
        patron_email = user_data.get("email", "")
        patron_name = user_data.get("full_name", "")
        patron_id = identity.get("data", {}).get("id", "")
        discord_uid = _extract_patreon_discord_id(user_data)

        if not patron_email or user_data.get("is_email_verified") is not True:
            return _error_page("Error", "Verify your email in Patreon before retrieving your key.")

        allowed, status = _membership_allows_key(identity)
        if not allowed and await _is_campaign_creator(patron_id):
            allowed, status = True, "campaign_creator"
        if not allowed:
            if _is_free_campaign_member(identity):
                import match_bundles
                import profiles
                import state

                free_owner = match_bundles.owner_of(f"patreon-free:{patron_id}")
                if discord_uid:
                    await sync_patreon_discord_for_owner(free_owner, discord_uid, auth_source="patreon_free")
                session_token, _csrf = profiles.create_web_session(free_owner, "patreon_free")
                next_url = _safe_next_url(request.cookies.get("__Host-patreon-next") or "")
                if next_url:
                    resp = RedirectResponse(next_url, status_code=303)
                    profiles._set_session_cookie(resp, request, session_token)
                    return resp

                invite_url = state.get_discord_invite_url()
                discord_line = (
                    f'<p><a href="{html.escape(invite_url)}">Join public Discord channels &rarr;</a> '
                    "(upgrade to a paid tier to unlock Patron-only rooms)</p>"
                    if invite_url
                    else ""
                )
                resp = HTMLResponse(
                    f"<html><head><title>mtgacoach - Free Member</title>{_PAGE_STYLE}</head><body>"
                    '<div class="card">'
                    f"<h1>Welcome, {html.escape(patron_name or 'Member')}!</h1>"
                    "<p>Your free Patreon membership grants access to your <code>mtgacoach.com</code> profile, "
                    "deck builder, public leaderboard, and public Discord channels.</p>"
                    "<p>Paid AI coaching keys and private Patron-only Discord channels require an active "
                    'paid pledge at <a href="https://www.patreon.com/mtgacoach">patreon.com/mtgacoach</a>.</p>'
                    f"{discord_line}"
                    '<p style="margin-top:20px;"><a href="/profile">Open your mtgacoach.com Profile &rarr;</a>'
                    ' &middot; <a href="/leaderboard">View Leaderboard &rarr;</a></p>'
                    "</div></body></html>"
                )
                profiles._set_session_cookie(resp, request, session_token)
                return resp

            logger.info(f"Patreon OAuth: {patron_email} denied (status: {status})")
            return _error_page(
                "No active pledge",
                "We couldn't find an active mtgacoach pledge on this Patreon "
                "account. If you just pledged, wait a minute and retry; otherwise "
                'pledge at <a href="https://www.patreon.com/mtgacoach">patreon.com/mtgacoach</a>.',
                status=403,
            )

        tier_slug, max_seats = (
            ("multi_account", PATREON_MULTI_ACCOUNT_MAX_SEATS)
            if status == "campaign_creator"
            else _extract_tier_from_identity(identity)
        )
        license_key = await ensure_active_key(
            patron_email,
            patron_name,
            patron_id,
            f"oauth ({status})",
            tier_slug=tier_slug,
            max_seats=max_seats,
        )

        session_token = None
        csrf_token = ""
        resolved_discord = ""
        current_display_name = ""
        owner = ""
        try:
            import match_bundles
            import profiles

            owner = match_bundles.owner_of(license_key)
            if discord_uid:
                resolved_discord = await sync_patreon_discord_for_owner(
                    owner, discord_uid, auth_source="subscriber"
                )
            with db.get_db() as conn:
                prof = profiles.ensure_profile(conn, owner, auth_source="subscriber")
                current_display_name = str(prof.get("display_name") or "").strip()
                if not resolved_discord:
                    resolved_discord = str(prof.get("discord_handle") or "").strip()
            session_token, csrf_token = profiles.create_web_session(owner, "subscriber")
        except Exception as session_err:
            logger.debug(f"Web session creation skipped on Patreon callback: {session_err}")

        next_url = _safe_next_url(request.cookies.get("__Host-patreon-next") or "")
        if session_token and next_url:
            resp = RedirectResponse(next_url, status_code=303)
            profiles._set_session_cookie(resp, request, session_token)
            return resp

        copy_js = f"navigator.clipboard.writeText('{license_key}').then(()=>this.textContent='Copied!')"
        opt_in_block = ""
        if session_token and resolved_discord and not current_display_name:
            import profiles as _profiles

            anon = _profiles.anonymous_handle(owner)
            safe_disc = html.escape(resolved_discord)
            safe_anon = html.escape(anon)
            csrf_js = json.dumps(csrf_token)
            opt_in_block = (
                '<div id="lb-optin" style="margin:22px 0;padding:16px;background:#221e17;'
                'border:1px solid #353026;border-radius:6px;">'
                f'<p style="margin:0 0 10px;color:#e6ddcc;">On the public leaderboard you currently appear as '
                f'<code>{safe_anon}</code>.</p>'
                '<button id="use-discord-btn" type="button" style="background:#d4a13c;color:#16130f;'
                'border:none;padding:10px 16px;border-radius:4px;font-weight:600;cursor:pointer;">'
                f'Show @{safe_disc} on the public leaderboard</button>'
                '<p id="lb-optin-msg" style="margin:8px 0 0;font-size:0.85rem;"></p>'
                "<script>"
                "document.getElementById('use-discord-btn').addEventListener('click',async function(){"
                "this.disabled=true;var m=document.getElementById('lb-optin-msg');"
                "try{var r=await fetch('/v1/profile/settings',{method:'PATCH',"
                "headers:{'Content-Type':'application/json','X-CSRF-Token':" + csrf_js + "},"
                "body:JSON.stringify({use_discord_as_display_name:true,leaderboard_opt_in:true})});"
                "var d=await r.json();if(!r.ok)throw new Error(d.detail||'Could not update handle');"
                "this.textContent='Leaderboard updated!';"
                "m.textContent='You now appear as '+d.profile.display_name+' on the leaderboard.';"
                "}catch(e){this.disabled=false;m.textContent=e.message;}"
                "});</script></div>"
            )
        resp = HTMLResponse(
            f"<html><head><title>mtgacoach - Welcome!</title>{_PAGE_STYLE}</head><body>"
            '<div class="card">'
            f"<h1>Welcome, {html.escape(patron_name or 'Patron')}!</h1>"
            "<p>Your license key is:</p>"
            f'<div class="key" onclick="{copy_js}" title="Click to copy">{license_key}</div>'
            "<p>Enter it in the mtgacoach app under <code>Settings &rarr; License Key</code>.</p>"
            f"{opt_in_block}"
            '<p style="margin-top:20px;"><a href="/profile">Open your mtgacoach.com Profile &rarr;</a>'
            ' &middot; <a href="/leaderboard">View Leaderboard &rarr;</a></p>'
            "</div></body></html>"
        )
        if session_token:
            import profiles

            profiles._set_session_cookie(resp, request, session_token)
        return resp

    except Exception as e:
        logger.error(f"Patreon OAuth error: {e}")
        return _error_page("Error", "Something went wrong — please try again.", status=500)
