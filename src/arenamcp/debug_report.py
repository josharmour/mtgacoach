"""Local debug report generation for MTGA Coach Open."""

from __future__ import annotations

import json
import os
import platform
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

from arenamcp import __version__
from arenamcp.card_db import initialized_card_database
from arenamcp.settings import SETTINGS_DIR

if TYPE_CHECKING:
    from arenamcp.coach import CoachEngine

DEBUG_REPORTS_DIR = SETTINGS_DIR / "debug_reports"


def _redact_settings(settings: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of settings with sensitive keys redacted."""
    redacted: dict[str, Any] = {}
    for k, v in settings.items():
        low = str(k).lower()
        if any(tok in low for tok in ("key", "token", "secret", "password")):
            redacted[k] = "***" if v else ""
        else:
            redacted[k] = v
    return redacted


def _read_log_tail(log_path: Path, max_bytes: int = 65536) -> str:
    """Read the last ``max_bytes`` of Player.log safely."""
    if max_bytes <= 0 or not log_path.is_file():
        return ""
    try:
        size = log_path.stat().st_size
        start = max(0, size - max_bytes)
        with open(log_path, "rb") as fh:
            if start:
                fh.seek(start)
            raw = fh.read(max_bytes)
        text = raw.decode("utf-8", errors="replace")
        if start > 0:
            nl = text.find("\n")
            if nl != -1:
                text = text[nl + 1 :]
        return text
    except OSError:
        return ""


def _check_detailed_logs_status(log_path: Path) -> tuple[bool, str]:
    if not log_path.is_file():
        return False, f"Player.log not found at {log_path}"
    try:
        head = log_path.read_text(encoding="utf-8", errors="ignore")[:65536]
        if "DETAILED LOGS: ENABLED" in head or "GreToClientEvent" in head:
            return True, f"Detailed Logs enabled ({log_path})"
    except OSError as exc:
        return False, f"Could not read {log_path}: {exc}"
    return False, "Detailed Logs not detected in Player.log header"


def _collect_unresolved_card_ids(snapshot: dict[str, Any]) -> list[int]:
    unresolved: set[int] = set()
    you = snapshot.get("you") or {}
    opp = snapshot.get("opponent") or {}
    buckets = [
        you.get("hand") or [],
        you.get("battlefield") or [],
        you.get("graveyard") or [],
        you.get("command") or [],
        opp.get("revealed_hand") or [],
        opp.get("battlefield") or [],
        opp.get("graveyard") or [],
        opp.get("command") or [],
        snapshot.get("stack") or [],
        snapshot.get("exile") or [],
    ]
    for cards in buckets:
        for card in cards:
            name = str(card.get("name") or "")
            if name.startswith("Card #"):
                try:
                    unresolved.add(int(card.get("grp_id") or 0))
                except (TypeError, ValueError):
                    pass
    unresolved.discard(0)
    return sorted(unresolved)


def _card_db_status(snapshot: dict[str, Any]) -> dict[str, Any]:
    db = initialized_card_database()
    sources: list[str] = []
    mtga_available = False
    mtga_path = ""
    if db is not None:
        sources = [type(s).__name__ for s in db.sources]
        raw_mtga = db.get_raw_mtgadb()
        if raw_mtga is not None:
            mtga_available = bool(getattr(raw_mtga, "available", False))
            mtga_path = str(getattr(raw_mtga, "db_path", "") or "")
    return {
        "initialized": db is not None,
        "sources": sources,
        "mtga_db_available": mtga_available,
        "mtga_db_path": mtga_path,
        "unresolved_card_ids": _collect_unresolved_card_ids(snapshot),
    }


def build_debug_report(
    engine: CoachEngine,
    *,
    settings: dict[str, Any] | None = None,
    advice_history: list[str] | None = None,
    max_log_bytes: int = 65536,
) -> dict[str, Any]:
    """Assemble a self-contained local diagnostic JSON payload for MTGA Coach Open."""
    now = datetime.now(timezone.utc)
    log_path = Path(engine.watcher.log_path)
    detailed_ok, detailed_msg = _check_detailed_logs_status(log_path)
    snapshot = engine.game_state.get_snapshot()
    board_summary = engine.game_state.format_board_summary()
    raw_zones = engine.game_state.get_zones_debug_summary()
    draft = engine.draft_state

    return {
        "created_at_utc": now.isoformat(),
        "app_version": __version__,
        "platform": platform.platform(),
        "python_version": sys.version.split()[0],
        "settings": _redact_settings(settings or {}),
        "watcher": {
            "log_path": str(log_path),
            "exists": log_path.is_file(),
            "file_size": log_path.stat().st_size if log_path.is_file() else 0,
            "file_position": engine.watcher.file_position,
            "last_relevant_match_id": engine.watcher.last_relevant_match_id,
            "detailed_logs_ok": detailed_ok,
            "detailed_logs_message": detailed_msg,
        },
        "card_database": _card_db_status(snapshot),
        "game_state_snapshot": snapshot,
        "board_summary": board_summary,
        "raw_zones": raw_zones,
        "draft_state": {
            "is_active": bool(getattr(draft, "is_active", False)),
            "set_code": str(getattr(draft, "set_code", "") or ""),
            "pack_number": int(getattr(draft, "pack_number", 0) or 0),
            "pick_number": int(getattr(draft, "pick_number", 0) or 0),
            "current_pack": list(getattr(draft, "current_pack", []) or []),
            "picked_cards_count": len(getattr(draft, "picked_cards", []) or []),
        },
        "recent_llm_calls": engine.get_recent_llm_calls(),
        "advice_history": list(advice_history or []),
        "player_log_tail": _read_log_tail(log_path, max_bytes=max_log_bytes),
    }


def save_debug_report(
    engine: CoachEngine,
    *,
    output_dir: Path | None = None,
    settings: dict[str, Any] | None = None,
    advice_history: list[str] | None = None,
    max_log_bytes: int = 65536,
) -> Path:
    """Write a local JSON debug report atomically and return its path."""
    target_dir = Path(output_dir) if output_dir is not None else DEBUG_REPORTS_DIR
    target_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:-3]
    out_path = target_dir / f"debug_report_{stamp}.json"
    tmp_path = target_dir / f".{out_path.name}.{os.getpid()}.tmp"

    payload = build_debug_report(
        engine,
        settings=settings,
        advice_history=advice_history,
        max_log_bytes=max_log_bytes,
    )
    tmp_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp_path.replace(out_path)
    return out_path
