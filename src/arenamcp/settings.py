"""Persistent settings for mtgacoach standalone coach.

Settings are stored in ``~/.arenamcp/settings.json`` and persist between
sessions.

Configuration precedence (highest to lowest):
    1. **Environment variables** -- checked first for settings that support
       them (e.g. ``MTGA_LOG_PATH``, ``MTGA_PLAYER_ID``,
       ``ARENAMCP_LOG_LEVEL``).  Individual modules are responsible for
       reading their own env vars before falling through to the Settings
       object.
    2. **~/.arenamcp/settings.json** -- persistent user preferences written
       by the TUI / ``Settings.set()`` calls.
    3. **DEFAULTS dict below** -- compiled-in defaults used when neither an
       env var nor a settings.json entry is present.

Modules should use ``get_settings().get(key)`` and let the Settings class
merge with DEFAULTS automatically.
"""

import contextlib
import json
import logging
import threading
from pathlib import Path
from typing import Any
from uuid import uuid4

logger = logging.getLogger(__name__)
_SAVE_LOCK = threading.RLock()

# Settings file location
SETTINGS_DIR = Path.home() / ".arenamcp"
SETTINGS_FILE = SETTINGS_DIR / "settings.json"


def clamp_voice_volume(value: Any, default: float = 1.0) -> float:
    """Return a finite voice volume multiplier clamped to ``[0.0, 1.0]``."""
    import math

    if isinstance(value, bool):
        return float(default)
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return float(default)
    if not math.isfinite(numeric):
        return float(default)
    return max(0.0, min(1.0, numeric))


