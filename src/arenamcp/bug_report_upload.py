"""Client helper for submitting user-reviewed bug reports to mtgacoach.com -> Discord.

No background uploads: callers only invoke :func:`submit_bug_report` after the
user reviews the title, note, Discord username, and screenshot consent in the UI.
Diagnostics are scrubbed with :func:`arenamcp.match_bundle.redact` and gzipped
before upload; the server stores them privately rather than posting raw logs to
public Discord.
"""

from __future__ import annotations

import base64
import contextlib
import gzip
import json
import platform
import re
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

from arenamcp import __version__
from arenamcp.match_bundle import redact

BUG_REPORT_PATH = "/api/bug-reports"
BUG_REPORT_ME_PATH = "/api/bug-reports/me"
TIMEOUT_S = 20.0
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
MAX_SCREENSHOT_BYTES = 4 * 1024 * 1024
MAX_REPORT_GZ_BYTES = 4 * 1024 * 1024


def _website_base() -> str:
    try:
        from arenamcp.subscription import WEBSITE_BASE

        return str(WEBSITE_BASE).rstrip("/")
    except Exception:
        return "https://mtgacoach.com"


def _auth_headers(license_key: str) -> dict[str, str]:
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {license_key.strip()}",
    }
    try:
        from arenamcp.client_metadata import get_client_headers

        headers.update(get_client_headers())
    except Exception:
        headers.setdefault("User-Agent", f"mtgacoach/{__version__}")
    return headers


def _default_opener(
    url: str,
    method: str,
    data: bytes | None,
    headers: dict[str, str],
    timeout: float,
) -> tuple[int, str]:
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return int(resp.status), resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        body = ""
        with contextlib.suppress(Exception):
            body = exc.read().decode("utf-8", errors="replace")
        return int(exc.code), body


def load_local_report(report_path: str | Path | None) -> tuple[dict[str, Any], list[tuple[str, Path]]]:
    """Load a local bug report JSON dict and any valid screenshot paths."""
    if not report_path:
        return {}, []
    p = Path(report_path)
    if not p.is_file():
        return {}, []
    try:
        parsed = json.loads(p.read_text(encoding="utf-8", errors="replace"))
    except Exception:
        return {}, []
    if not isinstance(parsed, dict):
        return {}, []
    shots: list[tuple[str, Path]] = []
    raw_shots = parsed.get("screenshots")
    if isinstance(raw_shots, dict):
        for label, spath in raw_shots.items():
            if not spath:
                continue
            sp = Path(str(spath))
            if sp.is_file():
                shots.append((str(label), sp))
    return parsed, shots[:2]


def prepare_report_gz(report_data: dict[str, Any]) -> str:
    """Redact and gzip-compress *report_data* into a base64 string."""
    raw = report_data if isinstance(report_data, dict) else {}
    scrubbed = redact(raw, names=_extract_report_names(raw))
    if not isinstance(scrubbed, dict):
        scrubbed = {}
    encoded = json.dumps(scrubbed, separators=(",", ":"), ensure_ascii=False, default=str).encode("utf-8")
    gz = gzip.compress(encoded)
    if len(gz) > MAX_REPORT_GZ_BYTES:
        # Drop large log tails if a local report exceeded the upload cap
        trimmed = dict(scrubbed)
        for heavy_key in ("recent_logs", "log_tail", "player_log", "events"):
            trimmed.pop(heavy_key, None)
        trimmed["truncated_for_upload"] = True
        gz = gzip.compress(
            json.dumps(trimmed, separators=(",", ":"), ensure_ascii=False, default=str).encode("utf-8")
        )
    return base64.b64encode(gz).decode("ascii")


def encode_screenshots(paths: list[tuple[str, Path]]) -> list[dict[str, str]]:
    """Read and base64-encode up to 2 valid PNG files."""
    out: list[dict[str, str]] = []
    for label, p in paths[:2]:
        try:
            raw = p.read_bytes()
        except OSError:
            continue
        if len(raw) > MAX_SCREENSHOT_BYTES or not raw.startswith(PNG_MAGIC):
            continue
        out.append(
            {
                "name": f"{label or 'screenshot'}.png",
                "png_b64": base64.b64encode(raw).decode("ascii"),
            }
        )
    return out


