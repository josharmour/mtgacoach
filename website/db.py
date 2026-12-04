"""SQLite database for subscriber management."""

import hmac
import secrets
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

DB_PATH = Path("./data/mtgacoach.db")


def _ensure_db():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)


@contextmanager
def get_db():
    _ensure_db()
    conn = sqlite3.connect(str(DB_PATH), timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db():
    """Create tables if they don't exist."""
    with get_db() as conn:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS subscribers (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                license_key TEXT UNIQUE NOT NULL,
                email TEXT,
                name TEXT,
                status TEXT NOT NULL DEFAULT 'active',
                created_at REAL NOT NULL,
                expires_at REAL,
                notes TEXT,
                assigned_model TEXT
            );

            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                body TEXT NOT NULL,
                priority TEXT DEFAULT 'normal',
                target TEXT DEFAULT 'all',
                created_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS usage_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                license_key TEXT NOT NULL,
                model TEXT,
                prompt_tokens INTEGER DEFAULT 0,
                completion_tokens INTEGER DEFAULT 0,
                provider TEXT,
                timestamp REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS client_installs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                license_key TEXT NOT NULL,
                install_id TEXT NOT NULL,
                client_version TEXT,
                frontend TEXT,
                user_agent TEXT,
                first_seen REAL NOT NULL,
                last_seen REAL NOT NULL,
                last_ip TEXT,
                UNIQUE(license_key, install_id)
            );

            CREATE TABLE IF NOT EXISTS proxy_config (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at REAL NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_subscribers_key ON subscribers(license_key);
        """)

        # Idempotent migration for subscriber tier/seat columns on existing DBs.
        cols = [r[1] for r in conn.execute("PRAGMA table_info(subscribers)").fetchall()]
        if "assigned_model" not in cols:
            conn.execute("ALTER TABLE subscribers ADD COLUMN assigned_model TEXT")
        if "tier_slug" not in cols:
            conn.execute("ALTER TABLE subscribers ADD COLUMN tier_slug TEXT NOT NULL DEFAULT 'patron'")
        if "max_seats" not in cols:
            conn.execute("ALTER TABLE subscribers ADD COLUMN max_seats INTEGER NOT NULL DEFAULT 1")

        conn.executescript("""
            CREATE TABLE IF NOT EXISTS subscriber_seats (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                subscriber_email TEXT NOT NULL,
                seat_number INTEGER NOT NULL,
                label TEXT NOT NULL DEFAULT '',
                license_key TEXT UNIQUE NOT NULL,
                expected_arena_account TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'active',
                created_at REAL NOT NULL,
                revoked_at REAL,
                UNIQUE(subscriber_email, seat_number)
            );
            CREATE INDEX IF NOT EXISTS idx_subscriber_seats_email ON subscriber_seats(subscriber_email);
            CREATE INDEX IF NOT EXISTS idx_subscriber_seats_key ON subscriber_seats(license_key);

            CREATE TABLE IF NOT EXISTS session_leases (
                license_key TEXT PRIMARY KEY,
                subscription_group TEXT NOT NULL,
                install_id TEXT NOT NULL,
                network_hash TEXT NOT NULL,
                arena_account_id TEXT NOT NULL DEFAULT '',
                last_seen REAL NOT NULL,
                created_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_session_leases_group ON session_leases(subscription_group, last_seen);

            CREATE TABLE IF NOT EXISTS session_lease_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created REAL NOT NULL,
                event TEXT NOT NULL,
                subscription_group TEXT NOT NULL,
                license_key_prefix TEXT NOT NULL DEFAULT '',
                install_id TEXT NOT NULL DEFAULT '',
                network_hash TEXT NOT NULL DEFAULT '',
                detail TEXT NOT NULL DEFAULT ''
            );
            CREATE INDEX IF NOT EXISTS idx_session_lease_events_created ON session_lease_events(created);
        """)

        conn.executescript("""
            CREATE INDEX IF NOT EXISTS idx_usage_key ON usage_log(license_key);
            CREATE INDEX IF NOT EXISTS idx_usage_ts ON usage_log(timestamp);

            CREATE TABLE IF NOT EXISTS trials (
                machine_id TEXT PRIMARY KEY,
                litellm_key TEXT,
                created_at TEXT,
                expires_at TEXT
            );

            CREATE TABLE IF NOT EXISTS trial_email_codes (
                machine_id TEXT PRIMARY KEY,
                email TEXT,
                code_hash TEXT,
                created_at TEXT,
                expires_at TEXT,
                attempts INTEGER DEFAULT 0
            );

            CREATE TABLE IF NOT EXISTS trial_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created REAL NOT NULL,
                event TEXT NOT NULL,
                machine_id TEXT NOT NULL DEFAULT '',
                network_hash TEXT NOT NULL DEFAULT '',
                client_hash TEXT NOT NULL DEFAULT '',
                peer TEXT NOT NULL DEFAULT '',
                country TEXT NOT NULL DEFAULT '',
                app_version TEXT NOT NULL DEFAULT '',
                install_id TEXT NOT NULL DEFAULT '',
                frontend TEXT NOT NULL DEFAULT '',
                user_agent TEXT NOT NULL DEFAULT ''
            );

            CREATE INDEX IF NOT EXISTS idx_trial_events_created ON trial_events(created);
            CREATE INDEX IF NOT EXISTS idx_trial_events_machine ON trial_events(machine_id, created);
            CREATE INDEX IF NOT EXISTS idx_client_installs_key ON client_installs(license_key);
            CREATE INDEX IF NOT EXISTS idx_client_installs_last_seen ON client_installs(last_seen);
        """)

        # Idempotent migration for the verified-email columns on trials tables
        # created before email verification became part of signup.
        trial_cols = [r[1] for r in conn.execute("PRAGMA table_info(trials)").fetchall()]
        if trial_cols and "email" not in trial_cols:
            conn.execute("ALTER TABLE trials ADD COLUMN email TEXT")
        if trial_cols and "email_verified" not in trial_cols:
            conn.execute("ALTER TABLE trials ADD COLUMN email_verified INTEGER DEFAULT 0")
        # Historical email_verified values could come from unauthenticated
        # backfill. Never promote them to recovery credentials automatically.
        if trial_cols and "recovery_email_verified" not in trial_cols:
            conn.execute("ALTER TABLE trials ADD COLUMN recovery_email_verified INTEGER DEFAULT 0")
        if trial_cols and "expired_email_sent_at" not in trial_cols:
            conn.execute("ALTER TABLE trials ADD COLUMN expired_email_sent_at TEXT")


# --- Proxy config (provider overrides + default_model) ---

def get_config_value(key: str) -> Optional[str]:
    """Read a proxy_config entry. Returns None if absent."""
    with get_db() as conn:
        row = conn.execute(
            "SELECT value FROM proxy_config WHERE key = ?", (key,)
        ).fetchone()
    return row["value"] if row else None


def set_config_value(key: str, value: str) -> None:
    """Upsert a proxy_config entry."""
    with get_db() as conn:
        conn.execute(
            "INSERT INTO proxy_config (key, value, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value, "
            "updated_at = excluded.updated_at",
            (key, value, time.time()),
        )


def generate_license_key() -> str:
    """Generate a new license key."""
    return f"mc_{secrets.token_urlsafe(32)}"


def create_subscriber(
    email: str = "",
    name: str = "",
    days: int = 30,
    notes: str = "",
) -> dict:
    """Create a new subscriber with a license key."""
    key = generate_license_key()
    now = time.time()
    expires = now + (days * 86400) if days > 0 else None

    with get_db() as conn:
        conn.execute(
            "INSERT INTO subscribers (license_key, email, name, status, created_at, expires_at, notes) "
            "VALUES (?, ?, ?, 'active', ?, ?, ?)",
            (key, email, name, now, expires, notes),
        )
    return {"license_key": key, "email": email, "expires_at": expires}


def check_license(key: str) -> Optional[dict]:
    """Check a primary subscriber or multi-account seat license key."""
    with get_db() as conn:
        row = conn.execute(
            "SELECT * FROM subscribers WHERE license_key = ?", (key,)
        ).fetchone()
        seat_row = None
        if not row:
            seat_row = conn.execute(
                """
                SELECT s.id AS seat_id, s.subscriber_email, s.seat_number, s.label AS seat_label,
                       s.license_key AS seat_license_key, s.expected_arena_account,
                       s.status AS seat_status, s.created_at AS seat_created_at,
                       p.email, p.name, p.status AS parent_status, p.expires_at,
                       p.notes, p.assigned_model, p.tier_slug, p.max_seats,
                       p.license_key AS parent_license_key
                FROM subscriber_seats s
                JOIN subscribers p ON lower(p.email) = lower(s.subscriber_email)
                WHERE s.license_key = ?
                """,
                (key,),
            ).fetchone()

    if not row and not seat_row:
        return None

    if seat_row is not None:
        sd = dict(seat_row)
        parent_status = sd["parent_status"]
        if parent_status == "active" and sd.get("expires_at") and time.time() > sd["expires_at"]:
            parent_status = "expired"
            with get_db() as conn:
                conn.execute(
                    "UPDATE subscribers SET status = 'expired' WHERE license_key = ?",
                    (sd["parent_license_key"],),
                )
        effective_status = sd["seat_status"] if parent_status == "active" else parent_status
        return {
            "id": sd["seat_id"],
            "license_key": sd["seat_license_key"],
            "email": sd["email"],
            "name": sd["seat_label"] or f"{sd.get('name') or 'Patron'} (Seat {sd['seat_number']})",
            "status": effective_status,
            "created_at": sd["seat_created_at"],
            "expires_at": sd.get("expires_at"),
            "notes": sd.get("notes"),
            "assigned_model": sd.get("assigned_model"),
            "tier_slug": sd.get("tier_slug") or "patron",
            "max_seats": int(sd.get("max_seats") or 1),
            "is_seat": True,
            "seat_number": int(sd["seat_number"]),
            "parent_email": sd["subscriber_email"],
            "parent_license_key": sd["parent_license_key"],
            "expected_arena_account": sd.get("expected_arena_account") or "",
        }

    result = dict(row)
    result.setdefault("tier_slug", "patron")
    result["max_seats"] = int(result.get("max_seats") or 1)
    result["is_seat"] = False
    result["seat_number"] = 1
    result["parent_email"] = result.get("email") or ""
    result["parent_license_key"] = result["license_key"]

    # Check expiration
    if result["status"] == "active" and result.get("expires_at"):
        if time.time() > result["expires_at"]:
            result["status"] = "expired"
            with get_db() as conn:
                conn.execute(
                    "UPDATE subscribers SET status = 'expired' WHERE license_key = ?",
                    (key,),
                )
    return result


def list_subscriber_seats(subscriber_email: str, *, include_revoked: bool = False) -> list[dict]:
    """List additional seat keys belonging to *subscriber_email*."""
    email = str(subscriber_email or "").strip().lower()
    if not email:
        return []
    where = "lower(subscriber_email) = ?" + ("" if include_revoked else " AND status = 'active'")
    with get_db() as conn:
        rows = conn.execute(
            f"SELECT * FROM subscriber_seats WHERE {where} ORDER BY seat_number ASC",
            (email,),
        ).fetchall()
    return [dict(r) for r in rows]


def upsert_subscriber_seat(
    subscriber_email: str,
    seat_number: int,
    license_key: str,
    *,
    label: str = "",
    expected_arena_account: str = "",
) -> dict:
    """Create or replace an active seat key for *subscriber_email* at *seat_number* (>= 2)."""
    email = str(subscriber_email or "").strip().lower()
    now = time.time()
    with get_db() as conn:
        conn.execute(
            """
            INSERT INTO subscriber_seats
                (subscriber_email, seat_number, label, license_key, expected_arena_account, status, created_at, revoked_at)
            VALUES (?, ?, ?, ?, ?, 'active', ?, NULL)
            ON CONFLICT(subscriber_email, seat_number) DO UPDATE SET
                label = excluded.label,
                license_key = excluded.license_key,
                expected_arena_account = excluded.expected_arena_account,
                status = 'active',
                created_at = excluded.created_at,
                revoked_at = NULL
            """,
            (email, int(seat_number), label.strip()[:40], license_key, expected_arena_account.strip()[:40], now),
        )
        row = conn.execute(
            "SELECT * FROM subscriber_seats WHERE lower(subscriber_email) = ? AND seat_number = ?",
            (email, int(seat_number)),
        ).fetchone()
    return dict(row)


def revoke_subscriber_seat(subscriber_email: str, seat_number: int) -> Optional[dict]:
    """Mark a seat revoked, clear its active session lease, and return its row."""
    email = str(subscriber_email or "").strip().lower()
    now = time.time()
    with get_db() as conn:
        row = conn.execute(
            "SELECT * FROM subscriber_seats WHERE lower(subscriber_email) = ? AND seat_number = ? AND status = 'active'",
            (email, int(seat_number)),
        ).fetchone()
        if not row:
            return None
        conn.execute(
            "UPDATE subscriber_seats SET status = 'revoked', revoked_at = ? WHERE id = ?",
            (now, row["id"]),
        )
        conn.execute("DELETE FROM session_leases WHERE license_key = ?", (row["license_key"],))
        return dict(row)


def list_subscribers() -> list[dict]:
    """List all subscribers."""
    with get_db() as conn:
        rows = conn.execute(
            "SELECT * FROM subscribers ORDER BY created_at DESC"
        ).fetchall()
    return [dict(r) for r in rows]


def update_subscriber(key: str, **kwargs) -> bool:
    """Update subscriber fields."""
    allowed = {"email", "name", "status", "expires_at", "notes", "assigned_model", "tier_slug", "max_seats"}
    updates = {k: v for k, v in kwargs.items() if k in allowed}
    if not updates:
        return False

    set_clause = ", ".join(f"{k} = ?" for k in updates)
    values = list(updates.values()) + [key]

    with get_db() as conn:
        cursor = conn.execute(
            f"UPDATE subscribers SET {set_clause} WHERE license_key = ?",
            values,
        )
    return cursor.rowcount > 0


def revoke_subscriber(key: str) -> bool:
    """Revoke a subscriber's license and clear any active session lease."""
    ok = update_subscriber(key, status="revoked")
    if ok:
        with get_db() as conn:
            conn.execute("DELETE FROM session_leases WHERE license_key = ?", (key,))
    return ok


