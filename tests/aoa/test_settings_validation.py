"""Simple Kokoro speech choices, isolated setup, and previews that never save preferences."""

from unittest.mock import Mock

import pytest
from PySide6.QtWidgets import QCheckBox, QDialog, QDialogButtonBox, QLineEdit

from arenamcp.commentary.setup import SpeechSetup
from arenamcp.desktop import commentary_settings as ui


class Settings(dict):
    def set(self, key, value):
        self[key] = value


@pytest.fixture
def dialog(qapp, monkeypatch):
    monkeypatch.setattr(ui.qwen_public, "command", lambda: None)
    setup = SpeechSetup({"commentary_python": "", "commentary_aoa_source": ""}, True)
    monkeypatch.setattr(ui, "discover", lambda settings: setup)
    settings = Settings(
        tts_provider="kokoro",
        commentary_persona="esports",
        muted=True,
    )
    session = Mock()
    widget = ui.CommentarySettingsDialog(settings, session)
    yield widget, settings, session
    widget.close()


def test_simple_surface_has_no_chatterbox_or_manual_path_controls(dialog):
    widget, settings, session = dialog
    assert not hasattr(widget, "provider")
    assert not widget.findChildren(QLineEdit)
    assert "Server Chatterbox" not in [w.text() for w in widget.findChildren(QCheckBox)]
    assert "Speech on" not in [w.text() for w in widget.findChildren(QCheckBox)]
    assert widget.mode.count() == 2
    assert widget.style.count() == 2
    assert {widget.style.itemText(i) for i in range(2)} == {"Hype", "Technical"}
    # Legacy muted=True without explicit voice_volume opens at 0% (silent) and unmutes on save.
    assert widget.volume.value() == 0
    assert widget._apply()
    assert settings["tts_provider"] == "kokoro"
    assert settings["muted"] is False
    assert settings["voice_volume"] == 0.0
    session.set_speech_enabled.assert_called_once_with(True)


def test_legacy_chatterbox_preference_opens_cleanly_and_saves_kokoro(qapp, monkeypatch):
    monkeypatch.setattr(ui.qwen_public, "command", lambda: None)
    setup = SpeechSetup({"commentary_python": "", "commentary_aoa_source": ""}, True)
    monkeypatch.setattr(ui, "discover", lambda settings: setup)
    settings = Settings(tts_provider="chatterbox_remote", voice="bf_emma", voice_volume=0.8)
    session = Mock()
    widget = ui.CommentarySettingsDialog(settings, session)
    try:
        assert widget.voice.currentData() == "bf_emma"
        widget.findChild(QDialogButtonBox).button(QDialogButtonBox.Save).click()
        assert widget.result() == QDialog.Accepted
        assert settings["tts_provider"] == "kokoro"
        assert settings["voice"] == "bf_emma"
    finally:
        widget.close()


def test_preview_does_not_save_or_enable_speech(dialog):
    widget, settings, session = dialog
    before = dict(settings)
    widget.voice.setCurrentIndex(1)
    widget._preview()
    session.preview_voice.assert_called_once()
    assert session.preview_voice.call_args.args[0]["voice"] == widget.voice.currentData()
    assert settings == before
    session.set_speech_enabled.assert_not_called()


def test_cancel_preserves_all_settings(dialog):
    widget, settings, session = dialog
    before = dict(settings)
    widget.mode.setCurrentIndex(widget.mode.findData("commentary"))
    widget.volume.setValue(45)
    widget.reject()
    assert settings == before and not session.mock_calls


def test_speed_default_preview_save_and_reopen(dialog):
    widget, settings, session = dialog
    assert widget.speed.currentData() == 1.5
    before = dict(settings)
    widget.speed.setCurrentIndex(widget.speed.findData(1.75))
    widget._preview()
    assert session.preview_voice.call_args.args[0]["speech_speed"] == 1.75
    assert settings == before
    assert widget._apply()
    session.set_speech_speed.assert_called_once_with(1.75)
    reopened = ui.CommentarySettingsDialog(settings, session)
    assert reopened.speed.currentData() == 1.75
    reopened.close()


