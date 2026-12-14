import json
import logging
import os
import re
import threading

logger = logging.getLogger(__name__)

_AUTH_RESPONSE_BYTES = b"authenticateResponse"
_AUTH_CLIENT_ID_RE = re.compile(r'"authenticateResponse"\s*:\s*\{[^}]*"clientId"\s*:\s*"([^"]+)"')
_AUTH_SCREEN_NAME_RE = re.compile(r'"authenticateResponse"\s*:\s*\{[^}]*"screenName"\s*:\s*"([^"]+)"')
_LOGIN_MARKER = "[Accounts - Login] Logged in successfully"
_LOGIN_DISPLAY_NAME_MARKER = "[Accounts - Login] Logged in successfully. Display Name: "
_LOGOUT_MARKER = "[Accounts - Logout]"
_ACCOUNT_NAME_BYTES = (b"Display Name:", b"authenticateResponse", b"[Accounts - Logout]")
_SCAN_CHUNK_BYTES = 1024 * 1024  # 1 MiB streaming window (avoids loading 200+ MB logs into RAM)
_SCAN_OVERLAP_BYTES = 8192

_PLAYER_ID_CACHE_LOCK = threading.Lock()
# (path, st_ino, st_dev, scanned_offset, st_mtime_ns, client_id)
_PLAYER_ID_CACHE: tuple[str, int, int, int, int, str | None] | None = None
_PREV_PLAYER_ID_CACHE: tuple[str, int, int, int, int, str | None] | None = None

_ACCOUNT_NAME_CACHE_LOCK = threading.Lock()
# (path, st_ino, st_dev, scanned_offset, st_mtime_ns, account_name)
_ACCOUNT_NAME_CACHE: tuple[str, int, int, int, int, str | None] | None = None


def _resolve_player_log_path() -> str:
    """MTGA_LOG_PATH env override first, then the watcher's cross-platform
    default (Windows LOCALAPPDATA, WSL /mnt/c, Linux Steam/Proton incl.
    Flatpak, macOS ~/Library/Logs). The old Windows-only fallback here
    logged literal '%USERPROFILE%\\...' errors on every Linux session
    (#237)."""
    env_path = os.environ.get("MTGA_LOG_PATH", "").strip()
    if env_path:
        return env_path
    try:
        from arenamcp.watcher import DEFAULT_LOG_PATH

        return DEFAULT_LOG_PATH
    except Exception:
        import sys

        if sys.platform == "darwin":
            return os.path.join(
                os.path.expanduser("~"),
                "Library",
                "Logs",
                "Wizards Of The Coast",
                "MTGA",
                "Player.log",
            )
        local_appdata = os.environ.get("LOCALAPPDATA", "")
        if local_appdata:
            return os.path.join(
                os.path.dirname(local_appdata),
                "LocalLow",
                "Wizards Of The Coast",
                "MTGA",
                "Player.log",
            )
        return os.path.expandvars(r"%USERPROFILE%\AppData\LocalLow\Wizards Of The Coast\MTGA\Player.log")


PLAYER_LOG_PATH = _resolve_player_log_path()

# Account identity bound to each match at the moment its room event arrives,
# so a record written later attributes to the account that played the match
# rather than whoever happens to be logged in when the record is finally
# written (delayed flush, replay, or a switch before recording). Bounded:
# matches are recorded shortly after they end, so keeping the most recent
# bindings covers delayed flushes and replays without growing forever.
_MATCH_ACCOUNT_BINDINGS: dict[str, str] = {}
_MATCH_ACCOUNT_BINDING_LIMIT = 64


def bind_match_account(match_id: str, account_id: str) -> None:
    """Remember which account was logged in when this match started."""
    if not match_id or not account_id:
        return
    if (
        len(_MATCH_ACCOUNT_BINDINGS) >= _MATCH_ACCOUNT_BINDING_LIMIT
        and match_id not in _MATCH_ACCOUNT_BINDINGS
    ):
        _MATCH_ACCOUNT_BINDINGS.pop(next(iter(_MATCH_ACCOUNT_BINDINGS)))
    _MATCH_ACCOUNT_BINDINGS[str(match_id)] = str(account_id)


