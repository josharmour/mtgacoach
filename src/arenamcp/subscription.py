"""Subscription validation for mtgacoach.com online backend.

Checks license keys against the mtgacoach.com API, caches results
locally, and retrieves service messages for subscribers.
"""

import json
import logging
import time
import urllib.error
import urllib.request
from pathlib import Path

from .client_metadata import get_client_headers

logger = logging.getLogger(__name__)

# API base URL for subscription validation
API_BASE = "https://api.mtgacoach.com"

# Website base URL (trial provisioning, signup)
WEBSITE_BASE = "https://mtgacoach.com"

# Subscription check + service messages are served by the website app. api.mtgacoach.com is the
# LiteLLM gateway itself and 404s these routes, which left every status "unknown".
SUBSCRIPTION_BASE = WEBSITE_BASE

# Subscription page URL (opened in browser when user needs to subscribe)
SUBSCRIBE_URL = "https://mtgacoach.com/subscribe"

# Cache TTL: how long a subscription check result is trusted (24 hours)
CACHE_TTL_SECONDS = 86400

# Settings directory (shared with settings.py)
_SETTINGS_DIR = Path.home() / ".arenamcp"
_SUB_CACHE_FILE = _SETTINGS_DIR / "subscription_cache.json"


class SubscriptionStatus:
    """Result of a subscription check."""

    ACTIVE = "active"
    TRIAL = "trial"
    EXPIRED = "expired"
    INVALID = "invalid"
    CONCURRENT_USE = "concurrent_use_blocked"
    UNKNOWN = "unknown"  # Could not reach server

    def __init__(
        self,
        status: str = "unknown",
        message: str = "",
        expires_at: str | float | None = None,
        messages: list[dict] | None = None,
        kind: str = "",
        name: str = "",
        tier_slug: str = "",
        max_seats: int = 1,
        seat_number: int = 1,
        expected_arena_account: str = "",
    ):
        self.status = status
        self.message = message
        self.expires_at = expires_at
        self.messages = messages or []
        self.kind = kind  # "subscriber" | "trial" | "" (older servers)
        self.name = name
        self.tier_slug = tier_slug
        self.max_seats = max(1, int(max_seats or 1))
        self.seat_number = max(1, int(seat_number or 1))
        self.expected_arena_account = str(expected_arena_account or "").strip()

    @property
    def is_valid(self) -> bool:
        return self.status in (self.ACTIVE, self.TRIAL)

    @property
    def needs_subscription(self) -> bool:
        return self.status in (self.EXPIRED, self.INVALID)

    def __repr__(self) -> str:
        return f"SubscriptionStatus(status={self.status!r}, message={self.message!r})"


def _sync_server_expected_arena_account(account_name: str, license_key: str) -> None:
    """Push or clear the server-assigned Arena account lock for *license_key*."""
    try:
        from arenamcp.log_utils import set_server_expected_arena_account

        set_server_expected_arena_account(account_name, license_key=license_key)
    except Exception:
        pass