def fetch_bug_report_profile(
    *,
    license_key: str,
    base_url: str | None = None,
    opener: Callable[..., tuple[int, str]] | None = None,
) -> dict[str, str]:
    """Fetch the user's saved Discord handle and public invite URL, failing silently."""
    key = str(license_key or "").strip()
    if not key:
        return {"discord_handle": "", "invite_url": ""}
    send = opener or _default_opener
    url = (base_url or _website_base()).rstrip("/") + BUG_REPORT_ME_PATH
    try:
        status, raw = send(url, "GET", None, _auth_headers(key), 8.0)
        if status == 200 and raw:
            data = json.loads(raw)
            if isinstance(data, dict):
                return {
                    "discord_handle": str(data.get("discord_handle") or ""),
                    "invite_url": str(data.get("invite_url") or ""),
                }
    except Exception:
        pass
    return {"discord_handle": "", "invite_url": ""}


def _parse_response_payload(status: int, raw_body: str) -> dict[str, Any]:
    parsed: dict[str, Any] = {}
    with contextlib.suppress(Exception):
        obj = json.loads(raw_body) if raw_body else {}
        if isinstance(obj, dict):
            parsed = obj

    detail = parsed.get("detail")
    err_obj = detail if isinstance(detail, dict) else parsed
    error_code = str(err_obj.get("error") or "").strip()
    message = str(err_obj.get("message") or (detail if isinstance(detail, str) else "") or "").strip()
    invite_url = str(err_obj.get("invite_url") or "").strip()

    report_status = str(parsed.get("status") or "").strip()
    if status in (200, 201) and report_status in ("created", "attached", "possible_duplicates"):
        return {
            "ok": True,
            "http_status": status,
            "status": report_status,
            "bug_id": str(parsed.get("bug_id") or ""),
            "discord_username": str(parsed.get("discord_username") or ""),
            "thread_id": str(parsed.get("thread_id") or ""),
            "thread_url": str(parsed.get("thread_url") or ""),
            "matches": list(parsed.get("matches") or []) if isinstance(parsed.get("matches"), list) else [],
            "error_code": "",
            "message": "",
            "invite_url": "",
        }

    if not message:
        if status == 401:
            message = "Your MTGA Coach key wasn't recognized. Set a valid trial or Patron key first."
        elif status == 402:
            message = "Your subscription or trial has expired."
        elif status == 429:
            message = "Too many bug reports sent recently. Please wait a moment before trying again."
        else:
            message = f"Upload failed (HTTP {status or 'network error'})."

    return {
        "ok": False,
        "http_status": status,
        "status": "error",
        "bug_id": "",
        "discord_username": "",
        "thread_id": "",
        "thread_url": "",
        "matches": [],
        "error_code": error_code or f"http_{status}",
        "message": message,
        "invite_url": invite_url,
    }


def submit_bug_report(
    *,
    license_key: str,
    title: str,
    note: str,
    category: str = "desktop",
    discord_handle: str = "",
    report_data: dict[str, Any] | None = None,
    screenshot_paths: list[tuple[str, Path]] | None = None,
    include_screenshots: bool = False,
    existing_thread_id: str = "",
    force_new: bool = False,
    base_url: str | None = None,
    opener: Callable[..., tuple[int, str]] | None = None,
) -> dict[str, Any]:
    """Submit a bug report to ``mtgacoach.com`` for Discord member verification and triage."""
    key = str(license_key or "").strip()
    if not key:
        return {
            "ok": False,
            "http_status": 0,
            "status": "error",
            "bug_id": "",
            "discord_username": "",
            "thread_id": "",
            "thread_url": "",
            "matches": [],
            "error_code": "missing_license_key",
            "message": "Set your MTGA Coach trial or Patron key in the app before sending a bug report to Discord.",
            "invite_url": "",
        }

    gs = report_data.get("game_state") if isinstance(report_data, dict) else None
    match_id = str(
        (report_data or {}).get("match_id") or (gs.get("match_id") if isinstance(gs, dict) else "") or ""
    ).strip()[:120]

    payload: dict[str, Any] = {
        "title": " ".join(str(title or "").split()),
        "note": str(note or "").strip(),
        "category": str(category or "desktop").strip().lower() or "desktop",
        "discord_handle": str(discord_handle or "").strip(),
        "app_version": __version__,
        "platform": f"{platform.system()} {platform.release()}".strip(),
        "existing_thread_id": str(existing_thread_id or "").strip(),
        "force_new": bool(force_new),
        "match_id": match_id,
        "report_gz_b64": prepare_report_gz(report_data or {}),
        "screenshots": encode_screenshots(screenshot_paths or []) if include_screenshots else [],
    }
    encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    url = (base_url or _website_base()).rstrip("/") + BUG_REPORT_PATH
    send = opener or _default_opener
    try:
        status, raw_body = send(url, "POST", encoded, _auth_headers(key), TIMEOUT_S)
    except Exception as exc:
        return {
            "ok": False,
            "http_status": 0,
            "status": "error",
            "bug_id": "",
            "discord_username": "",
            "thread_id": "",
            "thread_url": "",
            "matches": [],
            "error_code": "network_error",
            "message": f"Could not reach mtgacoach.com: {exc}",
            "invite_url": "",
        }
    return _parse_response_payload(status, raw_body)