def extend_subscriber(key: str, days: int) -> bool:
    """Extend a subscriber's expiration by N days."""
    sub = check_license(key)
    if not sub:
        return False
    current_exp = sub.get("expires_at") or time.time()
    new_exp = max(current_exp, time.time()) + (days * 86400)
    return update_subscriber(key, expires_at=new_exp, status="active")


def delete_subscriber(key: str) -> bool:
    """Delete a subscriber entirely."""
    with get_db() as conn:
        cursor = conn.execute("DELETE FROM subscribers WHERE license_key = ?", (key,))
    return cursor.rowcount > 0


# --- Free trials (machine_id -> LiteLLM trial key) ---

def get_trial(machine_id: str) -> Optional[dict]:
    """Look up the trial record for a machine. Returns None if absent."""
    with get_db() as conn:
        row = conn.execute(
            "SELECT * FROM trials WHERE machine_id = ?", (machine_id,)
        ).fetchone()
    return dict(row) if row else None


def get_trial_by_key(litellm_key: str) -> Optional[dict]:
    """Look up the trial record that owns a LiteLLM trial key. Returns None if absent."""
    with get_db() as conn:
        row = conn.execute(
            "SELECT * FROM trials WHERE litellm_key = ?", (litellm_key,)
        ).fetchone()
    return dict(row) if row else None


