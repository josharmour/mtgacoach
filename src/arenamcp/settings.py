"""Persistent settings for MTGA Coach Open (~/.mtgacoach-open/settings.json)."""

from __future__ import annotations

import json
import logging
import math
import threading
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

SETTINGS_DIR = Path.home() / ".mtgacoach-open"
SETTINGS_FILE = SETTINGS_DIR / "settings.json"

DEFAULTS: dict[str, Any] = {
    "provider": "ollama",
    "ollama_url": "http://localhost:11434/v1",
    "ollama_model": "qwen3:8b",
    "local_api_key": "",
    "license_key": "",
    "advice_style": "quick",
    "prompt_profile": "auto",
    "auto_deck_strategy": True,
    "auto_game_plan": True,
    "tts_enabled": True,
    "tts_voice": "am_fenrir",
    "tts_volume": 0.85,
    "tts_speed": 1.05,
    "desktop_theme": "dark",
    "log_path": "",
    "verbose": False,
    "overlay_enabled": True,
    "overlay_draft": True,
    "overlay_match": True,
    "overlay_match_banner": True,
    "overlay_deckbuild": True,
    "overlay_constructed_diff": False,
    "overlay_only_when_mtga_active": True,
    "overlay_opacity": 0.92,
    "overlay_draft_detail": "compact",
    "overlay_grid_layout": "deck_right",
    "overlay_grid_custom_rect": None,
}


class SettingsManager:
    """Thread-safe JSON settings store shared under ~/.mtgacoach-open/settings.json."""

    def __init__(self, path: Path | None = None) -> None:
        self._path = path or SETTINGS_FILE
        self._lock = threading.RLock()
        self._data: dict[str, Any] = dict(DEFAULTS)
        self.load()

    def load(self) -> None:
        with self._lock:
            if not self._path.is_file():
                return
            try:
                raw = json.loads(self._path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    self._data.update(raw)
            except (OSError, ValueError) as exc:
                logger.warning("Could not load settings from %s: %s", self._path, exc)

    def save(self) -> None:
        with self._lock:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._path.with_name(self._path.name + ".tmp")
            tmp.write_text(json.dumps(self._data, indent=2) + "\n", encoding="utf-8")
            tmp.replace(self._path)

    def get(self, key: str, default: Any = None) -> Any:
        with self._lock:
            val = self._data[key] if key in self._data else DEFAULTS.get(key, default)
        if key == "overlay_opacity":
            fallback = clamp_overlay_opacity(default) if default is not None else 0.92
            return clamp_overlay_opacity(val, default=fallback)
        if key == "overlay_draft_detail":
            return normalize_overlay_draft_detail(val)
        if key == "overlay_grid_layout":
            return normalize_overlay_grid_layout(val)
        if key == "overlay_grid_custom_rect":
            return normalize_overlay_grid_custom_rect(val)
        if key == "overlay_constructed_diff":
            fallback = _coerce_bool(default, default=False) if default is not None else False
            return _coerce_bool(val, default=fallback)
        return val

    def set(self, key: str, value: Any, save: bool = True) -> None:
        if key == "overlay_opacity":
            value = clamp_overlay_opacity(value)
        elif key == "overlay_draft_detail":
            value = normalize_overlay_draft_detail(value)
        elif key == "overlay_grid_layout":
            value = normalize_overlay_grid_layout(value)
        elif key == "overlay_grid_custom_rect":
            value = normalize_overlay_grid_custom_rect(value)
        elif key == "overlay_constructed_diff":
            value = _coerce_bool(value, default=False)
        elif key in (
            "overlay_enabled",
            "overlay_draft",
            "overlay_match",
            "overlay_match_banner",
            "overlay_deckbuild",
            "overlay_only_when_mtga_active",
        ):
            value = bool(value)
        with self._lock:
            self._data[key] = value
            if save:
                self.save()

    def as_dict(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._data)


_instance: SettingsManager | None = None
_instance_lock = threading.Lock()


def get_settings() -> SettingsManager:
    """Return the process-wide SettingsManager singleton."""
    global _instance
    if _instance is None:
        with _instance_lock:
            if _instance is None:
                _instance = SettingsManager()
    return _instance


def _coerce_bool(value: Any, *, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return bool(value)
    if isinstance(value, str):
        low = value.strip().lower()
        if low in ("1", "true", "yes", "on"):
            return True
        if low in ("0", "false", "no", "off", ""):
            return False
    return default


def clamp_voice_volume(value: Any, *, default: float = 0.85) -> float:
    try:
        val = float(value)
    except (TypeError, ValueError):
        return default
    return max(0.0, min(1.0, val))


def clamp_overlay_opacity(value: Any, default: float = 0.92) -> float:
    """Return a finite visual overlay opacity clamped to ``[0.50, 1.00]``."""
    if isinstance(value, bool):
        return float(default)
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return float(default)
    if not math.isfinite(numeric):
        return float(default)
    return round(max(0.50, min(1.00, numeric)), 4)


def normalize_overlay_draft_detail(value: Any, default: str = "compact") -> str:
    """Return a valid draft overlay badge detail mode (``compact`` or ``detailed``)."""
    val = str(value or default).strip().lower()
    return val if val in ("compact", "detailed") else default


def normalize_overlay_grid_layout(value: Any, default: str = "deck_right") -> str:
    """Return a valid draft overlay grid preset (``deck_right`` or ``deck_bottom``)."""
    val = str(value or default).strip().lower()
    return val if val in ("deck_right", "deck_bottom") else default


def normalize_overlay_grid_custom_rect(value: Any) -> list[float] | None:
    """Validate an optional ``[nx, ny, nw, nh]`` normalized calibration rect."""
    if value is None:
        return None
    if not isinstance(value, (list, tuple)) or len(value) != 4:
        return None
    coords: list[float] = []
    for item in value:
        if isinstance(item, bool):
            return None
        try:
            num = float(item)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(num):
            return None
        coords.append(num)
    nx, ny, nw, nh = coords
    if nw <= 0.0 or nh <= 0.0:
        return None
    nx = max(0.0, min(0.95, nx))
    ny = max(0.0, min(0.95, ny))
    nw = max(0.05, min(1.0 - nx, nw))
    nh = max(0.05, min(1.0 - ny, nh))
    return [round(nx, 4), round(ny, 4), round(nw, 4), round(nh, 4)]


def reset_settings() -> None:
    """Reset the cached singleton (useful in tests)."""
    global _instance
    with _instance_lock:
        _instance = None