_ARENA_TAG_RE = re.compile(r"(?<![A-Za-z0-9_.-])[A-Za-z0-9_.-]{2,32}#\d{4,6}\b")
_WIN_HOME_SLASH_RE = re.compile(r"(?i)[A-Za-z]:[/\\]+Users[/\\]+[^/\\\s\"'<>`]+")
_PLAYER_NAME_KEYS = frozenset(
    {
        "screen_name",
        "player_name",
        "screenName",
        "playerName",
        "opponent_name",
        "opponent_screen_name",
        "local_player_name",
    }
)
_ACCOUNT_ID_KEYS = frozenset(
    {
        "account_id",
        "local_account_id",
        "user_id",
        "userId",
        "player_id",
        "sessionId",
        "clientId",
        "machineId",
    }
)


def _extract_report_names(raw: Any) -> dict[str, str]:
    """Collect player handles and account/user IDs from a local bug report dict."""
    names: dict[str, str] = {}

    def _add_name(val: Any, label: str) -> None:
        if not isinstance(val, str):
            return
        s = val.strip()
        if not s:
            return
        names[s] = label
        if "#" in s:
            stem = s.split("#", 1)[0].strip()
            if len(stem) >= 4:
                names.setdefault(stem, label)

    def _walk(obj: Any, *, depth: int = 0) -> None:
        if depth > 6:
            return
        if isinstance(obj, dict):
            is_local = obj.get("is_local")
            role_label = "you" if is_local is True else ("opponent" if is_local is False else None)
            for k, v in obj.items():
                if not isinstance(k, str):
                    continue
                if k in _ACCOUNT_ID_KEYS:
                    _add_name(v, "[account]")
                elif k in _PLAYER_NAME_KEYS:
                    lbl = (
                        "you"
                        if k == "local_player_name"
                        else ("opponent" if "opponent" in k else (role_label or "player"))
                    )
                    _add_name(v, lbl)
                elif k == "name" and role_label is not None:
                    _add_name(v, role_label)
                elif k in (
                    "players",
                    "reservedPlayers",
                    "game_state",
                    "match_context",
                    "post_match_feedback",
                    "post_match_snapshot",
                    "settings",
                ):
                    _walk(v, depth=depth + 1)
        elif isinstance(obj, list):
            for item in obj:
                _walk(item, depth=depth + 1)

    _walk(raw)
    return names


def _scrub_clipboard_text(text: str) -> str:
    """Apply extra clipboard-safe scrubs (Arena Name#12345 tags and forward-slash Windows paths)."""
    text = _WIN_HOME_SLASH_RE.sub("~", text)
    text = _ARENA_TAG_RE.sub("[player]", text)
    return text