@pytest.mark.parametrize("style", ui.PERSONAS)
def test_two_role_style_pair_preview_and_save(dialog, style):
    widget, settings, session = dialog
    widget.mode.setCurrentIndex(1)
    widget.style.setCurrentIndex(widget.style.findData(style))
    widget.voice.setCurrentIndex(widget.voice.findData("bf_emma"))
    widget.analyst.setCurrentIndex(widget.analyst.findData("bm_fable"))
    before = dict(settings)
    widget._preview()
    options = session.preview_voice.call_args.args[0]
    assert options["commentary_kokoro_pair"] == "bf_emma|bm_fable"
    assert options["commentary_persona"] == style and options["commentary_speakers"] == 2
    assert settings == before
    assert widget._apply()
    assert settings["commentary_speakers"] == 2
    reopened = ui.CommentarySettingsDialog(settings, session)
    assert (reopened.voice.currentData(), reopened.analyst.currentData()) == ("bf_emma", "bm_fable")
    assert reopened.style.currentData() == style
    reopened.close()


def test_announcers_include_player_cards_without_a_switch(dialog):
    widget, settings, session = dialog
    settings["commentary_private_information"] = False  # Legacy preference.
    widget.mode.setCurrentIndex(widget.mode.findData("commentary"))
    assert widget._apply()
    assert session.configure_commentary.call_args.args[0]["private_information"] is True
    assert ui.CommentaryConfig.from_settings(settings).private_information
    assert not hasattr(widget, "private")


def test_kokoro_custom_role_voices_preview_save_and_reopen(dialog):
    from arenamcp.commentary.voices import voice_pair

    widget, settings, session = dialog
    widget.mode.setCurrentIndex(widget.mode.findData("commentary"))
    assert widget.voice.count() == 28 and widget.analyst.count() == 27
    widget.voice.setCurrentIndex(widget.voice.findData("bf_emma"))
    widget.analyst.setCurrentIndex(widget.analyst.findData("bm_fable"))
    widget._preview()
    assert voice_pair(session.preview_voice.call_args.args[0]) == ("bf_emma", "bm_fable")
    assert not settings.get("commentary_kokoro_pair")
    widget._apply()
    reopened = ui.CommentarySettingsDialog(settings, session)
    assert (reopened.voice.currentData(), reopened.analyst.currentData()) == ("bf_emma", "bm_fable")
    reopened.voice.setCurrentIndex(reopened.voice.findData("bm_fable"))
    assert reopened.analyst.findData("bm_fable") == -1
    assert voice_pair(reopened._values()) == ("bm_fable", reopened.analyst.currentData())
    reopened.close()


def test_local_pair_preview_save_with_player_cards(dialog):
    from arenamcp.commentary import qwen_public

    widget, settings, session = dialog
    widget._local_ready(True)
    widget.mode.setCurrentIndex(widget.mode.findData("commentary"))
    widget.public_voice.setCurrentIndex(widget.public_voice.findData(qwen_public.PROVIDER))
    before = settings.copy()
    widget._preview()
    options = session.preview_voice.call_args.args[0]
    assert qwen_public.selected(options) and widget.speed_label.text() == "Target pace"
    assert settings == before and widget.voice.isHidden() and widget.analyst.isHidden()
    widget._apply()
    assert qwen_public.selected(settings)
    assert widget._expressive()
    widget.mode.setCurrentIndex(widget.mode.findData("actions"))
    assert widget.public_voice.isHidden() and not qwen_public.selected(widget._values())


def test_dialog_accepts_real_settings_instance_with_in_memory_muted(qapp, monkeypatch, tmp_path):
    from arenamcp.settings import Settings as RealSettings

    monkeypatch.setattr("arenamcp.settings.SETTINGS_FILE", tmp_path / "settings.json")
    monkeypatch.setattr(ui.qwen_public, "command", lambda: None)
    setup = SpeechSetup({"commentary_python": "", "commentary_aoa_source": ""}, True)
    monkeypatch.setattr(ui, "discover", lambda settings: setup)
    real = RealSettings()
    real._data.pop("voice_volume", None)
    real._data["muted"] = True
    session = Mock()
    widget = ui.CommentarySettingsDialog(real, session)
    try:
        assert widget.volume.value() == 0
        assert widget._apply()
        assert real.get("muted") is False
        assert real.get("voice_volume") == 0.0
    finally:
        widget.close()