def account_bound_to_match(match_id: str) -> str | None:
    """Return the account bound to this match when it started, if any."""
    if not match_id:
        return None
    return _MATCH_ACCOUNT_BINDINGS.get(str(match_id))


def bind_match_account_from_room(
    match_id: str,
    declared_local_seat: int | str | None,
    participants: list | None,
    current_login: str | None,
) -> None:
    """Bind the account that played this match using the room's own evidence.

    Evidence strength, strongest first:

    1. The seat the room event itself declares as local, resolved against the
       reserved players' user ids — direct per-match proof of who sat down.
    2. An already-established binding. A late completed-room event or a
       replayed room event must never overwrite it with whoever happens to be
       logged in at that later moment.
    3. The current login, but only when the room corroborates it: either the
       room lists no user ids at all, or the logged-in account is one of the
       match's players. An unrelated login is never bound.

    Real-shape note (tests/fixtures/player_log_idle_after_match_20261019.log):
    MatchGameRoomStateChangedEvent payloads frequently carry no top-level
    systemSeatId, so rule 1 only fires when the event actually declares one;
    live matches then bind via rule 3 because the logged-in account is among
    the reserved players.
    """
    if not match_id:
        return
    key = str(match_id)

    # 1. The room's own declaration of the local seat.
    if declared_local_seat is not None:
        for participant in participants or []:
            if not isinstance(participant, dict):
                continue
            if (
                participant.get("systemSeatId") is not None
                and str(participant["systemSeatId"]) == str(declared_local_seat)
                and participant.get("userId")
            ):
                bind_match_account(key, str(participant["userId"]))
                return

    # 2. An established binding is authoritative; preserve it.
    if _MATCH_ACCOUNT_BINDINGS.get(key):
        return

    # 3. Current login only when the room corroborates it.
    room_user_ids = {
        str(p["userId"]) for p in (participants or []) if isinstance(p, dict) and p.get("userId")
    }
    if current_login and (not room_user_ids or str(current_login) in room_user_ids):
        bind_match_account(key, str(current_login))


def _extract_player_id_from_text(content: str) -> tuple[str | None, str]:
    """Extract the most recent local clientId from a decoded log window."""
    marker_idx = content.rfind(_LOGIN_MARKER)
    if marker_idx != -1:
        match = _AUTH_CLIENT_ID_RE.search(content, marker_idx)
        if match:
            return match.group(1), "most recent login"

    last_match = None
    for match in _AUTH_CLIENT_ID_RE.finditer(content):
        last_match = match
    if last_match:
        return last_match.group(1), "last authenticateResponse"
    return None, ""


def _scan_player_id_range(path: str, start_offset: int, end_offset: int) -> tuple[str | None, str]:
    """Scan ``[start_offset, end_offset)`` backwards in bounded binary chunks.

    Uses a fast C-level ``b"authenticateResponse"`` substring check per 1 MiB
    chunk so 200+ MB Arena logs never get slurped into RAM or regex-scanned in
    full on the coaching thread.
    """
    if end_offset <= start_offset:
        return None, ""
    with open(path, "rb") as f:
        pos = end_offset
        trailing = b""
        while pos > start_offset:
            read_start = max(start_offset, pos - _SCAN_CHUNK_BYTES)
            f.seek(read_start)
            chunk = f.read(pos - read_start)
            window = chunk + trailing
            if _AUTH_RESPONSE_BYTES in window:
                text = window.decode("utf-8", errors="ignore")
                found, source = _extract_player_id_from_text(text)
                if found:
                    return found, source
            trailing = chunk[:_SCAN_OVERLAP_BYTES]
            pos = read_start
    return None, ""


