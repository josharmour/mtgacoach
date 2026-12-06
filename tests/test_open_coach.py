"""Unit tests for MTGA Coach Open (log parsing, BYO models, Patreon handoff, GUI)."""

from __future__ import annotations

import io
import json
from pathlib import Path

from arenamcp.coach import CoachEngine
from arenamcp.gamestate import GameState, create_game_state_handler
from arenamcp.llm_backend import LLMBackend, create_backend, list_ollama_models
from arenamcp.parser import LogParser
from arenamcp.settings import SettingsManager, reset_settings
from arenamcp.subscription import check_subscription, download_pro_installer


def test_gamestate_tracks_log_events_and_formats_summary() -> None:
    gs = GameState()
    parser = LogParser()
    handler = create_game_state_handler(gs)
    parser.register_handler("MatchGameRoomStateChangedEvent", handler)
    parser.register_handler("GreToClientEvent", handler)

    room_chunk = (
        "[UnityCrossThreadLogger]MatchGameRoomStateChangedEvent\n"
        + json.dumps(
            {
                "matchGameRoomStateChangedEvent": {
                    "gameRoomInfo": {
                        "gameRoomConfig": {
                            "matchId": "match-1",
                            "reservedPlayers": [
                                {"systemSeatId": 1, "playerName": "Alice"},
                                {"systemSeatId": 2, "playerName": "Bob"},
                            ],
                        }
                    }
                }
            }
        )
        + "\n"
    )
    gre_chunk = (
        "[UnityCrossThreadLogger]GreToClientEvent\n"
        + json.dumps(
            {
                "greToClientEvent": {
                    "greToClientMessages": [
                        {
                            "type": "GREMessageType_GameStateMessage",
                            "systemSeatIds": [1],
                            "gameStateMessage": {
                                "gameStateId": 7,
                                "players": [
                                    {"systemSeatNumber": 1, "lifeTotal": 18},
                                    {"systemSeatNumber": 2, "lifeTotal": 15},
                                ],
                                "turnInfo": {
                                    "turnNumber": 3,
                                    "activePlayer": 1,
                                    "priorityPlayer": 1,
                                    "phase": "Phase_Main1",
                                },
                                "zones": [
                                    {"zoneId": 10, "type": "ZoneType_Hand"},
                                    {"zoneId": 20, "type": "ZoneType_Battlefield"},
                                ],
                                "gameObjects": [
                                    {
                                        "instanceId": 101,
                                        "grpId": 1001,
                                        "name": "Lightning Bolt",
                                        "ownerSeatId": 1,
                                        "controllerSeatId": 1,
                                        "zoneId": 10,
                                    },
                                    {
                                        "instanceId": 102,
                                        "grpId": 1002,
                                        "name": "Monastery Swiftspear",
                                        "ownerSeatId": 1,
                                        "controllerSeatId": 1,
                                        "zoneId": 20,
                                        "power": {"value": 1},
                                        "toughness": {"value": 2},
                                    },
                                ],
                            },
                        }
                    ]
                }
            }
        )
        + "\n"
    )
    parser.process_chunk(room_chunk + gre_chunk)

    snap = gs.get_snapshot()
    assert snap["match_id"] == "match-1"
    assert snap["you"]["life"] == 18
    assert snap["opponent"]["life"] == 15
    assert snap["you"]["hand"][0]["name"] == "Lightning Bolt"
    assert snap["you"]["battlefield"][0]["name"] == "Monastery Swiftspear"
    summary = gs.format_board_summary()
    assert "Lightning Bolt" in summary
    assert "Monastery Swiftspear 1/2" in summary


