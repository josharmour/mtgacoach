"""Two roles, Kokoro voice choices, factual style variants, and sequential delivery."""

import time
from dataclasses import replace
from unittest.mock import Mock

import pytest
from test_controller import Tts

from arenamcp.commentary.config import PERSONAS, CommentaryConfig
from arenamcp.commentary.contracts import Evidence
from arenamcp.commentary.events import ObservationAdapter
from arenamcp.commentary.headless import deterministic
from arenamcp.commentary.voices import VoicePairUnavailable, pair_options, voice_pair
from arenamcp.desktop.commentary_controller import CommentaryController


def observed(kind="action_observed"):
    state = {"match_id": "duo", "game_number": 1, "turn_info": {"turn_number": 4}, "zones": {}, "players": []}
    obs = ObservationAdapter().project(state, True)
    event = Evidence(
        "public-cast",
        kind,
        obs.source_sequence,
        obs.snapshot_id,
        seat=1,
        received_at=time.monotonic(),
        payload={"name": "Bear", "to_zone": "battlefield"},
    )
    return state, replace(obs, events=(event,))


def test_automatic_and_custom_kokoro_pairs():
    assert voice_pair({"tts_provider": "kokoro", "voice": "am_adam"}) == ("am_adam", "af_heart")
    assert voice_pair({"tts_provider": "kokoro", "voice": "af_heart"}) == ("af_heart", "am_adam")
    assert voice_pair({"commentary_kokoro_pair": "bf_emma|bm_fable"}) == ("bf_emma", "bm_fable")
    # Legacy chatterbox setting still resolves to Kokoro pair cleanly.
    assert voice_pair({"tts_provider": "chatterbox_remote", "voice": "am_adam"}) == ("am_adam", "af_heart")


@pytest.mark.parametrize("bad_pair", ["invented|af_heart", "am_adam|am_adam", "am_adam"])
def test_pair_selection_must_be_distinct_and_supported_kokoro_voices(bad_pair):
    with pytest.raises(VoicePairUnavailable):
        voice_pair({"tts_provider": "kokoro", "commentary_kokoro_pair": bad_pair})
    assert all(
        "invented" not in label
        for _, label, _ in pair_options({"tts_provider": "kokoro", "voice": "am_adam"})
    )


@pytest.mark.parametrize("kind", ["action_observed", "spell_resolved", "land_drop"])
def test_routine_fallback_is_one_natural_call_without_filler(kind):
    state, observation = observed(kind)
    for style in PERSONAS:
        lines = deterministic(observation, CommentaryConfig(mode="commentary", persona=style))
        if kind in {"spell_resolved", "land_drop"}:
            assert not lines  # Wait for useful analysis instead of reading routine logs.
            continue
        assert len(lines) == 1
        assert "Bear" in lines[0].text
        assert "Resolution confirmed" not in lines[0].text
        assert "played as a land" not in lines[0].text
        assert "casting player" not in lines[0].text
        assert "Player 1" not in lines[0].text


def paired(observation, config):
    first = replace(deterministic(observation, config)[0], event_bound=False)
    return first, replace(
        first,
        utterance_id=first.utterance_id + ":analyst",
        role="color_analyst",
        text="Its outcome is still unknown.",
        anchor_id=first.utterance_id,
    )


@pytest.mark.parametrize("end", ["finished", "failed", "mode", "mute", "game", "expired"])
def test_generated_exchange_uses_distinct_voices_and_depends_on_delivery(qapp, monkeypatch, end):
    settings = {
        "tts_provider": "kokoro",
        "autoplay_speech": "commentary",
        "speech_speed": 1.5,
        "voice": "am_adam",
    }
    monkeypatch.setattr("arenamcp.desktop.commentary_controller.get_settings", lambda: settings)
    tts, sent = Tts(), []
    c = CommentaryController(tts, sent.append, lambda _: None)
    state, obs = observed()
    c.observe(state)
    first, second = paired(obs, c.config)
    if end == "expired":
        second = replace(second, expires_at=time.monotonic() - 1)
    c.proposal(first.to_wire(), public_only=True)
    c.proposal(second.to_wire(), public_only=True)
    assert tts.request_speech.call_count == 1
    assert tts.request_speech.call_args.kwargs["voice_id"] == "am_adam"
    assert tts.request_speech.call_args.kwargs["speed"] == 1.5
    if end == "mode":
        c.configure(CommentaryConfig(mode="actions").to_wire())
    elif end == "mute":
        c.arbiter.set_muted(True)
    elif end == "game":
        c.observe(dict(state, game_number=2))
    else:
        tts.speechStatus.emit(first.utterance_id, "started")
        tts.speechStatus.emit(first.utterance_id, "failed" if end == "failed" else "finished")
    assert tts.request_speech.call_count == (2 if end == "finished" else 1)
    if end == "finished":
        assert tts.request_speech.call_args.kwargs["voice_id"] == "af_heart"
        assert tts.request_speech.call_args.kwargs["speed"] == 1.5
    c.close()


def test_pair_preview_is_ordered_preserves_mute_and_ignores_advice_voice(qapp, monkeypatch):
    settings = {
        "tts_provider": "kokoro",
        "muted": True,
        "autoplay_speech": "commentary",
        "voice": "am_adam",
    }
    monkeypatch.setattr("arenamcp.desktop.commentary_controller.get_settings", lambda: settings)
    tts = Tts()
    c = CommentaryController(tts, Mock(), Mock())
    c.preview(dict(settings, commentary_kokoro_pair="bf_emma|bm_fable", commentary_persona="pro_tour"))
    assert tts.request_speech.call_count == 1
    first = tts.request_speech.call_args.kwargs
    assert first["voice_id"] == "bf_emma" and first["text"].endswith("?")
    assert first["excitement"] == "normal"
    tts.speechStatus.emit(first["speech_id"], "started")
    tts.speechStatus.emit(first["speech_id"], "finished")
    second = tts.request_speech.call_args.kwargs
    assert tts.request_speech.call_count == 2 and second["voice_id"] == "bm_fable"
    tts.speechStatus.emit(second["speech_id"], "started")
    tts.speechStatus.emit(second["speech_id"], "finished")
    assert not c.preview_settings and c.arbiter.muted and settings["muted"]
    c.close()


def test_invalid_pair_fails_cleanly_and_recovers_when_corrected(qapp, monkeypatch):
    settings = {
        "tts_provider": "kokoro",
        "autoplay_speech": "commentary",
        "commentary_kokoro_pair": "invented|af_heart",
    }
    monkeypatch.setattr("arenamcp.desktop.commentary_controller.get_settings", lambda: settings)
    tts, sent = Tts(), []
    c = CommentaryController(tts, sent.append, Mock())
    state, obs = observed()
    c.observe(state)
    first, second = paired(obs, c.config)
    c.proposal(first.to_wire(), public_only=True)
    assert not tts.request_speech.called
    assert sent[-1]["state"] == "failed"
    settings["commentary_kokoro_pair"] = "am_adam|af_heart"
    # A new exchange can recover once valid; the failed one is not replayed.
    first = replace(first, utterance_id="recovered")
    second = replace(second, utterance_id="recovered:analyst", anchor_id=first.utterance_id)
    c.proposal(first.to_wire(), public_only=True)
    c.proposal(second.to_wire(), public_only=True)
    tts.speechStatus.emit(first.utterance_id, "started")
    tts.speechStatus.emit(first.utterance_id, "finished")
    assert [call.kwargs["voice_id"] for call in tts.request_speech.call_args_list] == [
        "am_adam",
        "af_heart",
    ]
    c.close()