def check_subscription(license_key: str, force: bool = False) -> SubscriptionStatus:
    """Validate a license key against the mtgacoach.com API.

    Results are cached locally for CACHE_TTL_SECONDS to avoid blocking
    every request. Use force=True to bypass cache.

    Args:
        license_key: The user's license key
        force: If True, bypass the local cache

    Returns:
        SubscriptionStatus with validation result
    """
    if not license_key:
        return SubscriptionStatus(
            status=SubscriptionStatus.INVALID,
            message="No license key configured. Visit mtgacoach.com/subscribe to get one.",
        )

    # Check cache first (unless forced)
    if not force:
        cached = _load_cache(license_key)
        if cached:
            _sync_server_expected_arena_account(cached.expected_arena_account, license_key)
            return cached

    # Call the API
    try:
        payload = json.dumps({"license_key": license_key}).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {license_key}",
        }
        headers.update(get_client_headers())
        req = urllib.request.Request(
            f"{SUBSCRIPTION_BASE}/v1/subscription/check",
            data=payload,
            headers=headers,
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read())

        result = SubscriptionStatus(
            status=data.get("status", SubscriptionStatus.UNKNOWN),
            message=data.get("message", ""),
            expires_at=data.get("expires_at"),
            messages=data.get("messages", []),
            kind=data.get("kind", ""),
            name=data.get("name", ""),
            tier_slug=data.get("tier_slug", ""),
            max_seats=data.get("max_seats", 1),
            seat_number=data.get("seat_number", 1),
            expected_arena_account=data.get("expected_arena_account", ""),
        )
        _sync_server_expected_arena_account(result.expected_arena_account, license_key)
        _save_cache(license_key, result)
        return result

    except urllib.error.HTTPError as e:
        try:
            data = json.loads(e.read() or b"{}")
        except Exception:
            data = {}
        if e.code == 401:
            result = SubscriptionStatus(
                status=SubscriptionStatus.INVALID,
                message="Invalid license key.",
            )
            _sync_server_expected_arena_account("", license_key)
        elif e.code == 402:
            result = SubscriptionStatus(
                status=SubscriptionStatus.EXPIRED,
                message=data.get("message") or "Subscription expired. Renew at mtgacoach.com/subscribe",
                expires_at=data.get("expires_at"),
                kind=data.get("kind", ""),
            )
            _sync_server_expected_arena_account("", license_key)
        elif e.code == 409:
            return SubscriptionStatus(
                status=SubscriptionStatus.CONCURRENT_USE,
                message=data.get("message") or "This subscription is currently active from another location.",
                kind=data.get("kind", "") or "subscriber",
                name=data.get("name", ""),
                tier_slug=data.get("tier_slug", ""),
                max_seats=data.get("max_seats", 1),
                seat_number=data.get("seat_number", 1),
            )
        else:
            result = SubscriptionStatus(
                status=SubscriptionStatus.UNKNOWN,
                message=f"Server error ({e.code}). Online mode unavailable.",
            )
        _save_cache(license_key, result)
        return result

    except Exception as e:
        logger.warning(f"Subscription check failed: {e}")
        # On network failure, allow cached result even if expired
        cached = _load_cache(license_key, ignore_ttl=True)
        if cached and cached.is_valid:
            logger.info("Using expired subscription cache (server unreachable)")
            _sync_server_expected_arena_account(cached.expected_arena_account, license_key)
            return cached
        return SubscriptionStatus(
            status=SubscriptionStatus.UNKNOWN,
            message="Could not reach mtgacoach.com. Check your internet connection.",
        )


def get_service_messages(license_key: str) -> list[dict]:
    """Fetch unread service messages for a subscriber.

    Messages are returned as part of the subscription check response.
    Each message has: id, title, body, created_at, priority.
    """
    if not license_key:
        return []

    try:
        headers = {
            "Authorization": f"Bearer {license_key}",
        }
        headers.update(get_client_headers())
        req = urllib.request.Request(
            f"{SUBSCRIPTION_BASE}/v1/subscription/messages",
            headers=headers,
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read())
        return data.get("messages", [])
    except Exception as e:
        logger.debug(f"Could not fetch service messages: {e}")
        return []


def open_subscribe_page() -> None:
    """Open the subscription page in the default browser."""
    import webbrowser

    webbrowser.open(SUBSCRIBE_URL)


def _to_epoch(value) -> float | None:
    """expires_at arrives as epoch seconds (subscription check) or ISO8601 (trial provisioning)."""
    if value in (None, ""):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        pass
    try:
        from datetime import datetime, timezone

        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).timestamp()
    except ValueError:
        return None


def _remaining(seconds: float) -> str:
    days, rest = divmod(int(seconds), 86400)
    hours, rest = divmod(rest, 3600)
    if days:
        return f"{days}d {hours}h left"
    if hours:
        return f"{hours}h {rest // 60}m left"
    return f"{max(rest // 60, 1)}m left"


