"""Subscription verification and billing webhooks."""

from __future__ import annotations

import json
import logging
import os
import re
import secrets
import time
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

import httpx
import patreon
import state
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from state import (
    LOG_DIR,
    _extract_client_metadata,
    _extract_license_key,
    _get_db,
    _get_stored_response,
    _record_client_telemetry,
    _reload_providers,
    _require_admin,
    _require_license,
    _resolved_default_model,
    _resolved_provider_configs,
    _response_store,
    _store_response,
    templates,
)

logger = logging.getLogger("website.billing")

router = APIRouter()
router.include_router(patreon.router)

# =========================================================================
#  Subscription endpoints (used by mtgacoach client)
# =========================================================================

@router.post("/v1/subscription/check")
async def check_subscription(request: Request):
    """Check subscription status. Returns status + any pending messages."""
    key = _extract_license_key(request)
    if not key:
        # Also try JSON body
        try:
            body = await request.json()
            key = body.get("license_key", "")
        except Exception:
            pass

    if not key:
        return JSONResponse(status_code=401, content={
            "status": "invalid",
            "message": "No license key provided.",
        })

    sub = _get_db().check_license(key)
    if not sub:
        # Free-trial keys (POST /api/trial) live in the trials table.
        trial = _get_db().get_trial_by_key(key)
        if not trial:
            return JSONResponse(status_code=401, content={
                "status": "invalid",
                "message": "Invalid license key.",
            })
        response = _trial_status(trial)
        event = "check" if response.status_code == 200 else "check_expired"
        if event == "check_expired":
            import sys
            _patreon = sys.modules.get("patreon", patreon)
            await _patreon.maybe_email_expired_trial(trial)
        state._record_trial_event(request, event, trial["machine_id"])
        return response

    _record_client_telemetry(request, sub["license_key"])

    lease_info: dict[str, Any] = {"ok": True, "status": "ok", "event": ""}
    if sub["status"] == "active":
        import abuse_protection

        meta = _extract_client_metadata(request)
        origin = abuse_protection.request_origin(request)
        # Only trust verified tunnel network_hash (never untrusted client_hash fallback).
        net_hash = origin.get("network_hash") or ""
        sub_group = str(sub.get("parent_email") or sub.get("email") or "").strip().lower()
        lease_info = abuse_protection.check_and_record_session_lease(
            _get_db().get_db,
            license_key=sub["license_key"],
            subscription_group=sub_group,
            install_id=meta.get("install_id") or "",
            network_hash=net_hash,
            arena_account_id=str(request.headers.get("x-arena-account-id") or "").strip(),
        )
        if not lease_info.get("ok"):
            return JSONResponse(
                status_code=409,
                content={
                    "status": "concurrent_use_blocked",
                    "kind": "subscriber",
                    "name": sub.get("name") or "",
                    "message": lease_info.get("message") or "Subscription active from another location.",
                    "tier_slug": sub.get("tier_slug") or "patron",
                    "max_seats": int(sub.get("max_seats") or 1),
                    "seat_number": int(sub.get("seat_number") or 1),
                },
            )

    messages = _get_db().get_messages_after(0)  # Client tracks last_seen_message_id

    result = {
        "status": sub["status"],
        "kind": "subscriber",
        "name": sub.get("name") or "",
        "message": lease_info.get("message") or "",
        "expires_at": sub.get("expires_at"),
        "tier_slug": sub.get("tier_slug") or "patron",
        "max_seats": int(sub.get("max_seats") or 1),
        "seat_number": int(sub.get("seat_number") or 1),
        "expected_arena_account": sub.get("expected_arena_account") or "",
        "lease_status": lease_info.get("status") or "ok",
        "messages": [
            {"id": m["id"], "title": m["title"], "body": m["body"],
             "priority": m["priority"], "created_at": m["created_at"]}
            for m in messages
        ],
    }

    if sub["status"] == "expired":
        result["message"] = "Subscription expired. Renew at mtgacoach.com/subscribe"
    elif sub["status"] == "revoked":
        result["message"] = "Subscription revoked."

    status_code = 200 if sub["status"] in ("active", "trial") else 402
    return JSONResponse(status_code=status_code, content=result)