def _scan_prev_player_id(log_path: str) -> tuple[str | None, str]:
    """Fallback scan of sibling ``Player-prev.log`` when ``Player.log`` rotated before login."""
    global _PREV_PLAYER_ID_CACHE
    if not log_path or os.path.basename(log_path) == "Player-prev.log":
        return None, ""
    prev_path = os.path.join(os.path.dirname(log_path), "Player-prev.log")
    if prev_path == log_path:
        return None, ""
    try:
        st = os.stat(prev_path)
    except OSError:
        return None, ""
    if st.st_size <= 0:
        return None, ""

    size = st.st_size
    mtime_ns = st.st_mtime_ns
    ino = getattr(st, "st_ino", 0)
    dev = getattr(st, "st_dev", 0)
    with _PLAYER_ID_CACHE_LOCK:
        cached = _PREV_PLAYER_ID_CACHE
        if cached is not None:
            c_path, c_ino, c_dev, c_off, c_mtime, c_id = cached
            if (
                c_path == prev_path
                and c_ino == ino
                and c_dev == dev
                and c_off == size
                and c_mtime == mtime_ns
            ):
                return c_id, "Player-prev.log cached" if c_id else ""

    try:
        found, source = _scan_player_id_range(prev_path, 0, size)
    except Exception:
        return None, ""
    with _PLAYER_ID_CACHE_LOCK:
        _PREV_PLAYER_ID_CACHE = (prev_path, ino, dev, size, mtime_ns, found)
    return found, source


def get_local_player_id():
    """Scans Player.log (falling back to Player-prev.log on rotation) for AuthenticateResponse.

    Order of precedence:
    1. MTGA_PLAYER_ID environment variable
    2. settings.json "player_id" value
    3. Scanned value from Player.log (incrementally cached by file offset/stat),
       or sibling Player-prev.log when Player.log has rotated before login
    """
    global _PLAYER_ID_CACHE

    # 1. Environment Variable
    env_id = os.environ.get("MTGA_PLAYER_ID")
    if env_id:
        logger.info(f"Using Local Player ID from Environment: {env_id}")
        return env_id

    # 2. Settings.json (requires importing get_settings lazily to avoid circular imports if any)
    try:
        from arenamcp.settings import get_settings

        settings = get_settings()
        setting_id = settings.get("player_id")
        if setting_id:
            logger.info(f"Using Local Player ID from Settings: {setting_id}")
            return setting_id
    except Exception as e:
        logger.warning(f"Failed to check settings for player_id: {e}")

    # 3. Log Scan (stat-cached + incremental tail delta + bounded backward chunks)
    log_path = PLAYER_LOG_PATH
    try:
        st = os.stat(log_path)
    except OSError:
        prev_found, prev_source = _scan_prev_player_id(log_path)
        if prev_found:
            logger.info(f"Found Local Player ID via Player-prev.log ({prev_source}): {prev_found}")
            return prev_found
        logger.error(f"Player.log not found at {log_path}")
        return None

    size = st.st_size
    mtime_ns = st.st_mtime_ns
    ino = getattr(st, "st_ino", 0)
    dev = getattr(st, "st_dev", 0)

    with _PLAYER_ID_CACHE_LOCK:
        cached = _PLAYER_ID_CACHE
        if cached is not None:
            c_path, c_ino, c_dev, c_off, c_mtime, c_id = cached
            same_file = c_path == log_path and c_ino == ino and c_dev == dev
            if same_file and size == c_off and mtime_ns == c_mtime:
                if c_id is not None:
                    return c_id
                prev_found, prev_source = _scan_prev_player_id(log_path)
                if prev_found:
                    logger.info(f"Found Local Player ID via Player-prev.log ({prev_source}): {prev_found}")
                    _PLAYER_ID_CACHE = (log_path, ino, dev, size, mtime_ns, prev_found)
                    return prev_found
                return None
        else:
            same_file = False
            c_off = 0
            c_id = None

    try:
        if same_file and size > c_off:
            # Incremental append: scan only the newly written bytes (+ overlap)
            # so mid-session account switches are caught immediately in <1 ms.
            delta_start = max(0, c_off - _SCAN_OVERLAP_BYTES)
            found, source = _scan_player_id_range(log_path, delta_start, size)
            if found:
                if found != c_id:
                    logger.info(f"Found Local Player ID via Regex ({source}): {found}")
                result = found
            elif c_id is not None:
                result = c_id
            else:
                prev_found, prev_source = _scan_prev_player_id(log_path)
                if prev_found:
                    logger.info(f"Found Local Player ID via Player-prev.log ({prev_source}): {prev_found}")
                result = prev_found
        else:
            found, source = _scan_player_id_range(log_path, 0, size)
            if found:
                logger.info(f"Found Local Player ID via Regex ({source}): {found}")
                result = found
            else:
                prev_found, prev_source = _scan_prev_player_id(log_path)
                if prev_found:
                    logger.info(f"Found Local Player ID via Player-prev.log ({prev_source}): {prev_found}")
                result = prev_found

        with _PLAYER_ID_CACHE_LOCK:
            _PLAYER_ID_CACHE = (log_path, ino, dev, size, mtime_ns, result)
        return result

    except Exception as e:
        logger.error(f"Error scanning for local player ID: {e}")

    return None