def describe_access(
    license_key: str,
    status: SubscriptionStatus | None,
    trial_expires_at=None,
    now: float | None = None,
) -> tuple[str, str, str, bool]:
    """Badge for the user's access level: (text, tone, tooltip, needs_subscription).

    tone is a theme tone name ("good", "warn", "bad", "muted"). Trial countdowns come from the
    server's expires_at when known, else the expiry saved when the trial key was provisioned.
    """
    now = time.time() if now is None else now
    if not license_key:
        return "No key", "warn", "No license key yet — open Setup & Repair to start a free trial.", True
    st = status.status if status else SubscriptionStatus.UNKNOWN
    kind = status.kind if status else ""
    is_trial = kind == "trial" or st == SubscriptionStatus.TRIAL or (not kind and bool(trial_expires_at))
    expires = _to_epoch(status.expires_at if status and status.expires_at else None) or _to_epoch(
        trial_expires_at
    )

    if st == SubscriptionStatus.CONCURRENT_USE:
        return (
            "Active elsewhere",
            "bad",
            status.message or "This subscription is currently active from another location.",
            False,
        )
    if is_trial:
        if st in (SubscriptionStatus.EXPIRED, SubscriptionStatus.INVALID) or (expires and expires <= now):
            return (
                "Trial expired — Subscribe",
                "bad",
                f"Your 7-day free trial has expired. Subscribe at {SUBSCRIBE_URL} and paste your key in Setup & Repair.",
                True,
            )
        if expires:
            tone = "warn" if expires - now < 86400 else "good"
            return (
                f"Trial · {_remaining(expires - now)}",
                tone,
                f"Free trial — ends {time.strftime('%b %d %H:%M', time.localtime(expires))}. "
                f"Click to subscribe on Patreon.",
                False,
            )
        return "Trial", "good", "Free trial. Click to subscribe on Patreon.", False
    if st == SubscriptionStatus.ACTIVE:
        who = f" — {status.name}" if status and status.name else ""
        return "★ Subscriber", "good", f"mtgacoach subscriber{who}. Thank you!", False
    if st == SubscriptionStatus.EXPIRED:
        return "Subscription expired", "bad", status.message or f"Renew at {SUBSCRIBE_URL}", True
    if st == SubscriptionStatus.INVALID:
        return "Key invalid", "bad", "This license key isn't recognised. Fix it in Setup & Repair.", True
    return (
        "Status unknown",
        "muted",
        (
            status.message
            if status and status.message
            else "Couldn't reach mtgacoach.com to check your subscription."
        ),
        False,
    )


def _load_cache(license_key: str, ignore_ttl: bool = False) -> SubscriptionStatus | None:
    """Load cached subscription status if still valid."""
    if not _SUB_CACHE_FILE.exists():
        return None
    try:
        with open(_SUB_CACHE_FILE) as f:
            data = json.load(f)
        if data.get("license_key") != license_key:
            return None
        if not ignore_ttl:
            cached_at = data.get("checked_at", 0)
            if time.time() - cached_at > CACHE_TTL_SECONDS:
                return None
        return SubscriptionStatus(
            status=data.get("status", SubscriptionStatus.UNKNOWN),
            message=data.get("message", ""),
            expires_at=data.get("expires_at"),
            kind=data.get("kind", ""),
            name=data.get("name", ""),
            tier_slug=data.get("tier_slug", ""),
            max_seats=data.get("max_seats", 1),
            seat_number=data.get("seat_number", 1),
            expected_arena_account=data.get("expected_arena_account", ""),
        )
    except Exception:
        return None


def _save_cache(license_key: str, result: SubscriptionStatus) -> None:
    """Cache subscription check result to disk."""
    try:
        _SETTINGS_DIR.mkdir(parents=True, exist_ok=True)
        data = {
            "license_key": license_key,
            "status": result.status,
            "message": result.message,
            "expires_at": result.expires_at,
            "kind": result.kind,
            "name": result.name,
            "tier_slug": result.tier_slug,
            "max_seats": result.max_seats,
            "seat_number": result.seat_number,
            "expected_arena_account": result.expected_arena_account,
            "checked_at": time.time(),
        }
        with open(_SUB_CACHE_FILE, "w") as f:
            json.dump(data, f, indent=2)
    except Exception as e:
        logger.debug(f"Could not cache subscription status: {e}")


