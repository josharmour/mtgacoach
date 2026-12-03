"""Read the installed Velopack host's verified, completely downloaded update
and coordinate player-facing update reminders when a build is waiting or outdated.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import os
import re
import sys
import urllib.request
from pathlib import Path

logger = logging.getLogger(__name__)

APPLY_UPDATE_EXIT = 86
APPLY_APPROVED_EXIT = 87
PENDING_ENV = "MTGACOACH_VELOPACK_PENDING"
DOWNLOAD_URL = "https://mtgacoach.com/#get-started"
STABLE_DOWNLOAD_URL = "https://github.com/josharmour/mtgacoach/releases/tag/coach-stable-feed"

SNOOZE_SECONDS = 6.0 * 3600.0
SNOOZE_MATCHES = 5
STALE_URGENT_BUILDS = 10
REMOTE_CHECK_INTERVAL_MS = 6 * 3600 * 1000

_GITHUB_REPO = "josharmour/mtgacoach"
_USER_AGENT = "mtgacoach-desktop-updater"
_MAX_MANIFEST_BYTES = 16384
_default_opener = urllib.request.urlopen


@dataclasses.dataclass(frozen=True)
class UpdateReminder:
    """Actionable update waiting for the player (staged locally or published on the feed)."""

    current_version: str
    target_version: str
    staged: bool
    automatic: bool
    behind: int | None
    urgent: bool


def update_status() -> tuple[str, bool | None] | None:
    """Version and apply policy. A None policy means the download is in progress."""
    marker = os.environ.get(PENDING_ENV)
    if not marker:
        return None
    try:
        update = json.loads(Path(marker).read_text(encoding="utf-8"))
        version = update["version"]
        if not isinstance(version, str) or not version:
            return None
        if update.get("downloading") is True:
            return version, None
        automatic = update["automatic"]
        if isinstance(automatic, bool):
            return version, automatic
    except (ValueError, KeyError, TypeError, OSError):
        pass
    return None


def pending_update() -> tuple[str, bool] | None:
    status = update_status()
    if status and status[1] is not None:
        return status[0], status[1]
    return None


def is_downloading_update() -> bool:
    """True when the Velopack host is actively downloading an update."""
    status = update_status()
    return status is not None and status[1] is None


def version_tuple(version_str: str) -> tuple[int, int, int]:
    """Parse a semantic-ish version like 'v4.0.253' into a 3-tuple (4, 0, 253)."""
    nums = [int(n) for n in re.findall(r"\d+", version_str or "")[:3]]
    while len(nums) < 3:
        nums.append(0)
    return (nums[0], nums[1], nums[2])


def is_outdated(current: str, target: str) -> bool:
    """True when current is a valid non-zero version and target is strictly newer."""
    cur = version_tuple(current)
    tgt = version_tuple(target)
    return any(cur) and tgt > cur


def builds_behind(current: str, target: str) -> int | None:
    """Patch-build delta when current and target share major.minor (e.g. 4.0.206 vs 4.0.253 -> 47)."""
    cur = version_tuple(current)
    tgt = version_tuple(target)
    if any(cur) and cur[:2] == tgt[:2] and tgt[2] > cur[2]:
        return tgt[2] - cur[2]
    return None


def state_is_in_match(state: object) -> bool:
    """Return True when a ``get_game_state()`` snapshot represents an active match.

    Note: ``server.get_game_state()`` always emits a non-empty ``"turn"`` dict
    (with ``turn_number == 0`` and ``phase == ""``) even on the Arena Home screen
    and after match reset, so checking ``bool(state.get("turn"))`` is NOT valid.
    """
    if not isinstance(state, dict):
        return False
    if state.get("game_over") or state.get("result"):
        return False
    turn = state.get("turn") if isinstance(state.get("turn"), dict) else {}
    try:
        turn_num = int(turn.get("turn_number") or state.get("turn_number") or 0)
    except (TypeError, ValueError):
        turn_num = 0
    phase = str(turn.get("phase") or state.get("phase") or "").strip()
    pending = str(state.get("pending_decision") or "").strip()
    return turn_num > 0 or bool(phase) or bool(pending)


def is_dev_checkout() -> bool:
    """True for local developer source or snapshot runs that should never be nagged about releases."""
    if os.environ.get("MTGACOACH_NO_UPDATE_CHECK"):
        return True
    if os.environ.get("MTGACOACH_DEV_CHECKOUT") or os.environ.get("MTGACOACH_SNAPSHOT_SHA"):
        return True
    label = os.environ.get("MTGACOACH_BUILD_LABEL", "").strip().lower()
    if label.startswith("dev source") or label.startswith("snapshot"):
        return True
    if not os.environ.get(PENDING_ENV):
        try:
            from arenamcp.standalone_auto_reload import source_checkout

            if source_checkout() is not None:
                return True
        except Exception:
            pass
    return False


def current_channel() -> str:
    label = os.environ.get("MTGACOACH_BUILD_LABEL", "").strip().lower()
    if label:
        return "stable" if "stable" in label else "master"
    app_root = os.environ.get("MTGACOACH_APP_ROOT", "").strip()
    if app_root:
        try:
            meta = json.loads((Path(app_root) / "coach-release.json").read_text(encoding="utf-8"))
            ch = str(meta.get("channel") or "").strip().lower()
            if ch.startswith("stable"):
                return "stable"
        except (OSError, ValueError, TypeError):
            pass
    return "master"


def download_url(channel: str | None = None) -> str:
    ch = channel or current_channel()
    return STABLE_DOWNLOAD_URL if ch == "stable" else DOWNLOAD_URL


def platform_feed_asset(platform: str | None = None) -> str:
    plat = platform or sys.platform
    if plat == "win32":
        return "win-x64"
    if plat == "darwin":
        return "osx-arm64"
    return "linux-x64"


def feed_manifest_url(channel: str | None = None, platform: str | None = None) -> str:
    ch = channel or current_channel()
    asset = platform_feed_asset(platform)
    return f"https://github.com/{_GITHUB_REPO}/releases/download/coach-{ch}-feed/published.{ch}-{asset}.json"


def fetch_latest_published_version(
    channel: str | None = None,
    platform: str | None = None,
    timeout: float = 5.0,
    opener=None,
) -> str | None:
    """Fetch the latest published version string from the platform feed manifest.

    Swallows all network/parse errors and returns None so offline launches stay silent.
    """
    url = feed_manifest_url(channel=channel, platform=platform)
    try:
        req = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})
        open_fn = opener or _default_opener
        with open_fn(req, timeout=timeout) as resp:
            raw = resp.read(_MAX_MANIFEST_BYTES)
        data = json.loads(raw.decode("utf-8"))
        version = data.get("version") if isinstance(data, dict) else None
        if isinstance(version, str) and version.strip():
            return version.strip().lstrip("v")
    except Exception as exc:
        logger.debug("Remote release manifest check failed (%s): %s", url, exc)
    return None


def build_update_reminder(
    current_version: str,
    *,
    staged_update: tuple[str, bool] | None,
    remote_version: str | None,
    downloading: bool = False,
) -> UpdateReminder | None:
    """Resolve the best actionable update reminder, preferring a locally staged update."""
    if downloading:
        return None
    cur = (current_version or "").strip().lstrip("v")
    cur_valid = any(version_tuple(cur))
    if staged_update is not None:
        target = staged_update[0].strip().lstrip("v")
        if cur_valid and not is_outdated(cur, target):
            return None
        automatic = bool(staged_update[1])
        behind = builds_behind(cur, target)
        # Mark urgent when major/minor changed (behind is None), >= 10 patch builds behind,
        # or a manual-approval runtime/bridge update is >= 5 builds behind.
        urgent = bool(behind is None or behind >= STALE_URGENT_BUILDS or (not automatic and behind >= 5))
        return UpdateReminder(
            current_version=cur,
            target_version=target,
            staged=True,
            automatic=automatic,
            behind=behind,
            urgent=urgent,
        )

    if remote_version:
        target = remote_version.strip().lstrip("v")
        if is_outdated(cur, target):
            behind = builds_behind(cur, target)
            urgent = behind is None or behind >= STALE_URGENT_BUILDS
            return UpdateReminder(
                current_version=cur,
                target_version=target,
                staged=False,
                automatic=False,
                behind=behind,
                urgent=urgent,
            )

    return None


def should_prompt_reminder(
    reminder: UpdateReminder | None,
    *,
    in_match: bool,
    snoozed_version: str | None,
    snoozed_until: float,
    matches_since_snooze: int,
    now: float,
) -> bool:
    """Return True when it is safe and appropriate to show the update reminder dialog."""
    if reminder is None or in_match:
        return False
    # Compatible staged updates auto-apply cleanly via _safe_engine_reload between matches;
    # don't pop a competing dialog right on match end while post-match uploads are flushing.
    if reminder.staged and reminder.automatic:
        return False
    # A newer version than the one the user snoozed resets the snooze immediately.
    if snoozed_version != reminder.target_version:
        return True
    if now >= snoozed_until:
        return True
    if matches_since_snooze >= SNOOZE_MATCHES:
        return True
    return False


def format_reminder_copy(
    reminder: UpdateReminder,
    *,
    managed_host: bool,
    paused_auto_queue: bool = False,
) -> tuple[str, str, str]:
    """Build (window_title, main_text, informative_text) for the reminder dialog."""
    target = reminder.target_version
    current = reminder.current_version
    title = (
        f"Update Ready — MTGA Coach {target}"
        if reminder.staged
        else f"Update Available — MTGA Coach {target}"
    )

    if reminder.behind is not None and reminder.behind > 1:
        main_text = (
            f"You're running MTGA Coach {current} ({reminder.behind} builds behind {target}). "
            f"Updating is strongly recommended for the latest Autopilot win-rate, bridge, and UI fixes."
        )
    elif current and current != target:
        main_text = (
            f"MTGA Coach {target} is available (you're currently on {current}). "
            f"Updating brings the latest Autopilot improvements and fixes."
        )
    else:
        main_text = (
            f"MTGA Coach {target} is ready to install with the latest Autopilot improvements and fixes."
        )

    parts: list[str] = []
    if reminder.staged:
        if reminder.automatic:
            parts.append("This update is already downloaded and ready to install between matches.")
        else:
            parts.append(
                "This runtime or Arena bridge update is already downloaded and waiting for your approval. "
                "Click Update & Restart Now to install it (close MTG Arena if prompted for a bridge update)."
            )
    elif managed_host:
        parts.append(
            "Close and reopen MTGA Coach from your shortcut between matches so the updater can "
            "download and install the latest version, or open the download page directly."
        )
    else:
        parts.append(
            "Download the latest managed installer from mtgacoach.com — your license key, settings, "
            "and match history carry over automatically."
        )

    if paused_auto_queue:
        parts.append("Auto-queue was paused for this session so you have a chance to update.")

    return title, main_text, "\n\n".join(parts)