# Default settings
DEFAULTS = {
    "voice": "am_adam",  # American Male - Adam
    "voice_speed": 1.5,
    "speech_speed": 1.5,
    "voice_volume": 1.0,
    "muted": False,
    "auto_speak": True,
    "kokoro_expressive_blend": True,
    # Generate + inject a per-deck strategy brief at match start (one LLM
    # call per match, background thread). Without it the in-game advisor is
    # strategy-blind — e.g. it told Josh to cast Ephemerate on a random
    # creature instead of saving it for his commander (2026-07-16).
    "auto_deck_strategy": True,
    # Deprecated: superseded by bounded E4 pivotal_thinking (NN2). When True,
    # forces flat "low" effort on decisions and suppresses E4 selection unless
    # ARENAMCP_PIVOTAL_THINKING=1 overrides it.
    "separate_strategy_planning": False,
    # Spend high reasoning effort on pivotal decisions (E4); env ARENAMCP_PIVOTAL_THINKING overrides.
    "pivotal_thinking": True,
    "auto_post_match_analysis": False,
    "voice_mode": "ptt",
    "device_index": None,
    "desktop_theme": "system",
    "desktop_debug_logging": False,
    # Draft autoplay explains each pick and where the draft is heading;
    # off = just "Taking <card>." (Tools > Draft Pick Commentary).
    "draft_commentary": True,
    # Explain each pick before confirming it (selected, spoken, then confirmed;
    # for viewers). Off: confirm at once and explain while the next pack loads,
    # so a slow voice never lets Arena's clock or a click overtake the pick.
    "draft_narrate_before_pick": False,
    # Draft strategy research also reads published draft guides and set reviews
    # (set_research.py) before a set's first draft; off = local only (17lands
    # data, card rules, model synthesis). Tools > Online Draft Research.
    "draft_research_online": False,
    # When the board says we are dead no matter what (arenamcp.concede), the
    # coach recommends conceding; with autoplay on it also concedes after a
    # cancellable countdown (Tools > Auto-Concede When Lost).
    "auto_concede": True,
    "concede_countdown_s": 3,  # clamped to 2-60
    "concede_threshold": 0.95,  # loss confidence needed; clamped to 0.90-0.99
    # Require confirmed declared lethal attackers or active lethal stack spell
    # before auto-conceding (caps projected pre-combat attacks at <= 0.85).
    "concede_require_confirmed_lethal": True,
    # An auto-concede first sends Arena's "Good Game" emote to the opponent.
    "good_game_emote": True,
    # With autoplay on, send Arena's "Oops" emote when the autopilot gets stuck
    # or makes a clear blunder (arenamcp.oops; Tools > Send 'Oops' Emote).
    "oops_emote": True,
    # Reply to opponent Hello/Nice while live autoplay is enabled.
    "reply_emotes": True,
    # Upload a redacted record of each finished match (decisions, coach log,
    # GRE traffic, bug reports; no names or keys) to mtgacoach.com so the
    # coach can be improved from real games (Tools > Share Match Logs).
    "share_match_logs": True,
    # Sync match history, ranks, wildcards, and decks with mtgacoach.com profile.
    "cloud_sync_enabled": True,
    # Account-wide subscriber opt-in for lightweight turn-by-turn match replays:
    # "off", "autopilot", or "all" (manual + autopilot). Mirrored from profile settings.
    "replay_mode": "off",
    # Discord username for bug-report follow-up on MTGA Coach Discord.
    "discord_handle": "",
    "tts_server_url": "",
    "tts_mode": "auto",
    # Chatterbox was removed; Kokoro is the only TTS provider (kept for
    # settings-file compatibility, mirroring "mode": "online").
    "tts_provider": "kokoro",
    "autoplay_speech": "actions",
    "commentary_persona": "technical",
    "commentary_speakers": 2,
    "commentary_focus": "analysis",
    "commentary_exchanges_per_minute": 2,
    "commentary_generative": False,
    "commentary_muted": False,
    "commentary_output_owner": "coach",
    "commentary_python": "",
    "commentary_aoa_source": "",
    "commentary_public_voice": "kokoro",
    "commentary_kokoro_analyst": "am_onyx",
    "tts_lag_threshold_ms": 1000,
    # Language for TTS and STT (e.g., "en", "nl", "es", "fr", "de", "ja")
    "language": "en",
    # The app is online-only (local mode removed 2026-06-11); "mode" is kept
    # for settings-file compatibility but the app always runs online.
    "mode": "online",
    "model": None,  # None = use backend default
    # Subscription license key for online mode
    "license_key": "",
    # Optional LAN/local LiteLLM gateway URL override (e.g. "http://10.0.0.10:8444/v1").
    # Empty uses https://api.mtgacoach.com/v1. When set, public api.mtgacoach.com is
    # still monitored in the background so outages are surfaced immediately.
    "gateway_url": "",
    # Bearer token for a self-hosted TTS server (tts_server_url); the name is
    # left over from the removed local LLM mode.
    "local_api_key": "vllm",
    # Subscription messages tracking
    "last_seen_message_id": None,
    # Autopilot persistent toggle state
    "autopilot_enabled": False,
    "auto_queue_enabled": False,  # Opt in to repeating the most recent queue/deck after matches.
    # Where MTGA runs: "desktop" (this computer) or "android" (a phone tethered
    # over adb with the mtgacoach probe injected; see arenamcp.android_link).
    # MTGACOACH_GAME_DEVICE overrides it.
    "game_device": "desktop",
}

# Keys of removed features, stripped from settings.json on load: the old
# multi-provider backend settings (online-only since 2026-06-11), and from
# 2026-10-18 the dev-only local backend's endpoint, the conversation mode, the
# vision model of the screenshot-driven native Mac autopilot and the desktop
# runtime's never-shown "restart MTGA" config baseline. local_api_key stays:
# it is the remote TTS server's token.
_OLD_KEYS = {
    "conversation_mode",
    "conversation_verbosity",
    "conversation_cooldown_seconds",
    "local_url",
    "local_model",
    "autopilot_vision_model",
    "autopilot_vision_url",
    "autopilot_vision_api_key",
    "config_mtimes",
    "backend",
    "ollama_url",
    "lmstudio_url",
    "proxy_url",
    "proxy_api_key",
    "api_url",
    "api_key",
    "known_backends",
    # Removed Chatterbox voice engine keys.
    "chatterbox_fallback_to_kokoro",
    "chatterbox_direct_url",
    "commentary_chatterbox_analyst",
    "commentary_chatterbox_pair",
    "chatterbox_speed",
    "chatterbox_local_python",
    "chatterbox_model_dir",
    "chatterbox_model_revision",
    "chatterbox_device",
    "chatterbox_server_url",
    "chatterbox_key_file",
    "chatterbox_voice",
    "chatterbox_voice_override",
    "speech_server_chatterbox",
}