@router.post("/v1/session/heartbeat")
async def session_heartbeat(request: Request):
    """Lightweight anti-sharing lease heartbeat for active Coach desktop instances."""
    key = _extract_license_key(request)
    if not key:
        raise HTTPException(401, "Missing license key")
    sub = _get_db().check_license(key)
    if not sub or sub.get("status") != "active":
        raise HTTPException(402, "License key is not active")

    import abuse_protection

    meta = _extract_client_metadata(request)
    origin = abuse_protection.request_origin(request)
    # Only trust verified tunnel network_hash (never untrusted client_hash fallback).
    net_hash = origin.get("network_hash") or ""
    sub_group = str(sub.get("parent_email") or sub.get("email") or "").strip().lower()
    lease = abuse_protection.check_and_record_session_lease(
        _get_db().get_db,
        license_key=sub["license_key"],
        subscription_group=sub_group,
        install_id=meta.get("install_id") or "",
        network_hash=net_hash,
        arena_account_id=str(request.headers.get("x-arena-account-id") or "").strip(),
    )
    if not lease.get("ok"):
        return JSONResponse(status_code=409, content={"ok": False, "kind": "subscriber", **lease})
    return JSONResponse(
        status_code=200,
        content={
            "ok": True,
            "tier_slug": sub.get("tier_slug") or "patron",
            "max_seats": int(sub.get("max_seats") or 1),
            "seat_number": int(sub.get("seat_number") or 1),
            **lease,
        },
    )


def _trial_status(trial: dict) -> JSONResponse:
    """A trial key's status in the client's contract: kind "trial", epoch
    expires_at, 402 once lapsed (an unreadable expiry counts as lapsed, as in
    POST /api/trial)."""
    try:
        expires = datetime.fromisoformat(str(trial.get("expires_at") or "").replace("Z", "+00:00"))
    except ValueError:
        expires = None
    if expires is not None and expires.tzinfo is None:
        expires = expires.replace(tzinfo=timezone.utc)
    expires_at = expires.timestamp() if expires is not None else None
    if expires is None or expires <= datetime.now(timezone.utc):
        return JSONResponse(status_code=402, content={
            "status": "expired", "kind": "trial", "expires_at": expires_at,
            "message": "Your 7-day trial has ended. Subscribe at mtgacoach.com/subscribe",
        })
    return JSONResponse(status_code=200, content={
        "status": "trial", "kind": "trial", "name": "", "message": "",
        "expires_at": expires_at, "messages": [],
    })


@router.get("/v1/subscription/messages")
async def get_messages(request: Request):
    """Get service messages for a subscriber."""
    key = _extract_license_key(request)
    if not key:
        raise HTTPException(401, "Missing license key")

    sub = _get_db().check_license(key)
    if not sub:
        raise HTTPException(401, "Invalid license key")

    _record_client_telemetry(request, sub["license_key"])

    messages = _get_db().get_messages_after(0)
    return {
        "messages": [
            {"id": m["id"], "title": m["title"], "body": m["body"],
             "priority": m["priority"], "created_at": m["created_at"]}
            for m in messages
        ]
    }


# =========================================================================
#  Web pages (landing, subscribe, admin)
# =========================================================================

@router.get("/", response_class=HTMLResponse)
async def landing_page(request: Request):
    return templates.TemplateResponse(request=request, name="landing.html")


@router.get("/subscribe", response_class=HTMLResponse)
async def subscribe_page(request: Request):
    return templates.TemplateResponse(request=request, name="subscribe.html")


@router.post("/subscribe/request")
async def subscribe_request(request: Request):
    """Block public self-service key issuance.

    Existing subscribers remain valid, but new keys must be created through
    Patreon or the admin dashboard. This prevents anonymous callers from
    minting or recovering active customer license keys.
    """
    body = await request.json()
    email = body.get("email", "").strip()
    if not email:
        raise HTTPException(400, "Email is required")

    logger.warning("Blocked public self-service signup attempt for %s", email)
    raise HTTPException(
        403,
        "Self-service key issuance is disabled. Subscribe via Patreon or contact support.",
    )


