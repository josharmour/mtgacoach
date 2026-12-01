"""mtgacoach.com proxy server — routes AI requests and manages subscriptions."""

from __future__ import annotations

import json
import logging
import logging.handlers
import mimetypes
import os
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any, Optional

import db
import httpx
import patreon
import providers
import state
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import (
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    Response,
    StreamingResponse,
)
from fastapi.staticfiles import StaticFiles
from routers.admin import router as admin_router
from routers.billing import router as billing_router
from routers.proxy import router as proxy_router

logger = state.logger

# The slim container image has no /etc/mime.types, so StaticFiles served the
# landing page's .webp screenshots as application/octet-stream (2026-10-18).
mimetypes.add_type("image/webp", ".webp")

# Re-init state for this app runtime
state.init_app_state()


TRIAL_EXPIRED_EMAIL_SWEEP_SECONDS = 300.0
META_SYNC_CHECK_SECONDS = 6 * 3600.0
DISCORD_FEED_STARTUP_DELAY_SECONDS = 5.0


async def _expired_trial_email_loop() -> None:
    import asyncio
    import sys

    while True:
        try:
            _patreon = sys.modules.get("patreon", patreon)
            await _patreon.sweep_expired_trial_emails()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning(f"Expired trial email sweep failed: {e}")
        await asyncio.sleep(TRIAL_EXPIRED_EMAIL_SWEEP_SECONDS)


async def _meta_sync_loop() -> None:
    import asyncio

    await asyncio.sleep(30.0)
    while True:
        try:
            summary = await meta_sync.maybe_refresh_meta_sources()
            if not summary.get("skipped"):
                logger.info("Scheduled meta deck refresh complete: %s", summary.get("sources"))
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning("Scheduled meta deck refresh failed: %s", e)
        await asyncio.sleep(META_SYNC_CHECK_SECONDS)


async def _discord_feed_loop() -> None:
    import asyncio

    await asyncio.sleep(DISCORD_FEED_STARTUP_DELAY_SECONDS)
    while True:
        try:
            summary = await discord_feed.check_and_post_updates()
            results = summary.get("results") or {}
            if any(v in ("created", "edited", "seeded", "posted", "error") for v in results.values()):
                logger.info("Discord leaderboard feed check: %s", results)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning("Discord leaderboard feed check failed: %s", e)
        await asyncio.sleep(discord_feed.DISCORD_FEED_CHECK_SECONDS)


@asynccontextmanager
async def lifespan(app: FastAPI):
    import asyncio

    state.http_client = httpx.AsyncClient(timeout=120.0)
    logger.info(f"Proxy server started with {len(state.router.providers)} providers")
    sweep_task = asyncio.create_task(_expired_trial_email_loop())
    meta_task = (
        asyncio.create_task(_meta_sync_loop())
        if os.environ.get("META_SYNC_ENABLED", "1").strip() != "0"
        else None
    )
    discord_task = (
        asyncio.create_task(_discord_feed_loop())
        if os.environ.get("DISCORD_FEED_ENABLED", "1").strip() != "0"
        else None
    )
    try:
        yield
    finally:
        sweep_task.cancel()
        if meta_task is not None:
            meta_task.cancel()
        if discord_task is not None:
            discord_task.cancel()
        try:
            await sweep_task
        except asyncio.CancelledError:
            pass
        if meta_task is not None:
            try:
                await meta_task
            except asyncio.CancelledError:
                pass
        if discord_task is not None:
            try:
                await discord_task
            except asyncio.CancelledError:
                pass
        await discord_feed.shutdown()
        await bug_reports.shutdown()
        if state.http_client:
            await state.http_client.aclose()


app = FastAPI(title="mtgacoach.com API", docs_url=None, redoc_url=None, lifespan=lifespan)
app.mount("/static", StaticFiles(directory="static"), name="static")


@app.middleware("http")
async def log_requests(request: Request, call_next):
    """Log every request with timing and subscriber info."""
    start = time.time()
    key = ""
    auth = request.headers.get("Authorization", "")
    if auth.startswith("Bearer "):
        key = auth[7:19] + "..."

    response = await call_next(request)
    elapsed_ms = (time.time() - start) * 1000

    path = request.url.path
    if path in ("/health", "/favicon.ico") or path.startswith("/static"):
        return response

    logger.info(
        f"{request.method} {path} → {response.status_code} "
        f"({elapsed_ms:.0f}ms) "
        f"key={key or 'none'} "
        f"ip={request.client.host if request.client else 'unknown'}"
    )
    return response


@app.get("/", response_class=HTMLResponse)
async def landing_page(request: Request):
    return state.templates.TemplateResponse(request=request, name="landing.html")


@app.get("/downloads/versions")
async def download_versions():
    from download_versions import published_versions

    return JSONResponse(await published_versions(), headers={"Cache-Control": "public, max-age=60"})


@app.get("/health")
async def health():
    return {
        "status": "ok",
        "providers": [
            {"name": p.name, "available": p.available, "models": p.models} for p in state.router.providers
        ],
    }


# Include modular routers
app.include_router(proxy_router)
app.include_router(billing_router)
app.include_router(admin_router)

# ArenaOnAir keeps its match trial separate from Coach subscriptions.
from arenaonair import router as arenaonair_router

app.include_router(arenaonair_router)

# Match-bundle intake ("Share match logs to improve the coach").
import match_bundles

match_bundles.init_db()
app.include_router(match_bundles.router)

# Shared card-facts store and lookup (compiled once, served to every customer).
import card_facts

card_facts.init_db()
app.include_router(card_facts.router)

# Customer profiles, deck sync, wildcard deck builder, and leaderboard.
import profiles

profiles.init_db()
app.include_router(profiles.router)

# Daily tournament & multi-format meta deck sync + archetype classification.
import meta_sync

meta_sync.init_db()
app.include_router(meta_sync.router)

# Automatic Discord announcements for leaderboard Top 3 & highest win-rate deck changes.
import discord_feed

discord_feed.init_db()
app.include_router(discord_feed.router)

# In-app Discord #bug-reports submission, member verification, dedupe & private diagnostics.
import bug_reports

bug_reports.init_db()
app.include_router(bug_reports.router)

# Lightweight turn-by-turn match replays + private bug-report diagnostics.
import replays

replays.init_db()
app.include_router(replays.router)

# Compatibility exports for tests and direct module consumers
config = state.config
router = state.router
templates = state.templates
http_client = state.http_client
_response_store = state._response_store
_require_license = state._require_license
_require_admin = state._require_admin
_resolved_provider_configs = state._resolved_provider_configs
_resolved_default_model = state._resolved_default_model
_reload_providers = state._reload_providers
_extract_license_key = state._extract_license_key
_extract_client_metadata = state._extract_client_metadata
_record_client_telemetry = state._record_client_telemetry

if __name__ == "__main__":
    import uvicorn

    host = state.config.get("server", {}).get("host", "0.0.0.0")
    port = state.config.get("server", {}).get("port", 8443)
    uvicorn.run(app, host=host, port=port)