def _generate_install_id() -> str:
    """Return a stable opaque identifier for this local install."""
    return f"inst_{uuid4().hex}"


def _migrate_settings(data: dict) -> set[str]:
    """Strip the keys of removed features from loaded settings, in place.

    Returns the keys removed (the caller saves when there are any). The old
    "backend" used to be mapped to a "local"/"auto" mode; the app is
    online-only and get()/set() force "online", so only the stripping is left.
    """
    removed = {key for key in _OLD_KEYS if key in data}
    for key in removed:
        del data[key]
    return removed


def _migrate_mute_to_volume(data: dict) -> bool:
    """Convert legacy ``muted=True`` preferences to ``voice_volume=0.0``.

    Subtitles now stay active whenever speech is enabled, with Volume 0% as the
    one silent mode so mute never starves the Subtitles view.
    """
    changed = False
    if data.get("muted") is True:
        data["muted"] = False
        data["voice_volume"] = 0.0
        changed = True
    if data.get("commentary_muted") is True:
        data["commentary_muted"] = False
        changed = True
    return changed


def _migrate_tts_provider(data: dict) -> bool:
    """Normalize removed Chatterbox or non-Kokoro tts_provider selections to kokoro."""
    if "tts_provider" in data and data["tts_provider"] != "kokoro":
        data["tts_provider"] = "kokoro"
        return True
    return False