def _extract_account_name_from_text(content: str) -> tuple[bool, str | None]:
    """Return ``(found_event, account_name)`` for the latest local login/logout in *content*.

    ``found_event`` is True when a login, authenticateResponse screenName, or
    logout marker appears; on logout ``account_name`` is ``None`` so callers
    clear any cached previous login.
    """
    best_pos = -1
    best_name: str | None = None

    pos = content.rfind(_LOGOUT_MARKER)
    if pos > best_pos:
        best_pos = pos
        best_name = None

    pos = content.rfind(_LOGIN_DISPLAY_NAME_MARKER)
    if pos > best_pos:
        tail = content[pos + len(_LOGIN_DISPLAY_NAME_MARKER) :]
        line_val = tail.splitlines()[0].strip() if tail else ""
        if line_val:
            best_pos = pos
            best_name = line_val

    for match in _AUTH_SCREEN_NAME_RE.finditer(content):
        if match.start() > best_pos:
            val = match.group(1).strip()
            if val:
                best_pos = match.start()
                best_name = val

    return (best_pos != -1), best_name


def _scan_account_name_range(path: str, start_offset: int, end_offset: int) -> tuple[bool, str | None]:
    """Scan ``[start_offset, end_offset)`` backwards in bounded binary chunks for local login name."""
    if end_offset <= start_offset:
        return False, None
    with open(path, "rb") as f:
        pos = end_offset
        trailing = b""
        while pos > start_offset:
            read_start = max(start_offset, pos - _SCAN_CHUNK_BYTES)
            f.seek(read_start)
            chunk = f.read(pos - read_start)
            window = chunk + trailing
            if any(marker in window for marker in _ACCOUNT_NAME_BYTES):
                text = window.decode("utf-8", errors="ignore")
                found, name = _extract_account_name_from_text(text)
                if found:
                    return True, name
            trailing = chunk[:_SCAN_OVERLAP_BYTES]
            pos = read_start
    return False, None


def get_local_account_name(log_path: str | None = None) -> str | None:
    """Return the currently signed-in local Arena display/screen name from Player.log.

    Stat-cached with incremental tail scanning so mid-session account switches
    or logouts are detected immediately in <1 ms without re-reading large logs.
    """
    global _ACCOUNT_NAME_CACHE

    path = log_path or PLAYER_LOG_PATH
    try:
        st = os.stat(path)
    except OSError:
        return None

    size = st.st_size
    mtime_ns = st.st_mtime_ns
    ino = getattr(st, "st_ino", 0)
    dev = getattr(st, "st_dev", 0)

    with _ACCOUNT_NAME_CACHE_LOCK:
        cached = _ACCOUNT_NAME_CACHE
        if cached is not None:
            c_path, c_ino, c_dev, c_off, c_mtime, c_name = cached
            same_file = c_path == path and c_ino == ino and c_dev == dev
            if same_file and size == c_off and mtime_ns == c_mtime:
                return c_name
        else:
            same_file = False
            c_off = 0
            c_name = None

    try:
        if same_file and size > c_off:
            delta_start = max(0, c_off - _SCAN_OVERLAP_BYTES)
            found, name = _scan_account_name_range(path, delta_start, size)
            result = name if found else c_name
        else:
            found, name = _scan_account_name_range(path, 0, size)
            result = name if found else None

        with _ACCOUNT_NAME_CACHE_LOCK:
            _ACCOUNT_NAME_CACHE = (path, ino, dev, size, mtime_ns, result)
        return result
    except Exception as e:
        logger.debug(f"Error scanning for local Arena account name: {e}")
        return None