def test_gamestate_resolves_numeric_gre_loc_id_and_omitted_controller(monkeypatch) -> None:
    from arenamcp.card_db import CardInfo

    class _FakeCardDB:
        def get_card_by_arena_id(self, grp_id: int) -> CardInfo | None:
            if grp_id == 67106:
                return CardInfo(name="Karn, Scion of Urza", type_line="Legendary Planeswalker — Karn")
            return None

    monkeypatch.setattr("arenamcp.gamestate.get_card_database", lambda: _FakeCardDB())

    gs = GameState()
    gs.apply_gre_event(
        {
            "greToClientEvent": {
                "greToClientMessages": [
                    {
                        "type": "GREMessageType_GameStateMessage",
                        "systemSeatIds": [1],
                        "gameStateMessage": {
                            "players": [
                                {"systemSeatNumber": 1, "lifeTotal": 20},
                                {"systemSeatNumber": 2, "lifeTotal": 20},
                            ],
                            "turnInfo": {"turnNumber": 1, "priorityPlayer": 1, "phase": "Phase_Main1"},
                            "zones": [{"zoneId": 10, "type": "ZoneType_Hand"}],
                            "gameObjects": [
                                {
                                    "instanceId": 201,
                                    "grpId": 67106,
                                    "name": 541289,
                                    "ownerSeatId": 1,
                                    "zoneId": 10,
                                }
                            ],
                        },
                    }
                ]
            }
        }
    )

    snap = gs.get_snapshot()
    assert len(snap["you"]["hand"]) == 1
    assert snap["you"]["hand"][0]["name"] == "Karn, Scion of Urza"
    assert snap["you"]["hand"][0]["type_line"] == "Legendary Planeswalker — Karn"
    assert "Karn, Scion of Urza" in gs.format_board_summary()


def test_byo_model_backends_and_ollama_discovery(monkeypatch, tmp_path: Path) -> None:
    reset_settings()
    sm = SettingsManager(tmp_path / "settings.json")
    sm.set("provider", "ollama")
    sm.set("ollama_model", "llama3.1:8b")
    monkeypatch.setattr("arenamcp.llm_backend.get_settings", lambda: sm)

    b_ollama = create_backend()
    assert b_ollama.provider_name == "Ollama"
    assert b_ollama.model == "llama3.1:8b"
    assert b_ollama.base_url == "http://localhost:11434/v1"

    # Third-party cloud API providers fall back to local Ollama.
    b_fallback = create_backend({"provider": "openai_compatible"})
    assert b_fallback.provider_name == "Ollama"
    assert b_fallback.base_url == "http://localhost:11434/v1"

    b_patreon = create_backend({"provider": "mtgacoach", "license_key": "sk-patron-1"})
    assert b_patreon.model == "current"
    assert b_patreon.base_url == "https://api.mtgacoach.com/v1"

    class _FakeResp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(
        "urllib.request.urlopen",
        lambda req, timeout=3.0: _FakeResp(
            json.dumps({"models": [{"name": "qwen3:8b"}, {"name": "llama3.1:8b"}]}).encode("utf-8")
        ),
    )
    assert list_ollama_models() == ["qwen3:8b", "llama3.1:8b"]

    # oMLX / OpenAI-compatible local server fallback when /api/tags is unavailable
    def fake_omlx_open(req, timeout=3.0):
        if req.full_url.endswith("/api/tags"):
            raise OSError("404")
        return _FakeResp(json.dumps({"data": [{"id": "qwen3-omlx-8b"}]}).encode("utf-8"))

    monkeypatch.setattr("urllib.request.urlopen", fake_omlx_open)
    assert list_ollama_models("http://localhost:8000/v1") == ["qwen3-omlx-8b"]