class Settings:
    """Persistent settings manager.

    Example:
        settings = Settings()
        voice = settings.get("voice")
        settings.set("voice", "af_heart")
        settings.save()
    """

    def __init__(self) -> None:
        """Initialize settings, loading from disk if available."""
        self._data: dict[str, Any] = DEFAULTS.copy()
        # Keys this instance changed via set() — the only keys allowed to
        # override newer on-disk values at save time (audit #19).
        self._dirty: set[str] = set()
        # Legacy keys stripped on load: save() must not copy them back from disk.
        self._removed: set[str] = set()
        self._load()
        if self._ensure_install_id():
            self._dirty.add("install_id")
            self.save()

    def _load(self) -> None:
        """Load settings from disk, migrating old format if needed."""
        if not SETTINGS_FILE.exists():
            return

        try:
            with open(SETTINGS_FILE) as f:
                loaded = json.load(f)
            self._removed = _migrate_settings(loaded)
            mute_migrated = _migrate_mute_to_volume(loaded)
            provider_migrated = _migrate_tts_provider(loaded)
            # Merge with defaults (new settings get defaults)
            for key, value in loaded.items():
                self._data[key] = value

            if self._removed or mute_migrated or provider_migrated:
                if mute_migrated:
                    self._dirty.update(
                        k for k in ("muted", "voice_volume", "commentary_muted") if k in loaded
                    )
                if provider_migrated:
                    self._dirty.add("tts_provider")
                self.save()
                if self._removed:
                    logger.info("Migrated settings: removed %s", ", ".join(sorted(self._removed)))
                if mute_migrated:
                    logger.info("Migrated muted preference to voice_volume=0.0 for silent Subtitles")
                if provider_migrated:
                    logger.info("Migrated tts_provider preference to kokoro")

            logger.debug(f"Loaded settings from {SETTINGS_FILE}")
        except Exception as e:
            # Repair-audit blocker #6: silently replacing a corrupt file
            # destroyed the license key with no way to re-enter it. Preserve
            # the corrupt content for recovery and shout, don't whisper.
            logger.error(
                f"Settings file is corrupt ({e}) — preserving it as "
                f"{SETTINGS_FILE.name}.bad and starting from defaults. "
                "Your license key may need re-entering."
            )
            with contextlib.suppress(OSError):
                SETTINGS_FILE.replace(SETTINGS_FILE.with_suffix(".json.bad"))

    def _ensure_install_id(self) -> bool:
        """Ensure a generated install ID exists for this installation."""
        current = self._data.get("install_id")
        if isinstance(current, str) and current.strip():
            return False
        self._data["install_id"] = _generate_install_id()
        return True

    def save(self) -> None:
        """Save settings to disk (atomically — a crash mid-write must never
        truncate the file that holds the license key)."""
        import contextlib
        import os
        import tempfile

        tmp_path: str | None = None
        with _SAVE_LOCK:
            try:
                target_dir = SETTINGS_FILE.parent
                target_dir.mkdir(parents=True, exist_ok=True)
                # Audit #19: other components (repair engine, runtime helpers)
                # write keys like mtga_install_dir directly to disk; rewriting
                # from this instance's startup snapshot deleted their fixes on
                # every exit — the user re-repaired the same thing each session.
                # Merge unknown on-disk keys under ours before writing.
                try:
                    on_disk = json.loads(SETTINGS_FILE.read_text())
                    for key, value in on_disk.items():
                        if key not in self._dirty and key not in self._removed:
                            self._data[key] = value
                except Exception:
                    pass
                with tempfile.NamedTemporaryFile(
                    mode="w",
                    encoding="utf-8",
                    dir=target_dir,
                    prefix="settings.",
                    suffix=".tmp",
                    delete=False,
                ) as f:
                    tmp_path = f.name
                    json.dump(self._data, f, indent=2)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp_path, SETTINGS_FILE)
                tmp_path = None
                self._dirty.clear()
                logger.debug(f"Saved settings to {SETTINGS_FILE}")
            except Exception as e:
                if tmp_path is not None:
                    with contextlib.suppress(OSError):
                        os.unlink(tmp_path)
                logger.warning(f"Failed to save settings: {e}")

    def get(self, key: str, default: Any = None) -> Any:
        """Get a setting value.

        Args:
            key: Setting key
            default: Default value if key not found

        Returns:
            Setting value or default
        """
        val = self._data.get(key, default if default is not None else DEFAULTS.get(key))
        if key == "mode" and val != "online":
            return "online"
        if key == "tts_provider" and val != "kokoro":
            return "kokoro"
        if key == "voice_volume":
            fallback = clamp_voice_volume(default) if default is not None else 1.0
            return clamp_voice_volume(val, default=fallback)
        return val

    def set(self, key: str, value: Any, save: bool = True) -> None:
        """Set a setting value.

        Args:
            key: Setting key
            value: Value to set
            save: If True (default), immediately save to disk
        """
        if key == "mode" and value != "online":
            value = "online"
        elif key == "tts_provider" and value != "kokoro":
            value = "kokoro"
        elif key == "voice_volume":
            value = clamp_voice_volume(value)
        with _SAVE_LOCK:
            self._data[key] = value
            self._dirty.add(key)
            if save:
                self.save()

    def reset(self) -> None:
        """Reset all settings to defaults."""
        self._data = DEFAULTS.copy()
        self.save()


# Global settings instance
_settings: Settings | None = None


def get_settings() -> Settings:
    """Get the global settings instance."""
    global _settings
    if _settings is None:
        _settings = Settings()
    return _settings


def is_developer_mode() -> bool:
    """True on developer machines only — unlocks dev-only UI (model cycling).

    Primary switch is the MTGACOACH_DEV env var (exported in the dev
    launch script, never shipped): the settings-file flag alone is
    unreliable because every running process holds its own in-memory
    Settings dict and a save() from any of them rewrites the whole file,
    silently dropping keys added externally while the app runs.
    """
    import os

    if os.environ.get("MTGACOACH_DEV", "").strip().lower() in ("1", "true", "yes"):
        return True
    # The Dev app runs the engine from a source checkout and says so with this
    # variable; a packaged customer install never sets it. On 2026-11-09 the
    # owner's Dev app had it set and MTGACOACH_DEV unset.
    if os.environ.get("MTGACOACH_DEV_CHECKOUT", "").strip():
        return True
    return bool(get_settings().get("developer_mode", False))
