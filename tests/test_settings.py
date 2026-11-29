"""settings.json persistence: legacy keys are stripped once and stay gone."""

from __future__ import annotations

import json
import logging

from arenamcp import settings as settings_module
from arenamcp.settings import Settings, _migrate_settings

LEGACY = {
    "backend": "ollama",
    "ollama_url": "http://ollama:11434",
    "api_key": "sk-old-provider",
    "known_backends": ["ollama", "proxy"],
    # The removed conversation mode.
    "conversation_mode": "conversation",
    "conversation_verbosity": "balanced",
    "conversation_cooldown_seconds": 90,
    # The dev-only local backend (create_backend is online-only).
    "local_url": "http://localhost:8000/v1",
    "local_model": "qwen",
    # The removed native Mac autopilot's vision model.
    "autopilot_vision_model": "glm-5.3-flash",
    "autopilot_vision_url": "http://10.0.0.10:8444/v1/",
    "autopilot_vision_api_key": "sk-vision",
    # The desktop runtime's removed restart-detector baseline.
    "config_mtimes": {"C:/MTGA": {"BepInEx.cfg": 1.0}},
}


def test_migration_strips_legacy_keys_and_the_app_stays_online():
    data = {**LEGACY, "mode": "local", "voice": "af_heart"}
    assert _migrate_settings(data) == set(LEGACY)
    assert data == {"mode": "local", "voice": "af_heart"}
    assert _migrate_settings(data) == set()  # nothing left to strip


def test_stripped_keys_do_not_come_back_from_disk(caplog):
    # save() merges on-disk keys this session did not set; it used to copy
    # the just-stripped keys straight back, so they returned in memory and
    # on disk and the "Migrated settings" save repeated every start.
    path = settings_module.SETTINGS_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({**LEGACY, "voice": "af_heart", "license_key": "sk-kept"}))

    with caplog.at_level(logging.INFO, logger="arenamcp.settings"):
        first = Settings()
    assert "Migrated settings" in caplog.text
    on_disk = json.loads(path.read_text())
    assert not set(LEGACY) & (set(on_disk) | set(first._data))
    assert (on_disk["voice"], on_disk["license_key"]) == ("af_heart", "sk-kept")
    assert first.get("mode") == "online"

    first.set("voice", "am_adam")  # a later save in the same session
    assert not set(LEGACY) & (set(json.loads(path.read_text())) | set(first._data))

    caplog.clear()
    with caplog.at_level(logging.INFO, logger="arenamcp.settings"):
        second = Settings()
    assert "Migrated settings" not in caplog.text
    assert second.get("voice") == "am_adam" and second.get("license_key") == "sk-kept"


def test_other_process_voice_save_does_not_restore_old_speech_mode():
    engine = Settings()
    engine.set("autoplay_speech", "actions")
    desktop = Settings()
    desktop.set("autoplay_speech", "commentary")
    desktop.set("speech_speed", 1.5)
    engine.set("voice", "am_onyx")
    reloaded = Settings()
    assert reloaded.get("autoplay_speech") == "commentary"
    assert reloaded.get("speech_speed") == 1.5
    assert reloaded.get("voice") == "am_onyx"


def test_concurrent_saves_do_not_collide_on_temp_file():
    import threading

    s1 = Settings()
    s2 = Settings()
    errors: list[Exception] = []

    def writer(mgr: Settings, prefix: str) -> None:
        try:
            for i in range(25):
                mgr.set(f"{prefix}_{i % 3}", i)
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    t1 = threading.Thread(target=writer, args=(s1, "alpha"))
    t2 = threading.Thread(target=writer, args=(s2, "beta"))
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    assert not errors
    reloaded = json.loads(settings_module.SETTINGS_FILE.read_text())
    assert reloaded["alpha_0"] in range(25)
    assert reloaded["beta_0"] in range(25)


def test_legacy_muted_preference_migrates_to_zero_volume():
    path = settings_module.SETTINGS_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"muted": True, "commentary_muted": True, "voice_volume": 0.9}))

    migrated = Settings()
    assert migrated.get("muted") is False
    assert migrated.get("commentary_muted") is False
    assert migrated.get("voice_volume") == 0.0
    on_disk = json.loads(path.read_text())
    assert (on_disk["muted"], on_disk["voice_volume"]) == (False, 0.0)

    # Opposite control: unmuted user keeps their saved volume untouched.
    path.write_text(json.dumps({"muted": False, "voice_volume": 0.7}))
    unmuted = Settings()
    assert unmuted.get("muted") is False
    assert unmuted.get("voice_volume") == 0.7


def test_legacy_chatterbox_keys_and_provider_migrate_to_kokoro(caplog):
    path = settings_module.SETTINGS_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    legacy_cb = {
        "tts_provider": "chatterbox_remote",
        "chatterbox_fallback_to_kokoro": True,
        "chatterbox_direct_url": "http://198.51.100.10:18767",
        "commentary_chatterbox_analyst": "mira",
        "commentary_chatterbox_pair": "mira|atlas",
        "chatterbox_speed": 1.25,
        "chatterbox_local_python": "/tmp/py",
        "chatterbox_model_dir": "/tmp/model",
        "chatterbox_model_revision": "abc",
        "chatterbox_device": "cpu",
        "chatterbox_server_url": "https://api.mtgacoach.com/v1/chatterbox/speech",
        "chatterbox_key_file": "/tmp/key",
        "chatterbox_voice": "atlas",
        "chatterbox_voice_override": "mira",
        "speech_server_chatterbox": True,
        "voice": "af_heart",
    }
    path.write_text(json.dumps(legacy_cb))

    with caplog.at_level(logging.INFO, logger="arenamcp.settings"):
        migrated = Settings()

    assert migrated.get("tts_provider") == "kokoro"
    assert migrated.get("voice") == "af_heart"
    on_disk = json.loads(path.read_text())
    assert on_disk["tts_provider"] == "kokoro"
    for key in legacy_cb:
        if key not in ("tts_provider", "voice"):
            assert key not in on_disk
            assert key not in migrated._data

    # Runtime get/set also keep tts_provider normalized to kokoro.
    migrated.set("tts_provider", "chatterbox_remote")
    assert migrated.get("tts_provider") == "kokoro"
    assert json.loads(path.read_text())["tts_provider"] == "kokoro"

    # Opposite control: a clean Kokoro config does not trigger provider migration.
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="arenamcp.settings"):
        clean = Settings()
    assert "Migrated tts_provider" not in caplog.text
    assert clean.get("tts_provider") == "kokoro"