def create_trial(
    machine_id: str,
    litellm_key: str,
    created_at: str,
    expires_at: str,
    email: str = "",
    *,
    recovery_email_verified: bool = False,
) -> None:
    """Record a newly-minted trial key for a machine (one trial per machine, ever)."""
    with get_db() as conn:
        conn.execute(
            "INSERT INTO trials (machine_id, litellm_key, created_at, expires_at, email, email_verified, "
            "recovery_email_verified) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                machine_id, litellm_key, created_at, expires_at, email, 1 if email else 0,
                int(bool(email) and recovery_email_verified),
            ),
        )


def set_trial_email(machine_id: str, email: str) -> None:
    """Attach a verified email to an existing trial row (backfill or mint follow-up)."""
    with get_db() as conn:
        conn.execute(
            "UPDATE trials SET email = ?, email_verified = 1 WHERE machine_id = ?",
            (email, machine_id),
        )


def list_expired_trials_needing_email(now_iso: str) -> list[dict]:
    """Return expired trial rows that have a verified email address and haven't been emailed yet."""
    with get_db() as conn:
        rows = conn.execute(
            "SELECT * FROM trials "
            "WHERE email IS NOT NULL AND trim(email) != '' "
            "AND email_verified = 1 "
            "AND (expired_email_sent_at IS NULL OR expired_email_sent_at = '') "
            "AND expires_at IS NOT NULL AND trim(expires_at) != '' "
            "AND expires_at <= ?",
            (now_iso,),
        ).fetchall()
    return [dict(r) for r in rows]


