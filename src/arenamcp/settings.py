"""Persistent settings for MTGA Coach Open (~/.arenamcp/settings.json)."""

from __future__ import annotations

import json
import logging
import threading
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

SETTINGS_DIR = Path.home() / ".arenamcp"
SETTINGS_FILE = SETTINGS_DIR / "settings.json"

DEFAULTS: dict[str, Any] = {
    "provider": "ollama",
    "ollama_url": "http://localhost:11434/v1",
    "ollama_model": "qwen3:8b",
    "api_base_url": "https://api.openai.com/v1",
    "api_key": "",
    "api_model": "gpt-4o-mini",
    "license_key": "",
    "tts_enabled": True,
    "tts_voice": "am_fenrir",
    "tts_volume": 0.85,
    "tts_speed": 1.05,
    "desktop_theme": "dark",
    "log_path": "",
    "verbose": False,
}


class SettingsManager:
    """Thread-safe JSON settings store shared under ~/.arenamcp/settings.json."""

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
            if key in self._data:
                return self._data[key]
            return DEFAULTS.get(key, default)

    def set(self, key: str, value: Any, save: bool = True) -> None:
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


def clamp_voice_volume(value: Any, *, default: float = 0.85) -> float:
    try:
        val = float(value)
    except (TypeError, ValueError):
        return default
    return max(0.0, min(1.0, val))


def reset_settings() -> None:
    """Reset the cached singleton (useful in tests)."""
    global _instance
    with _instance_lock:
        _instance = None