def format_clipboard_debug_report(report_path: str | Path, *, max_chars: int = 14000) -> str:
    """Format a redacted, chat-friendly local debug report summary for clipboard pasting.

    Scrubs PII/secrets/paths with :func:`arenamcp.match_bundle.redact` (plus Arena
    ``Name#12345`` handles and forward-slash Windows home paths) and omits raw
    screenshot binaries so users can press ``Ctrl+Shift+C`` (``Cmd+Shift+C`` on macOS)
    and paste directly into chat without opening the Discord bug-report dialog.
    """
    p = Path(report_path)
    raw, _shots = load_local_report(p)
    empty_report = not raw
    discovered_names = _extract_report_names(raw) if isinstance(raw, dict) else {}
    scrubbed = redact(raw if isinstance(raw, dict) else {}, names=discovered_names)
    if not isinstance(scrubbed, dict):
        scrubbed = {}

    version = str(scrubbed.get("version") or __version__)
    ts = str(scrubbed.get("timestamp") or p.stem)
    sys_info = scrubbed.get("system") if isinstance(scrubbed.get("system"), dict) else {}
    plat = str(sys_info.get("platform") or f"{platform.system()} {platform.release()}").strip()

    lines: list[str] = [
        f"### MTGA Coach Debug Report (`{p.name}`)",
        f"- **Version:** `{version}` | **Platform:** `{plat}` | **Time:** `{ts}`",
    ]
    if empty_report:
        lines.append("- **Note:** Local report file could not be read or was empty.")
    if scrubbed.get("reason"):
        lines.append(f"- **Reason:** {scrubbed['reason']}")

    gs = scrubbed.get("game_state") if isinstance(scrubbed.get("game_state"), dict) else {}
    if gs:
        turn = gs.get("turn") or gs.get("turn_info") or {}
        if isinstance(turn, dict) and turn:
            lines.append(
                f"- **Turn:** {turn.get('turn_number', '?')} | **Phase/Step:** "
                f"{turn.get('phase', '?')} / {turn.get('step', '?')}"
            )
        players = gs.get("players")
        if isinstance(players, list) and players:
            life_parts = [
                f"{'You' if pl.get('is_local') else 'Opp'}={pl.get('life_total', '?')}"
                for pl in players
                if isinstance(pl, dict)
            ]
            if life_parts:
                lines.append(f"- **Life:** {', '.join(life_parts)}")
        hand = gs.get("hand")
        if isinstance(hand, list):
            hand_names = [str(c.get("name") or "") for c in hand if isinstance(c, dict) and c.get("name")]
            if hand_names:
                lines.append(f"- **Hand ({len(hand_names)}):** {', '.join(hand_names[:12])}")
        cmd = gs.get("command")
        if isinstance(cmd, list) and cmd:
            cmd_names = [str(c.get("name") or "") for c in cmd if isinstance(c, dict) and c.get("name")]
            if cmd_names:
                lines.append(f"- **Command:** {', '.join(cmd_names[:4])}")
        bf = gs.get("battlefield")
        if isinstance(bf, list) and bf:
            bf_names = [str(c.get("name") or "") for c in bf if isinstance(c, dict) and c.get("name")]
            if bf_names:
                lines.append(f"- **Battlefield ({len(bf_names)}):** {', '.join(bf_names[:20])}")
        dctx = gs.get("decision_context")
        if isinstance(dctx, dict) and dctx:
            lines.append(f"- **Decision:** `{dctx.get('type', '?')}`")
        legal = gs.get("legal_actions")
        if isinstance(legal, list) and legal:
            lines.append(f"- **Legal Actions ({len(legal)}):** {', '.join(str(x) for x in legal[:10])}")

    summary_payload: dict[str, Any] = {}
    for key in (
        "config",
        "match_context",
        "bridge_state",
        "autopilot",
        "statuses",
        "post_match_feedback",
        "auto_fallback_bug",
        "auto_user_takeover",
        "manual_recovery",
    ):
        val = scrubbed.get(key)
        if val:
            summary_payload[key] = val
    errors = scrubbed.get("errors")
    if isinstance(errors, list) and errors:
        summary_payload["recent_errors"] = errors[-5:]
    log_errors = scrubbed.get("recent_log_errors")
    if isinstance(log_errors, list) and log_errors:
        summary_payload["recent_log_errors"] = log_errors[-5:]
    transcript = scrubbed.get("speech_transcript")
    if isinstance(transcript, list) and transcript:
        summary_payload["speech_transcript"] = transcript[-10:]

    recent_logs = scrubbed.get("recent_logs") or scrubbed.get("log_tail")
    has_logs = isinstance(recent_logs, list) and bool(recent_logs)

    out = _scrub_clipboard_text("\n".join(lines))
    trunc_suffix = "\n... (truncated)"
    if len(out) > max_chars:
        if max_chars <= len(trunc_suffix):
            return out[:max_chars]
        return out[: max_chars - len(trunc_suffix)] + trunc_suffix

    if summary_payload:
        blob = _scrub_clipboard_text(json.dumps(summary_payload, indent=2, ensure_ascii=False, default=str))
        fence_open = "\n\n```json\n"
        fence_close = "\n```"
        overhead = len(fence_open) + len(fence_close)
        avail = max_chars - len(out) - overhead
        if has_logs:
            # Reserve space so the log tail section still fits cleanly alongside JSON.
            json_budget = min(avail, max(200, (max_chars - len(out)) // 2))
        else:
            json_budget = avail
        if json_budget >= 40:
            if len(blob) > json_budget:
                keep = max(0, json_budget - len(trunc_suffix))
                blob = blob[:keep] + trunc_suffix
            out += fence_open + blob + fence_close

    if has_logs:
        tail_lines = [str(line) for line in recent_logs[-35:]]
        log_text = _scrub_clipboard_text("\n".join(tail_lines))
        fence_open = "\n\n```text\n"
        fence_close = "\n```"
        overhead = len(fence_open) + len(fence_close)
        rem = max_chars - len(out) - overhead
        if rem >= 40:
            if len(log_text) > rem:
                prefix = "... (truncated)\n"
                keep = max(0, rem - len(prefix))
                log_text = prefix + (log_text[-keep:] if keep > 0 else "")
            out += fence_open + log_text + fence_close

    return out