def claim_trial_expired_email(machine_id: str, sent_at: str) -> bool:
    """Atomically claim the one-time expiration email for a machine_id."""
    with get_db() as conn:
        cursor = conn.execute(
            "UPDATE trials SET expired_email_sent_at = ? "
            "WHERE machine_id = ? "
            "AND email IS NOT NULL AND trim(email) != '' "
            "AND email_verified = 1 "
            "AND (expired_email_sent_at IS NULL OR expired_email_sent_at = '')",
            (sent_at, machine_id),
        )
    return cursor.rowcount > 0


def clear_trial_expired_email_claim(machine_id: str) -> None:
    """Release an expiration-email claim if SMTP delivery failed."""
    with get_db() as conn:
        conn.execute(
            "UPDATE trials SET expired_email_sent_at = NULL WHERE machine_id = ?",
            (machine_id,),
        )


# --- Trial email verification codes (salted-hash only, 15-minute TTL) ---

def save_trial_email_code(
    machine_id: str,
    email: str,
    code_hash: str,
    created_at: str,
    expires_at: str,
) -> None:
    """Store (or overwrite) the pending verification code for a machine."""
    with get_db() as conn:
        conn.execute(
            "INSERT INTO trial_email_codes (machine_id, email, code_hash, created_at, expires_at, attempts) "
            "VALUES (?, ?, ?, ?, ?, 0) "
            "ON CONFLICT(machine_id) DO UPDATE SET "
            "email = excluded.email, code_hash = excluded.code_hash, "
            "created_at = excluded.created_at, expires_at = excluded.expires_at, attempts = 0",
            (machine_id, email, code_hash, created_at, expires_at),
        )