_SERVER_EXPECTED_ARENA_ACCOUNT: tuple[str, str] | None = None
_SUB_CACHE_EXPECTED_LOCK = threading.Lock()
_SUB_CACHE_EXPECTED: tuple[str, int, str, str] | None = None


def set_server_expected_arena_account(account_name: str, license_key: str | None = None) -> None:
    """Cache the server-assigned expected Arena account for a specific license key."""
    global _SERVER_EXPECTED_ARENA_ACCOUNT, _SUB_CACHE_EXPECTED
    acct = str(account_name or "").strip()
    if license_key is None:
        key = ""
        try:
            from arenamcp.settings import get_settings

            key = str(get_settings().get("license_key", "") or "").strip()
        except Exception:
            key = ""
    else:
        key = str(license_key or "").strip()
    if not key and not acct:
        _SERVER_EXPECTED_ARENA_ACCOUNT = None
    else:
        _SERVER_EXPECTED_ARENA_ACCOUNT = (key, acct)
    with _SUB_CACHE_EXPECTED_LOCK:
        _SUB_CACHE_EXPECTED = None


def get_expected_arena_account() -> str:
    """Return the configured expected Arena account name, or '' if unrestricted.

    Checks ``MTGACOACH_EXPECTED_ARENA_ACCOUNT`` first, then settings key
    ``expected_arena_account``, then any server-pushed seat lock matching the
    currently active license key (in-memory or stat-cached from
    ``subscription_cache.json``).
    """
    global _SUB_CACHE_EXPECTED
    env_val = os.environ.get("MTGACOACH_EXPECTED_ARENA_ACCOUNT", "").strip()
    if env_val:
        return env_val
    current_key = ""
    try:
        from arenamcp.settings import get_settings

        settings = get_settings()
        val = settings.get("expected_arena_account", "")
        if val and str(val).strip():
            return str(val).strip()
        current_key = str(settings.get("license_key", "") or "").strip()
    except Exception:
        pass
    if _SERVER_EXPECTED_ARENA_ACCOUNT is not None:
        cached_key, cached_acct = _SERVER_EXPECTED_ARENA_ACCOUNT
        if cached_key == current_key:
            return cached_acct
    if not current_key:
        return ""
    try:
        from arenamcp.subscription import _SUB_CACHE_FILE

        cache_path = str(_SUB_CACHE_FILE)
        st = os.stat(cache_path)
        mtime_ns = st.st_mtime_ns
        with _SUB_CACHE_EXPECTED_LOCK:
            cached = _SUB_CACHE_EXPECTED
            if (
                cached is not None
                and cached[0] == cache_path
                and cached[1] == mtime_ns
                and cached[2] == current_key
            ):
                return cached[3]
        data = json.loads(_SUB_CACHE_FILE.read_text(encoding="utf-8"))
        if str(data.get("license_key") or "").strip() == current_key:
            expected = str(data.get("expected_arena_account") or "").strip()
        else:
            expected = ""
        with _SUB_CACHE_EXPECTED_LOCK:
            _SUB_CACHE_EXPECTED = (cache_path, mtime_ns, current_key, expected)
        return expected
    except Exception:
        return ""