def test_coach_engine_emits_advice_from_mock_backend() -> None:
    advice_received: list[str] = []

    class _FakeBackend(LLMBackend):
        def chat(self, system_prompt: str, user_prompt: str, *, max_tokens: int = 2048) -> str:
            return "Cast Lightning Bolt targeting the opponent's creature."

    engine = CoachEngine(
        on_advice=advice_received.append,
        backend=_FakeBackend(base_url="http://localhost:11434/v1", model="qwen3:8b"),
    )
    engine.game_state.apply_gre_event(
        {
            "greToClientEvent": {
                "greToClientMessages": [
                    {
                        "type": "GREMessageType_GameStateMessage",
                        "systemSeatIds": [1],
                        "gameStateMessage": {
                            "turnInfo": {"turnNumber": 2, "priorityPlayer": 1, "phase": "Phase_Main1"}
                        },
                    }
                ]
            }
        }
    )
    out = engine.request_advice(force=True)
    assert "Lightning Bolt" in out
    assert advice_received == [out]
    engine._last_trigger_key = (2, 1, "Phase_Main1", "")
    engine.set_backend(_FakeBackend(base_url="http://localhost:11434/v1", model="qwen3.8"))
    assert engine._last_trigger_key is None


def test_llm_backend_thinking_budget_and_truncation(monkeypatch) -> None:
    import pytest

    class _FakeResp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    seen_payloads: list[dict] = []

    def fake_ok(req, timeout=90.0):
        seen_payloads.append(json.loads(req.data.decode("utf-8")))
        return _FakeResp(
            json.dumps(
                {
                    "choices": [
                        {
                            "finish_reason": "stop",
                            "message": {
                                "content": "<think>internal reasoning</think>Play Mountain and pass."
                            },
                        }
                    ]
                }
            ).encode("utf-8")
        )

    monkeypatch.setattr("urllib.request.urlopen", fake_ok)
    backend = LLMBackend(base_url="http://localhost:11434/v1", model="qwen3.8-flash-next:125b-mlx")
    out = backend.chat("sys", "usr")
    assert seen_payloads[0]["max_tokens"] >= 1024
    assert out == "Play Mountain and pass."

    def fake_truncated(req, timeout=90.0):
        return _FakeResp(
            json.dumps(
                {
                    "choices": [
                        {
                            "finish_reason": "length",
                            "message": {"content": "", "reasoning": "ran out of budget"},
                        }
                    ]
                }
            ).encode("utf-8")
        )

    monkeypatch.setattr("urllib.request.urlopen", fake_truncated)
    with pytest.raises(RuntimeError, match="without producing an answer"):
        backend.chat("sys", "usr")


def test_patreon_subscription_check_and_pro_download(monkeypatch, tmp_path: Path) -> None:
    class _FakeResp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_open(req, timeout=10):
        if req.full_url.endswith("/v1/subscription/check"):
            return _FakeResp(
                json.dumps({"status": "active", "kind": "subscriber", "pro_access": True}).encode("utf-8")
            )
        return _FakeResp(b"FAKE-INSTALLER-PAYLOAD")

    monkeypatch.setattr("urllib.request.urlopen", fake_open)
    st = check_subscription("sk-patron-abc")
    assert st.is_valid is True
    assert st.pro_access is True

    downloaded = download_pro_installer("sk-patron-abc", tmp_path, lane="master", rid="win-x64")
    assert downloaded.name.endswith("-master-win-x64-Setup.exe")
    assert downloaded.read_bytes() == b"FAKE-INSTALLER-PAYLOAD"


def test_desktop_main_window_constructs_offscreen(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    monkeypatch.setenv("MTGACOACH_SKIP_ENGINE_START", "1")
    reset_settings()
    sm = SettingsManager(tmp_path / "settings.json")
    monkeypatch.setattr("arenamcp.desktop.main_window.get_settings", lambda: sm)

    from PySide6.QtWidgets import QApplication

    from arenamcp.desktop.main_window import MainWindow
    from arenamcp.desktop.settings_dialog import SettingsDialog

    app = QApplication.instance() or QApplication([])
    assert app is not None
    win = MainWindow()
    assert "MTGA Coach Open" in win.windowTitle()

    monkeypatch.setattr("arenamcp.desktop.settings_dialog.get_settings", lambda: sm)
    dlg = SettingsDialog(win)
    assert dlg.rb_ollama.isChecked()
    assert not hasattr(dlg, "rb_openai")
    dlg.close()
    win.close()