def get_trial_email_code(machine_id: str) -> Optional[dict]:
    """Look up the pending verification code row for a machine. Returns None if absent."""
    with get_db() as conn:
        row = conn.execute(
            "SELECT * FROM trial_email_codes WHERE machine_id = ?", (machine_id,)
        ).fetchone()
    return dict(row) if row else None


def record_failed_code_attempt(machine_id: str) -> None:
    """Count one wrong-code guess against the pending row."""
    with get_db() as conn:
        conn.execute(
            "UPDATE trial_email_codes SET attempts = attempts + 1 WHERE machine_id = ?",
            (machine_id,),
        )


def consume_trial_email_code(machine_id: str) -> None:
    """Delete the pending row once the code verified successfully."""
    with get_db() as conn:
        conn.execute("DELETE FROM trial_email_codes WHERE machine_id = ?", (machine_id,))


def verify_and_consume_trial_email_code(
    machine_id: str, email: str, code_hash: str, now: datetime, max_attempts: int
) -> bool:
    """Serialize verification, guess counting and one-time consumption.

    The write lock prevents concurrent workers from accepting one code twice
    or racing past the failed-attempt limit.
    """
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT * FROM trial_email_codes WHERE machine_id = ?", (machine_id,)
        ).fetchone()
        if not row:
            return False
        try:
            expires = datetime.fromisoformat(str(row["expires_at"]).replace("Z", "+00:00"))
            if expires.tzinfo is None:
                expires = expires.replace(tzinfo=timezone.utc)
        except (TypeError, ValueError):
            expires = now
        valid = (
            expires > now
            and str(row["email"]).lower() == email
            and int(row["attempts"] or 0) < max_attempts
            and hmac.compare_digest(str(row["code_hash"]), code_hash)
        )
        if valid:
            conn.execute("DELETE FROM trial_email_codes WHERE machine_id = ?", (machine_id,))
        else:
            conn.execute(
                "UPDATE trial_email_codes SET attempts = attempts + 1 WHERE machine_id = ?",
                (machine_id,),
            )
        return valid