def arena_account_matches_expected(observed: str | None, expected: str | None) -> bool:
    """Compare an observed Arena display name against an expected account name.

    Case-insensitive. When *expected* has no ``#digits`` discriminator (e.g.
    ``armour``), it also matches ``armour#12345``, while strictly distinguishing
    different base names (e.g. ``armour`` vs ``armour.tv``).
    """
    exp = " ".join(str(expected or "").split()).casefold()
    if not exp:
        return True
    obs = " ".join(str(observed or "").split()).casefold()
    if not obs:
        return True
    if obs == exp:
        return True
    if "#" not in exp and "#" in obs:
        return obs.split("#", 1)[0].strip() == exp
    return False


def expected_arena_account_mismatch(
    observed_name: str | None = None,
    *,
    expected: str | None = None,
    log_path: str | None = None,
) -> str | None:
    """Return a user-facing mismatch message if Arena is signed into the wrong account.

    Returns ``None`` when no expected account is configured, when no signed-in
    Arena account has been observed yet, or when the observed account matches.
    """
    exp = (expected if expected is not None else get_expected_arena_account()).strip()
    if not exp:
        return None
    obs = (
        str(observed_name).strip()
        if observed_name is not None
        else str(get_local_account_name(log_path) or "").strip()
    )
    if not obs:
        return None
    if arena_account_matches_expected(obs, exp):
        return None
    return f"Wrong Arena account signed in: expected '{exp}', saw '{obs}'. Sign into '{exp}' to resume."


def get_seat_mapping():
    """Scans Player.log backwards for the last MatchGameRoomStateChangedEvent."""
    if not os.path.exists(PLAYER_LOG_PATH):
        return None

    try:
        chunk_size = 100000  # 100KB chunks
        with open(PLAYER_LOG_PATH, "rb") as f:
            f.seek(0, 2)
            pos = f.tell()

            # Read backwards in chunks
            # Limit search to last ~5MB to avoid infinite hangs on huge logs
            bytes_read = 0
            max_bytes = 5 * 1024 * 1024

            buffer = b""

            while pos > 0 and bytes_read < max_bytes:
                to_read = min(chunk_size, pos)
                pos -= to_read
                f.seek(pos)
                chunk = f.read(to_read)
                buffer = chunk + buffer
                bytes_read += to_read

                # Check for event
                # We do this by decoding and splitting lines.
                # Ideally we find the *last* occurrence in the file.
                text = buffer.decode("utf-8", errors="ignore")
                if "MatchGameRoomStateChangedEvent" in text:
                    # We found it. Now split lines and find the LAST one in this block
                    lines = text.splitlines()
                    for line in reversed(lines):
                        if "MatchGameRoomStateChangedEvent" in line:
                            # Parse it
                            try:
                                start = line.find("{")
                                if start != -1:
                                    data = json.loads(line[start:])
                                    payload = (
                                        data.get("matchGameRoomStateChangedEvent", {})
                                        .get("gameRoomInfo", {})
                                        .get("gameRoomConfig", {})
                                    )

                                    # Payload might be a nested JSON string sometimes?
                                    # Usually it's direct object in the log wrapper.

                                    players = payload.get("reservedPlayers", [])
                                    if players:
                                        mapping = {}
                                        for p in players:
                                            uid = p.get("userId")
                                            seat = p.get("systemSeatId")
                                            if uid and seat:
                                                mapping[uid] = seat

                                        logger.info(f"Found Seat Mapping: {mapping}")
                                        return mapping
                            except (json.JSONDecodeError, KeyError, TypeError) as exc:
                                logger.debug("Failed to parse seat mapping line: %s", exc)
                                continue

    except Exception as e:
        logger.error(f"Error scanning for seat mapping: {e}")

    return None


def detect_local_seat():
    """Determines the local player's seat ID from the log."""
    local_id = get_local_player_id()
    if not local_id:
        logger.warning("Could not find local player ID")
        return None

    seat_map = get_seat_mapping()
    if not seat_map:
        logger.warning("Could not find match seat mapping")
        return None

    seat = seat_map.get(local_id)
    if seat:
        logger.info(f"Detected Local Seat: {seat}")
        return seat

    return None


if __name__ == "__main__":
    # Test run
    logging.basicConfig(level=logging.INFO)
    print(f"Detected Seat: {detect_local_seat()}")
