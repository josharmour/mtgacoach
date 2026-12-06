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

    b_openai = create_backend(
        {
            "provider": "openai_compatible",
            "api_base_url": "https://openrouter.ai/api/v1",
            "api_key": "sk-or-test",
            "api_model": "google/gemini-2.5-flash",
        }
    )
    assert b_openai.provider_name == "OpenAI-Compatible API"
    assert b_openai.model == "google/gemini-2.5-flash"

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


def test_coach_engine_emits_advice_from_mock_backend() -> None:
    advice_received: list[str] = []

    class _FakeBackend(LLMBackend):
        def chat(self, system_prompt: str, user_prompt: str, *, max_tokens: int = 260) -> str:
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

    app = QApplication.instance() or QApplication([])
    assert app is not None
    win = MainWindow()
    assert "MTGA Coach Open" in win.windowTitle()
    win.close()