TRIAL_EVENT_FIELDS = (
    "machine_id", "network_hash", "client_hash", "peer", "country",
    "app_version", "install_id", "frontend", "user_agent",
)


def record_trial_event(event: str, **fields: str) -> None:
    """Append one trial lifecycle event (request, issue, limit, app check-in)."""
    values = [str(fields.get(name) or "") for name in TRIAL_EVENT_FIELDS]
    with get_db() as conn:
        conn.execute(
            f"INSERT INTO trial_events (created, event, {', '.join(TRIAL_EVENT_FIELDS)}) "
            f"VALUES (?, ?, {', '.join('?' * len(TRIAL_EVENT_FIELDS))})",
            (time.time(), event, *values),
        )


def get_trial_event_summary(days: int = 7, recent: int = 200) -> dict:
    """Trial funnel: events per day, callers per network, and the latest events."""
    since = time.time() - (days * 86400)
    with get_db() as conn:
        daily = conn.execute(
            "SELECT date(created, 'unixepoch') AS day, event, COUNT(*) AS events, "
            "COUNT(DISTINCT machine_id) AS machines "
            "FROM trial_events WHERE created > ? GROUP BY day, event ORDER BY day DESC, event",
            (since,),
        ).fetchall()
        networks = conn.execute(
            "SELECT substr(network_hash, 1, 12) AS network, peer, "
            "COUNT(DISTINCT machine_id) AS machines, COUNT(DISTINCT client_hash) AS clients, "
            "SUM(event = 'created') AS created, SUM(event = 'rate_limited') AS rate_limited "
            "FROM trial_events WHERE created > ? GROUP BY network_hash, peer "
            "ORDER BY machines DESC LIMIT 25",
            (since,),
        ).fetchall()
        machines = conn.execute(
            "SELECT substr(machine_id, 1, 12) AS machine, min(created) AS first_seen, "
            "max(created) AS last_seen, SUM(event = 'created') AS created, "
            "SUM(event LIKE 'check%') AS checks, max(app_version) AS app_version, "
            "max(country) AS country "
            "FROM trial_events WHERE created > ? AND machine_id != '' "
            "GROUP BY machine_id ORDER BY last_seen DESC LIMIT ?",
            (since, recent),
        ).fetchall()
        events = conn.execute(
            "SELECT created, event, substr(machine_id, 1, 12) AS machine, "
            "substr(network_hash, 1, 12) AS network, substr(client_hash, 1, 12) AS client, "
            "peer, country, app_version, install_id, frontend "
            "FROM trial_events WHERE created > ? ORDER BY created DESC LIMIT ?",
            (since, recent),
        ).fetchall()
    return {
        "daily": [dict(r) for r in daily],
        "networks": [dict(r) for r in networks],
        "machines": [dict(r) for r in machines],
        "events": [dict(r) for r in events],
    }