def send_session_heartbeat(license_key: str) -> dict:
    """Send a lightweight session lease heartbeat to mtgacoach.com. Never raises."""
    key = str(license_key or "").strip()
    if not key:
        return {"ok": True, "status": "no_key"}
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {key}",
    }
    headers.update(get_client_headers())
    try:
        from arenamcp.cloud_sync import _current_arena_account_hash

        acct_hash = _current_arena_account_hash()
        if acct_hash:
            headers["X-Arena-Account-Id"] = acct_hash
    except Exception:
        pass
    req = urllib.request.Request(
        f"{SUBSCRIPTION_BASE}/v1/session/heartbeat",
        data=b"{}",
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            return json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            body = json.loads(e.read() or b"{}")
        except Exception:
            body = {}
        if e.code == 409:
            return {
                "ok": False,
                "status": SubscriptionStatus.CONCURRENT_USE,
                "message": body.get("message")
                or "This subscription is currently active from another location.",
            }
        return {"ok": True, "status": f"http_{e.code}"}
    except Exception as exc:
        logger.debug(f"Session heartbeat skipped: {exc}")
        return {"ok": True, "status": "unreachable"}


# ── Free trial provisioning ──────────────────────────────────────────────
#
# First-run doctrine: the app must work with NO key. The client asks the
# website for a 7-day trial key tied to a stable machine hash; when the
# trial lapses the gateway rejects the key and the repair surface points
# the user at Patreon. Server side: website/app.py POST /api/trial.


def get_machine_id() -> str:
    """Stable, anonymous machine hash for trial bookkeeping.

    sha256 of the primary MAC + hostname — not reversible, not hardware
    serial, stable across launches. Spoofable, which is acceptable: trial
    keys carry a hard budget cap on the gateway side.
    """
    import hashlib
    import platform
    import uuid

    raw = f"{uuid.getnode()}:{platform.node()}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def request_trial_code(email: str, timeout: int = 10) -> dict:
    """Ask the website to email a trial verification code for this machine.

    Two-step trial flow, step 1. Server contract (website/app.py):
    POST /api/trial/request-code with machine_id + email + app_version ->
    200 {"status":"code_sent","expires_in":900} | 422 invalid input |
    429 rate limited | 503 email delivery unavailable.

    Returns a dict with:
      status: "code_sent" | "rate_limited" | "offline" | "error"
      expires_in: seconds until the code expires (when code_sent)
      message: human-readable detail for the UI
    """
    from arenamcp import __version__

    body = json.dumps(
        {
            "machine_id": get_machine_id(),
            "email": (email or "").strip(),
            "app_version": __version__,
        }
    ).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    headers.update(get_client_headers())
    req = urllib.request.Request(
        f"{WEBSITE_BASE}/api/trial/request-code", data=body, headers=headers, method="POST"
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read())
        return {
            "status": "code_sent",
            "expires_in": int(data.get("expires_in", 900)),
            "message": "",
        }
    except urllib.error.HTTPError as e:
        detail = _error_detail(e)
        if e.code == 429:
            return {
                "status": "rate_limited",
                "message": detail or "Too many code requests — please wait a few minutes and try again.",
            }
        if e.code == 422:
            return {"status": "error", "message": detail or "That email address doesn't look valid."}
        if e.code == 503:
            return {
                "status": "error",
                "message": detail or "Email delivery is temporarily unavailable — please try again shortly.",
            }
        if e.code == 404:
            # Endpoint not deployed yet — behave like offline, not like a bug.
            return {"status": "offline", "message": "Trial service unavailable."}
        return {"status": "error", "message": f"Verification code request failed (HTTP {e.code})."}
    except Exception as e:
        return {"status": "offline", "message": f"Could not reach {WEBSITE_BASE} ({e})."}


def request_trial_key(email: str, code: str, timeout: int = 10) -> dict:
    """Exchange an emailed verification code for a trial license key.

    Two-step trial flow, step 2 (step 1 is request_trial_code). Server
    contract: POST /api/trial with machine_id + email + code + app_version ->
    200 {"key","expires_at","status":"created"|"existing"} |
    403 {'detail':'trial_expired'} |
    422 {'detail':'email_verification_required'|'invalid_code'} |
    429 rate limited | 503 service unavailable.

    Returns a dict with:
      status: "created" | "existing" | "invalid_code"
              | "email_verification_required" | "trial_expired"
              | "rate_limited" | "offline" | "error"
      key, expires_at: present for created/existing
      message: human-readable detail for the UI
    """
    from arenamcp import __version__

    body = json.dumps(
        {
            "machine_id": get_machine_id(),
            "email": (email or "").strip(),
            "code": (code or "").strip(),
            "app_version": __version__,
        }
    ).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    headers.update(get_client_headers())
    req = urllib.request.Request(f"{WEBSITE_BASE}/api/trial", data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read())
        key = (data.get("key") or "").strip()
        if not key:
            return {"status": "error", "message": "Trial endpoint returned no key."}
        return {
            "status": data.get("status", "created"),
            "key": key,
            "expires_at": data.get("expires_at", ""),
            "message": "",
        }
    except urllib.error.HTTPError as e:
        detail = _error_detail(e)
        if e.code == 403:
            return {
                "status": "trial_expired",
                "message": (f"Your free trial has ended. Subscribe at {SUBSCRIBE_URL} to keep coaching."),
            }
        if e.code == 422:
            status_map = {
                "email_verification_required": ("We need to verify your email first — request a fresh code."),
                "invalid_code": ("That code isn't right or has expired. Request a new one and try again."),
                "trial_recovery_required": (
                    "Use the email address originally verified for this trial, or enter your saved license key. "
                    "If this older trial has no verified email, contact support@mtgacoach.com."
                ),
            }
            if detail in status_map:
                return {"status": detail, "message": status_map[detail]}
            return {"status": "error", "message": detail or f"Trial request failed (HTTP {e.code})."}
        if e.code == 429:
            return {
                "status": "rate_limited",
                "message": detail or "Too many attempts — please wait a few minutes and try again.",
            }
        if e.code == 503:
            return {
                "status": "error",
                "message": detail or "Trial service is temporarily unavailable — please try again shortly.",
            }
        if e.code == 404:
            return {"status": "offline", "message": "Trial service unavailable."}
        return {"status": "error", "message": f"Trial request failed (HTTP {e.code})."}
    except Exception as e:
        return {"status": "offline", "message": f"Could not reach {WEBSITE_BASE} ({e})."}


def _error_detail(e: urllib.error.HTTPError) -> str:
    """Best-effort 'detail' string from an HTTPError JSON body."""
    try:
        return str((json.loads(e.read() or b"{}") or {}).get("detail", "") or "")
    except Exception:
        return ""


def ensure_license_key() -> dict:
    """Report what provisioning action the user must take.

    Trials can no longer be minted silently — they require verifying the
    user's email with a code first (two-step flow). When no license key is
    configured this returns status 'email_required' so the desktop UI can
    walk the user through email + verification code instead of pretending
    everything was taken care of behind their back. Status 'existing_key'
    means a key is already configured (nothing to do). Once a key IS minted
    via request_trial_key(), persist it with save_trial_key().
    """
    from arenamcp.settings import get_settings

    settings = get_settings()
    if (settings.get("license_key") or "").strip():
        return {"status": "existing_key", "message": ""}
    return {
        "status": "email_required",
        "message": (
            f"Starting a free trial now requires verifying your email address "
            f"— or enter an existing key from {SUBSCRIBE_URL}."
        ),
    }


def save_trial_key(key: str, expires_at) -> None:
    """Persist a freshly minted trial key + expiry via the existing settings path."""
    from arenamcp.settings import get_settings

    settings = get_settings()
    settings.set("license_key", key, save=False)
    settings.set("trial_expires_at", expires_at or "", save=True)
    logger.info("Saved trial key (expires %s)", expires_at or "?")