# --- Messages ---

def create_message(title: str, body: str, priority: str = "normal", target: str = "all") -> int:
    """Create a service message for subscribers."""
    with get_db() as conn:
        cursor = conn.execute(
            "INSERT INTO messages (title, body, priority, target, created_at) VALUES (?, ?, ?, ?, ?)",
            (title, body, priority, target, time.time()),
        )
    return cursor.lastrowid


def list_messages(limit: int = 50) -> list[dict]:
    """List recent messages."""
    with get_db() as conn:
        rows = conn.execute(
            "SELECT * FROM messages ORDER BY created_at DESC LIMIT ?", (limit,)
        ).fetchall()
    return [dict(r) for r in rows]


def delete_message(msg_id: int) -> bool:
    """Delete a message."""
    with get_db() as conn:
        cursor = conn.execute("DELETE FROM messages WHERE id = ?", (msg_id,))
    return cursor.rowcount > 0


def get_messages_after(after_id: int = 0) -> list[dict]:
    """Get messages created after a given ID."""
    with get_db() as conn:
        rows = conn.execute(
            "SELECT * FROM messages WHERE id > ? ORDER BY id ASC", (after_id,)
        ).fetchall()
    return [dict(r) for r in rows]


# --- Usage tracking ---

def log_usage(license_key: str, model: str, prompt_tokens: int, completion_tokens: int, provider: str):
    """Log API usage for a subscriber."""
    with get_db() as conn:
        conn.execute(
            "INSERT INTO usage_log (license_key, model, prompt_tokens, completion_tokens, provider, timestamp) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (license_key, model, prompt_tokens, completion_tokens, provider, time.time()),
        )


def upsert_client_install(
    license_key: str,
    install_id: str,
    client_version: str = "",
    frontend: str = "",
    user_agent: str = "",
    last_ip: str = "",
):
    """Record or update client install telemetry for a subscriber."""
    install_id = (install_id or "").strip()
    if not install_id:
        return

    now = time.time()
    with get_db() as conn:
        conn.execute(
            """
            INSERT INTO client_installs (
                license_key, install_id, client_version, frontend, user_agent,
                first_seen, last_seen, last_ip
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(license_key, install_id) DO UPDATE SET
                client_version = excluded.client_version,
                frontend = excluded.frontend,
                user_agent = excluded.user_agent,
                last_seen = excluded.last_seen,
                last_ip = excluded.last_ip
            """,
            (
                license_key,
                install_id,
                client_version,
                frontend,
                user_agent,
                now,
                now,
                last_ip,
            ),
        )


def get_client_summary(days: int = 30) -> dict[str, dict]:
    """Return recent install telemetry rolled up by subscriber."""
    since = time.time() - (days * 86400)
    with get_db() as conn:
        rows = conn.execute(
            """
            SELECT license_key, install_id, client_version, frontend, user_agent, first_seen, last_seen, last_ip
            FROM client_installs
            WHERE last_seen > ?
            ORDER BY last_seen DESC
            """,
            (since,),
        ).fetchall()

    summary: dict[str, dict] = {}
    for row in rows:
        item = dict(row)
        license_key = item["license_key"]
        entry = summary.get(license_key)
        if entry is None:
            entry = {
                "installs_30d": 0,
                "frontends_30d": set(),
                "latest_frontend": item.get("frontend") or "",
                "latest_version": item.get("client_version") or "",
                "latest_install_id": item.get("install_id") or "",
                "last_seen_at": item.get("last_seen") or 0,
                "last_seen_ip": item.get("last_ip") or "",
                "latest_user_agent": item.get("user_agent") or "",
            }
            summary[license_key] = entry

        entry["installs_30d"] += 1
        frontend = (item.get("frontend") or "").strip()
        if frontend:
            entry["frontends_30d"].add(frontend)

    for entry in summary.values():
        entry["frontends_30d"] = ", ".join(sorted(entry["frontends_30d"]))
    return summary


def get_usage_summary(license_key: str, days: int = 30) -> dict:
    """Get usage summary for a subscriber."""
    since = time.time() - (days * 86400)
    with get_db() as conn:
        row = conn.execute(
            "SELECT COUNT(*) as requests, "
            "COALESCE(SUM(prompt_tokens), 0) as total_prompt, "
            "COALESCE(SUM(completion_tokens), 0) as total_completion "
            "FROM usage_log WHERE license_key = ? AND timestamp > ?",
            (license_key, since),
        ).fetchone()
    return dict(row) if row else {"requests": 0, "total_prompt": 0, "total_completion": 0}


def get_all_usage_summary(days: int = 30) -> list[dict]:
    """Get usage summary grouped by subscriber."""
    since = time.time() - (days * 86400)
    with get_db() as conn:
        rows = conn.execute(
            "SELECT license_key, COUNT(*) as requests, "
            "COALESCE(SUM(prompt_tokens), 0) as total_prompt, "
            "COALESCE(SUM(completion_tokens), 0) as total_completion "
            "FROM usage_log WHERE timestamp > ? "
            "GROUP BY license_key ORDER BY requests DESC",
            (since,),
        ).fetchall()
    return [dict(r) for r in rows]


def get_activity_series(days: int = 7, bucket_seconds: int = 3600) -> dict:
    """Return time-bucketed activity for the admin dashboard.

    Buckets are aligned to ``bucket_seconds`` boundaries (Unix epoch %
    bucket_seconds == 0). Empty buckets in the range are returned as zeros so
    the chart shows continuous time, not just buckets that had traffic.

    Returns:
        {
            "bucket_seconds": int,
            "buckets": [
                {
                    "ts": float,            # bucket start (epoch seconds)
                    "requests": int,
                    "prompt_tokens": int,
                    "completion_tokens": int,
                    "by_provider": {provider: requests, ...},
                },
                ...
            ],
        }
    """
    if bucket_seconds <= 0:
        bucket_seconds = 3600
    now = time.time()
    since = now - (days * 86400)
    # Snap "since" down to bucket boundary so the leftmost bucket aligns.
    start = int(since // bucket_seconds) * bucket_seconds
    end = int(now // bucket_seconds) * bucket_seconds + bucket_seconds

    with get_db() as conn:
        rows = conn.execute(
            "SELECT "
            "  CAST(timestamp / ? AS INTEGER) * ? AS bucket, "
            "  provider, "
            "  COUNT(*) AS requests, "
            "  COALESCE(SUM(prompt_tokens), 0) AS prompt_tokens, "
            "  COALESCE(SUM(completion_tokens), 0) AS completion_tokens "
            "FROM usage_log "
            "WHERE timestamp >= ? AND timestamp < ? "
            "GROUP BY bucket, provider "
            "ORDER BY bucket ASC",
            (bucket_seconds, bucket_seconds, start, end),
        ).fetchall()

    # Aggregate (bucket, provider) -> bucket-level dict.
    bucket_map: dict[int, dict] = {}
    for r in rows:
        bts = int(r["bucket"])
        slot = bucket_map.setdefault(
            bts,
            {
                "ts": float(bts),
                "requests": 0,
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "by_provider": {},
            },
        )
        slot["requests"] += int(r["requests"])
        slot["prompt_tokens"] += int(r["prompt_tokens"])
        slot["completion_tokens"] += int(r["completion_tokens"])
        provider = r["provider"] or "unknown"
        slot["by_provider"][provider] = (
            slot["by_provider"].get(provider, 0) + int(r["requests"])
        )

    # Fill empty buckets with zeros across [start, end).
    buckets: list[dict] = []
    bts = start
    while bts < end:
        if bts in bucket_map:
            buckets.append(bucket_map[bts])
        else:
            buckets.append(
                {
                    "ts": float(bts),
                    "requests": 0,
                    "prompt_tokens": 0,
                    "completion_tokens": 0,
                    "by_provider": {},
                }
            )
        bts += bucket_seconds

    return {"bucket_seconds": bucket_seconds, "buckets": buckets}
