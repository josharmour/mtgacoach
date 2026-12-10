"""Unit tests for MTGA Coach Open (Shared Coaching Core, BYO models, Patreon handoff, GUI)."""

from __future__ import annotations

import http.server
import io
import json
import threading
from pathlib import Path

from arenamcp.board_assessment import assess as assess_board
from arenamcp.card_db import CardInfo
from arenamcp.coach import CoachEngine
from arenamcp.gamestate import GameState, create_game_state_handler
from arenamcp.llm_backend import (
    MTGACOACH_MTGA_STRATEGIC_MODEL,
    MTGACOACH_ONLINE_MODEL,
    MTGACOACH_ONLINE_URL,
    MTGACOACH_STRATEGIC_MODEL,
    LLMBackend,
    create_backend,
    list_ollama_models,
    strip_thinking_blocks,
)
from arenamcp.open_coach import (
    OpenCoachSession,
    build_coach_snapshot,
    build_ui_snapshot,
    format_board_summary,
)
from arenamcp.outlook import outlook as compute_outlook
from arenamcp.settings import SettingsManager, reset_settings
from arenamcp.subscription import check_subscription, download_pro_installer


def test_gamestate_tracks_log_events_and_formats_summary(monkeypatch) -> None:
    class _FakeCardDB:
        def get_card_by_arena_id(self, grp_id: int) -> CardInfo | None:
            cards = {
                1001: CardInfo(
                    name="Lightning Bolt",
                    type_line="Instant",
                    mana_cost="{R}",
                    oracle_text="Lightning Bolt deals 3 damage to any target.",
                ),
                1002: CardInfo(
                    name="Monastery Swiftspear",
                    type_line="Creature — Human Monk",
                    mana_cost="{R}",
                    oracle_text="Haste\nProwess",
                ),
            }
            return cards.get(grp_id)

        def get_ability_text(self, grp_id: int) -> str:
            return ""

    monkeypatch.setattr("arenamcp.card_lookup.get_card_database", lambda: _FakeCardDB())

    session = OpenCoachSession(backend=LLMBackend(base_url="http://localhost:11434/v1", model="qwen3:8b"))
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
                                    {
                                        "zoneId": 10,
                                        "type": "ZoneType_Hand",
                                        "ownerSeatId": 1,
                                        "objectInstanceIds": [101],
                                    },
                                    {
                                        "zoneId": 20,
                                        "type": "ZoneType_Battlefield",
                                        "objectInstanceIds": [102],
                                    },
                                ],
                                "gameObjects": [
                                    {
                                        "instanceId": 101,
                                        "grpId": 1001,
                                        "ownerSeatId": 1,
                                        "controllerSeatId": 1,
                                        "zoneId": 10,
                                    },
                                    {
                                        "instanceId": 102,
                                        "grpId": 1002,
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
    session.parser.process_chunk(room_chunk + gre_chunk)

    coach_snap = build_coach_snapshot(session.game_state)
    ui_snap = build_ui_snapshot(coach_snap)
    assert ui_snap["match_id"] == "match-1"
    assert ui_snap["you"]["life"] == 18
    assert ui_snap["opponent"]["life"] == 15
    assert ui_snap["you"]["hand"][0]["name"] == "Lightning Bolt"
    assert "3 damage" in ui_snap["you"]["hand"][0]["oracle_text"]
    assert ui_snap["you"]["battlefield"][0]["name"] == "Monastery Swiftspear"

    summary = format_board_summary(coach_snap)
    assert "Lightning Bolt" in summary
    assert "Monastery Swiftspear 1/2" in summary

    assessment = assess_board(coach_snap)
    assert assessment is not None
    out = compute_outlook(assessment)
    assert 0 <= out["pct"] <= 100
    assert out["label"]


def test_gamestate_resolves_numeric_gre_loc_id_and_omitted_controller(monkeypatch) -> None:
    class _FakeCardDB:
        def get_card_by_arena_id(self, grp_id: int) -> CardInfo | None:
            if grp_id == 67106:
                return CardInfo(name="Karn, Scion of Urza", type_line="Legendary Planeswalker — Karn")
            return None

        def get_ability_text(self, grp_id: int) -> str:
            return ""

    monkeypatch.setattr("arenamcp.card_lookup.get_card_database", lambda: _FakeCardDB())

    gs = GameState()
    handler = create_game_state_handler(gs)
    handler(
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
                            "zones": [
                                {
                                    "zoneId": 10,
                                    "type": "ZoneType_Hand",
                                    "ownerSeatId": 1,
                                    "objectInstanceIds": [201],
                                }
                            ],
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

    coach_snap = build_coach_snapshot(gs)
    ui_snap = build_ui_snapshot(coach_snap)
    assert len(ui_snap["you"]["hand"]) == 1
    assert ui_snap["you"]["hand"][0]["name"] == "Karn, Scion of Urza"
    assert ui_snap["you"]["hand"][0]["type_line"] == "Legendary Planeswalker — Karn"
    assert "Karn, Scion of Urza" in format_board_summary(coach_snap)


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
    assert b_ollama.prompt_profile == "local_compact"

    # Third-party cloud API providers fall back to local Ollama.
    b_fallback = create_backend({"provider": "openai_compatible"})
    assert b_fallback.provider_name == "Ollama"
    assert b_fallback.base_url == "http://localhost:11434/v1"

    b_patreon = create_backend({"provider": "mtgacoach", "license_key": "sk-patron-1"})
    assert b_patreon.model == MTGACOACH_ONLINE_MODEL
    assert b_patreon.base_url == MTGACOACH_ONLINE_URL
    assert b_patreon.prompt_profile == "hosted_full"

    # Explicit user override of prompt profile works in both directions.
    b_full_local = create_backend({"provider": "ollama", "prompt_profile": "full"})
    assert b_full_local.prompt_profile == "hosted_full"
    b_compact_patreon = create_backend(
        {"provider": "mtgacoach", "license_key": "sk-patron-1", "prompt_profile": "compact"}
    )
    assert b_compact_patreon.prompt_profile == "local_compact"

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


def test_open_coach_session_emits_advice_and_answers_questions(monkeypatch) -> None:
    advice_received: list[str] = []
    seen_prompts: list[str] = []

    class _FakeCardDB:
        def get_card_by_arena_id(self, grp_id: int) -> CardInfo | None:
            cards = {
                1001: CardInfo(
                    name="Lightning Bolt",
                    type_line="Instant",
                    mana_cost="{R}",
                    oracle_text="Lightning Bolt deals 3 damage to any target.",
                ),
                1002: CardInfo(
                    name="Mountain",
                    type_line="Basic Land — Mountain",
                    mana_cost="",
                    oracle_text="({T}: Add {R}.)",
                ),
            }
            return cards.get(grp_id)

        def get_ability_text(self, grp_id: int) -> str:
            return ""

    monkeypatch.setattr("arenamcp.card_lookup.get_card_database", lambda: _FakeCardDB())

    class _FakeBackend(LLMBackend):
        def chat(self, system_prompt: str, user_prompt: str, *, max_tokens: int = 2048) -> str:
            seen_prompts.append(user_prompt)
            if "what are my outs" in user_prompt.lower():
                return "Your main outs are Lightning Bolt and Chain Lightning."
            return "Cast Lightning Bolt targeting the opponent's creature."

    session = OpenCoachSession(
        on_advice=advice_received.append,
        backend=_FakeBackend(base_url="http://localhost:11434/v1", model="qwen3:8b"),
    )
    session.apply_gre_event(
        {
            "greToClientEvent": {
                "greToClientMessages": [
                    {
                        "type": "GREMessageType_GameStateMessage",
                        "systemSeatIds": [1],
                        "gameStateMessage": {
                            "players": [
                                {"systemSeatNumber": 1, "lifeTotal": 20},
                                {"systemSeatNumber": 2, "lifeTotal": 14},
                            ],
                            "turnInfo": {
                                "turnNumber": 2,
                                "activePlayer": 1,
                                "priorityPlayer": 1,
                                "phase": "Phase_Main1",
                            },
                            "zones": [
                                {
                                    "zoneId": 10,
                                    "type": "ZoneType_Hand",
                                    "ownerSeatId": 1,
                                    "objectInstanceIds": [101],
                                },
                                {
                                    "zoneId": 20,
                                    "type": "ZoneType_Battlefield",
                                    "objectInstanceIds": [102],
                                },
                            ],
                            "gameObjects": [
                                {
                                    "instanceId": 101,
                                    "grpId": 1001,
                                    "ownerSeatId": 1,
                                    "controllerSeatId": 1,
                                    "zoneId": 10,
                                },
                                {
                                    "instanceId": 102,
                                    "grpId": 1002,
                                    "ownerSeatId": 1,
                                    "controllerSeatId": 1,
                                    "zoneId": 20,
                                },
                            ],
                        },
                    }
                ]
            }
        }
    )
    out = session.request_advice(force=True)
    assert "Lightning Bolt" in out
    assert advice_received == [out]

    ans = session.ask_question("What are my outs?")
    assert "Chain Lightning" in ans
    assert advice_received[-1] == ans

    session._last_trigger_key = ("m1", 2, 1, "Phase_Main1", "", "", "new_turn")
    session.set_backend(_FakeBackend(base_url="http://localhost:11434/v1", model="qwen3.8"))
    assert session._last_trigger_key is None


def test_llm_backend_thinking_stripping_truncation_and_patreon_routing(monkeypatch) -> None:
    import urllib.error

    import pytest

    assert strip_thinking_blocks("<think>secret</think>Attack all.") == "Attack all."
    assert strip_thinking_blocks("<|channel>thought\nplan<channel|>Play Island.") == "Play Island."

    class _FakeResp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    seen_requests: list[tuple[dict, dict]] = []

    def fake_ok(req, timeout=90.0):
        payload = json.loads(req.data.decode("utf-8"))
        hdrs = {k.lower(): v for k, v in req.header_items()}
        seen_requests.append((payload, hdrs))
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
    local_backend = LLMBackend(base_url="http://localhost:11434/v1", model="qwen3.8-flash-next:125b-mlx")
    out = local_backend.chat("sys", "usr")
    assert seen_requests[0][0]["max_tokens"] >= 1024
    assert "thinking_token_budget" not in seen_requests[0][0]
    assert "x-mtgacoach-call-class" not in seen_requests[0][1]
    assert out == "Play Mountain and pass."

    # Patreon hosted routing: game_plan -> current-mtga-strategic with thinking ON & budget
    seen_requests.clear()
    patreon = LLMBackend(
        base_url=MTGACOACH_ONLINE_URL,
        model=MTGACOACH_ONLINE_MODEL,
        api_key="sk-patron-test",
        provider_name="MTGA Coach Custom Model",
        prompt_profile="hosted_full",
    )
    patreon.complete("sys", "plan", call_class="background.game_plan")
    gp_payload, gp_hdrs = seen_requests[-1]
    assert gp_payload["model"] == MTGACOACH_MTGA_STRATEGIC_MODEL
    assert gp_payload["thinking_token_budget"] == 768
    assert gp_payload["max_tokens"] >= 3500
    assert gp_payload["chat_template_kwargs"] == {"enable_thinking": True}
    assert gp_payload["priority"] == 10
    assert gp_hdrs["x-mtgacoach-call-class"] == "background.game_plan"

    # Patreon hosted routing: deck_playbook -> current-strategic with thinking ON
    patreon.complete("sys", "deck", call_class="background.deck_playbook", thinking_token_budget=1536)
    dp_payload, dp_hdrs = seen_requests[-1]
    assert dp_payload["model"] == MTGACOACH_STRATEGIC_MODEL
    assert dp_payload["thinking_token_budget"] == 1536
    assert dp_payload["chat_template_kwargs"] == {"enable_thinking": True}
    assert dp_hdrs["x-mtgacoach-call-class"] == "background.deck_playbook"

    # Local Ollama 400 fallback when response_format is rejected by an older local model
    attempts: list[dict] = []

    def fake_400_then_ok(req, timeout=90.0):
        body = json.loads(req.data.decode("utf-8"))
        attempts.append(body)
        if "response_format" in body:
            raise urllib.error.HTTPError(
                req.full_url, 400, "Bad Request", {}, io.BytesIO(b"unsupported response_format")
            )
        return _FakeResp(
            json.dumps(
                {"choices": [{"finish_reason": "stop", "message": {"content": '{"ok": true}'}}]}
            ).encode("utf-8")
        )

    monkeypatch.setattr("urllib.request.urlopen", fake_400_then_ok)
    res = local_backend.complete("sys", "usr", response_format={"type": "json_object"})
    assert res == '{"ok": true}'
    assert len(attempts) == 2
    assert "response_format" in attempts[0]
    assert "response_format" not in attempts[1]

    # Truncation when reasoning exhausts max_tokens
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
        local_backend.chat("sys", "usr")


def test_shared_core_strategy_and_compact_profile_without_pro_hooks() -> None:
    from arenamcp import caldera_breaker_strategy, coaching_hooks, laelia_strategy

    # Open ships zero Pro hook registrations.
    assert coaching_hooks.get_legal_moves_provider() is None
    assert coaching_hooks.get_engine_cast_gate() is None
    assert not hasattr(caldera_breaker_strategy, "combo_decision")
    assert not hasattr(laelia_strategy, "correct_pass")

    # Combo strategy advisory modules remain active in Open.
    assert callable(caldera_breaker_strategy.has_caldera_breaker_combo_catalog)
    assert callable(caldera_breaker_strategy.priority_note)
    assert callable(laelia_strategy.is_laelia_list)
    assert callable(laelia_strategy.priority_note)

    # local_compact profile drops raw GRE dumps while hosted_full keeps them.
    sample_state = {
        "turn": {"turn_number": 3, "active_player": 1, "priority_player": 1, "phase": "Phase_Main1"},
        "players": [
            {"seat_id": 1, "life_total": 20, "is_local": True},
            {"seat_id": 2, "life_total": 20, "is_local": False},
        ],
        "battlefield": [],
        "hand": [
            {
                "name": "Lightning Bolt",
                "type_line": "Instant",
                "mana_cost": "{R}",
                "oracle_text": "Lightning Bolt deals 3 damage to any target.",
                "instance_id": 10,
                "grp_id": 1001,
            }
        ],
        "graveyard": [],
        "stack": [],
        "exile": [],
        "command": [],
        "legal_actions": ["Cast Lightning Bolt"],
        "legal_actions_raw": [{"actionType": "ActionType_Cast", "instanceId": 10}],
        "raw_gre_events": [{"type": "GREMessageType_ActionsAvailableReq"}],
    }
    compact_coach = CoachEngine(
        backend=LLMBackend(
            base_url="http://localhost:11434/v1", model="qwen3:8b", prompt_profile="local_compact"
        )
    )
    full_coach = CoachEngine(
        backend=LLMBackend(
            base_url=MTGACOACH_ONLINE_URL,
            model=MTGACOACH_ONLINE_MODEL,
            api_key="sk-test",
            prompt_profile="hosted_full",
        )
    )
    compact_ctx = compact_coach._build_context(sample_state)
    full_ctx = full_coach._build_context(sample_state)
    assert "Lightning Bolt" in compact_ctx
    assert "Lightning Bolt" in full_ctx
    assert "LegalGRE" not in compact_ctx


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

    downloaded = download_pro_installer(
        "sk-patron-abc", tmp_path, lane="master", rid="win-x64", opener=fake_open
    )
    assert downloaded.name.endswith("-master-win-x64-Setup.exe")
    assert downloaded.read_bytes() == b"FAKE-INSTALLER-PAYLOAD"


def test_pro_download_strips_auth_on_cross_origin_redirect_and_keeps_same_origin(tmp_path: Path) -> None:
    payload = b"MZ-PRO-INSTALLER-PAYLOAD" * 64
    origin_a_requests: list[tuple[str, dict[str, str]]] = []
    origin_b_requests: list[tuple[str, dict[str, str]]] = []

    class OriginBHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def do_GET(self):
            hdrs = {k.lower(): v for k, v in self.headers.items()}
            origin_b_requests.append((self.path, hdrs))
            if "X-Amz-Signature=sig" not in self.path:
                self.send_response(403)
                self.end_headers()
                return
            if "authorization" in hdrs or "x-mtgacoach-redirect-safe" in hdrs:
                self.send_response(400)
                self.end_headers()
                self.wfile.write(b"InvalidArgument: Only one auth mechanism allowed")
                return
            self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    srv_b = http.server.ThreadingHTTPServer(("127.0.0.1", 0), OriginBHandler)
    port_b = srv_b.server_address[1]

    class OriginAHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def do_GET(self):
            hdrs = {k.lower(): v for k, v in self.headers.items()}
            origin_a_requests.append((self.path, hdrs))
            if self.path == "/v1/pro/download/master/win-x64":
                if hdrs.get("authorization") != "Bearer sk-patron-abc":
                    self.send_response(401)
                    self.end_headers()
                    return
                if hdrs.get("x-mtgacoach-redirect-safe") != "1":
                    self.send_response(400)
                    self.end_headers()
                    return
                self.send_response(302)
                self.send_header("Location", f"http://127.0.0.1:{port_b}/r2/Setup.exe?X-Amz-Signature=sig")
                self.end_headers()
                return
            if self.path == "/v1/pro/download/stable/win-x64":
                self.send_response(302)
                self.send_header("Location", "/same-origin-target")
                self.end_headers()
                return
            if self.path == "/same-origin-target":
                if hdrs.get("authorization") != "Bearer sk-patron-abc":
                    self.send_response(401)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return
            self.send_response(404)
            self.end_headers()

    srv_a = http.server.ThreadingHTTPServer(("127.0.0.1", 0), OriginAHandler)
    port_a = srv_a.server_address[1]

    t_a = threading.Thread(target=srv_a.serve_forever, daemon=True)
    t_b = threading.Thread(target=srv_b.serve_forever, daemon=True)
    t_a.start()
    t_b.start()
    try:
        progress_events: list[tuple[int, int | None]] = []
        cross_path = download_pro_installer(
            "sk-patron-abc",
            tmp_path,
            lane="master",
            rid="win-x64",
            base_url=f"http://127.0.0.1:{port_a}",
            progress_cb=lambda done, total: progress_events.append((done, total)),
        )
        assert cross_path.read_bytes() == payload
        assert not cross_path.with_name(f"{cross_path.name}.part").exists()
        assert progress_events[-1] == (len(payload), len(payload))
        assert len(origin_b_requests) == 1
        assert "authorization" not in origin_b_requests[0][1]
        assert "x-mtgacoach-redirect-safe" not in origin_b_requests[0][1]

        # Control: same-origin redirect preserves Authorization
        same_path = download_pro_installer(
            "sk-patron-abc",
            tmp_path,
            lane="stable",
            rid="win-x64",
            base_url=f"http://127.0.0.1:{port_a}",
        )
        assert same_path.read_bytes() == payload
        assert any(path == "/same-origin-target" for path, _ in origin_a_requests)
    finally:
        srv_a.shutdown()
        srv_b.shutdown()
        srv_a.server_close()
        srv_b.server_close()


def test_desktop_main_window_constructs_offscreen(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    monkeypatch.setenv("MTGACOACH_SKIP_ENGINE_START", "1")
    reset_settings()
    sm = SettingsManager(tmp_path / "settings.json")
    monkeypatch.setattr("arenamcp.desktop.main_window.get_settings", lambda: sm)
    monkeypatch.setattr("arenamcp.open_coach.get_settings", lambda: sm)
    monkeypatch.setattr("arenamcp.llm_backend.get_settings", lambda: sm)

    from PySide6.QtWidgets import QApplication

    from arenamcp.desktop.main_window import MainWindow
    from arenamcp.desktop.settings_dialog import SettingsDialog

    app = QApplication.instance() or QApplication([])
    assert app is not None
    win = MainWindow()
    assert "MTGA Coach Open" in win.windowTitle()
    assert hasattr(win, "question_input")
    assert hasattr(win, "outlook_chip")
    assert hasattr(win, "plan_label")

    monkeypatch.setattr("arenamcp.desktop.settings_dialog.get_settings", lambda: sm)
    dlg = SettingsDialog(win)
    assert dlg.rb_ollama.isChecked()
    assert not hasattr(dlg, "rb_openai")
    assert dlg.advice_style.currentData() == "quick"
    assert dlg.prompt_profile.currentData() == "auto"
    assert dlg.auto_deck_strategy.isChecked()
    assert dlg.auto_game_plan.isChecked()
    dlg.close()
    win.close()


def test_gamestate_tracks_hidden_opponent_hand_zones_command_and_full_reset(monkeypatch) -> None:
    class _FakeCardDB:
        def get_card_by_arena_id(self, grp_id: int) -> CardInfo | None:
            cards = {
                97815: CardInfo(
                    name="Anti-Venom, Horrifying Healer", type_line="Legendary Creature — Symbiote Hero"
                ),
                84185: CardInfo(name="Crucias, Titan of the Waves", type_line="Legendary Creature"),
                75557: CardInfo(name="Swamp", type_line="Basic Land — Swamp"),
            }
            return cards.get(grp_id)

        def get_ability_text(self, grp_id: int) -> str:
            return ""

    monkeypatch.setattr("arenamcp.card_lookup.get_card_database", lambda: _FakeCardDB())

    session = OpenCoachSession(backend=LLMBackend(base_url="http://localhost:11434/v1", model="qwen3:8b"))
    session.apply_match_room_event(
        {
            "matchGameRoomStateChangedEvent": {
                "gameRoomInfo": {
                    "gameRoomConfig": {"matchId": "match-brawl"},
                    "players": [
                        {"systemSeatId": 1, "playerName": "greenlight96"},
                        {"systemSeatId": 2, "playerName": "armour.tv"},
                    ],
                }
            }
        }
    )
    session.apply_gre_event(
        {
            "greToClientEvent": {
                "greToClientMessages": [
                    {
                        "type": "GREMessageType_GameStateMessage",
                        "gameStateMessage": {
                            "type": "GameStateType_Full",
                            "gameStateId": 1,
                            "players": [
                                {"systemSeatNumber": 1, "lifeTotal": 25},
                                {"systemSeatNumber": 2, "lifeTotal": 23},
                            ],
                            "turnInfo": {
                                "turnNumber": 8,
                                "activePlayer": 2,
                                "priorityPlayer": 2,
                                "phase": "Phase_Main2",
                            },
                            "zones": [
                                {
                                    "zoneId": 26,
                                    "type": "ZoneType_Command",
                                    "visibility": "Visibility_Public",
                                    "objectInstanceIds": [301],
                                },
                                {
                                    "zoneId": 31,
                                    "type": "ZoneType_Hand",
                                    "ownerSeatId": 1,
                                    "objectInstanceIds": [401, 402, 403, 404],
                                },
                                {
                                    "zoneId": 32,
                                    "type": "ZoneType_Library",
                                    "ownerSeatId": 1,
                                    "objectInstanceIds": [501, 502],
                                },
                                {
                                    "zoneId": 35,
                                    "type": "ZoneType_Hand",
                                    "ownerSeatId": 2,
                                    "objectInstanceIds": [601],
                                },
                                {
                                    "zoneId": 36,
                                    "type": "ZoneType_Library",
                                    "ownerSeatId": 2,
                                    "objectInstanceIds": [701, 702, 703],
                                },
                                {"zoneId": 28, "type": "ZoneType_Battlefield", "objectInstanceIds": [801]},
                            ],
                            "gameObjects": [
                                {
                                    "instanceId": 301,
                                    "grpId": 97815,
                                    "ownerSeatId": 1,
                                    "controllerSeatId": 1,
                                    "zoneId": 26,
                                },
                                {
                                    "instanceId": 601,
                                    "grpId": 75557,
                                    "ownerSeatId": 2,
                                    "controllerSeatId": 2,
                                    "zoneId": 35,
                                },
                                {
                                    "instanceId": 801,
                                    "grpId": 84185,
                                    "ownerSeatId": 2,
                                    "controllerSeatId": 2,
                                    "zoneId": 28,
                                    "power": {"value": 3},
                                    "toughness": {"value": 1},
                                },
                            ],
                        },
                    }
                ]
            }
        }
    )

    ui = session.get_ui_snapshot()
    assert ui["local_seat_id"] == 2
    assert ui["you"]["name"] == "armour.tv"
    assert ui["you"]["library_count"] == 3
    assert ui["opponent"]["name"] == "greenlight96"
    assert ui["opponent"]["hand_count"] == 4
    assert ui["opponent"]["library_count"] == 2
    assert [c["name"] for c in ui["opponent"]["command"]] == ["Anti-Venom, Horrifying Healer"]

    summary = session.format_board_summary()
    assert "Opponent (greenlight96): 25 (hand: 4, deck: 2)" in summary
    assert "Opp Command: Anti-Venom, Horrifying Healer" in summary

    # Partial zone update omitting objectInstanceIds + diffDeletedInstanceIds pruning last battlefield card
    session.apply_gre_event(
        {
            "greToClientEvent": {
                "greToClientMessages": [
                    {
                        "type": "GREMessageType_GameStateMessage",
                        "systemSeatIds": [2],
                        "gameStateMessage": {
                            "type": "GameStateType_Diff",
                            "gameStateId": 2,
                            "zones": [{"zoneId": 28, "type": "ZoneType_Battlefield"}],
                            "diffDeletedInstanceIds": [801],
                        },
                    }
                ]
            }
        }
    )
    ui2 = session.get_ui_snapshot()
    assert ui2["you"]["battlefield"] == []
    assert ui2["opponent"]["hand_count"] == 4

    # GameStateType_Full clears stale objects/zones
    session.apply_gre_event(
        {
            "greToClientEvent": {
                "greToClientMessages": [
                    {
                        "type": "GREMessageType_GameStateMessage",
                        "systemSeatIds": [2],
                        "gameStateMessage": {
                            "type": "GameStateType_Full",
                            "gameStateId": 1,
                            "zones": [
                                {
                                    "zoneId": 26,
                                    "type": "ZoneType_Command",
                                    "visibility": "Visibility_Public",
                                    "objectInstanceIds": [],
                                },
                                {
                                    "zoneId": 31,
                                    "type": "ZoneType_Hand",
                                    "ownerSeatId": 1,
                                    "objectInstanceIds": [],
                                },
                            ],
                            "gameObjects": [],
                        },
                    }
                ]
            }
        }
    )
    ui3 = session.get_ui_snapshot()
    assert ui3["opponent"]["hand_count"] == 0
    assert ui3["opponent"]["command"] == []


def test_mtga_database_adapter_computes_cmc_from_mana_cost() -> None:
    from types import SimpleNamespace

    from arenamcp.card_db import MTGADatabaseAdapter
    from arenamcp.mana import mana_cost_to_cmc

    assert mana_cost_to_cmc("{1}{B}{R}") == 3
    assert mana_cost_to_cmc("{W}{W}{W}{W}{W}") == 5
    assert mana_cost_to_cmc("{X}{2}{R}") == 3
    assert mana_cost_to_cmc("{10}") == 10
    assert mana_cost_to_cmc("{W/U}") == 1
    assert mana_cost_to_cmc("") == 0

    fake_card = SimpleNamespace(
        grp_id=84185,
        name="Crucias, Titan of the Waves",
        oracle_text="Whenever you discard a card...",
        type_line="Legendary Creature — Human Pirate",
        mana_cost="{1}{B}{R}",
        colors="3,4",
        rarity="Mythic",
        power="3",
        toughness="1",
        linked_face_ids=[],
        is_token=False,
    )

    class _FakeRawMTGA:
        available = True

        def get_card(self, arena_id: int):
            return fake_card if arena_id == 84185 else None

    adapter = MTGADatabaseAdapter(_FakeRawMTGA())
    info = adapter.get_card_by_arena_id(84185)
    assert info is not None
    assert info.name == "Crucias, Titan of the Waves"
    assert info.cmc == 3.0
    assert info.colors == ["B", "R"]


def test_debug_report_builds_redacts_and_saves(monkeypatch, tmp_path: Path) -> None:
    from arenamcp.debug_report import build_debug_report, save_debug_report

    class _FakeCardDB:
        def get_card_by_arena_id(self, grp_id: int) -> CardInfo | None:
            cards = {
                75557: CardInfo(name="Swamp", type_line="Basic Land — Swamp", oracle_text="({T}: Add {B}.)"),
                75558: CardInfo(
                    name="Village Rites",
                    type_line="Instant",
                    mana_cost="{B}",
                    oracle_text="As an additional cost to cast this spell, sacrifice a creature.\nDraw two cards.",
                ),
            }
            return cards.get(grp_id)

        def get_ability_text(self, grp_id: int) -> str:
            return ""

    monkeypatch.setattr("arenamcp.card_lookup.get_card_database", lambda: _FakeCardDB())

    log_file = tmp_path / "Player.log"
    log_file.write_text("DETAILED LOGS: ENABLED\nline 2\n", encoding="utf-8")

    class _FakeBackend(LLMBackend):
        def chat(self, system_prompt: str, user_prompt: str, *, max_tokens: int = 2048) -> str:
            return "Hold up Village Rites."

    session = OpenCoachSession(
        log_path=str(log_file),
        backend=_FakeBackend(base_url="http://localhost:11434/v1", model="qwen3:8b", provider_name="Ollama"),
    )
    session.apply_gre_event(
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
                            "turnInfo": {
                                "turnNumber": 8,
                                "activePlayer": 1,
                                "priorityPlayer": 1,
                                "phase": "Phase_Main2",
                            },
                            "zones": [
                                {
                                    "zoneId": 10,
                                    "type": "ZoneType_Hand",
                                    "ownerSeatId": 1,
                                    "objectInstanceIds": [101],
                                },
                                {
                                    "zoneId": 20,
                                    "type": "ZoneType_Battlefield",
                                    "objectInstanceIds": [102],
                                },
                                {
                                    "zoneId": 31,
                                    "type": "ZoneType_Hand",
                                    "ownerSeatId": 2,
                                    "objectInstanceIds": [1, 2, 3, 4],
                                },
                            ],
                            "gameObjects": [
                                {
                                    "instanceId": 101,
                                    "grpId": 75558,
                                    "ownerSeatId": 1,
                                    "controllerSeatId": 1,
                                    "zoneId": 10,
                                },
                                {
                                    "instanceId": 102,
                                    "grpId": 75557,
                                    "ownerSeatId": 1,
                                    "controllerSeatId": 1,
                                    "zoneId": 20,
                                },
                            ],
                        },
                    }
                ]
            }
        }
    )
    session.request_advice(force=True)

    report = build_debug_report(
        session,
        settings={"provider": "mtgacoach", "license_key": "sk-secret-123", "ollama_model": "qwen3:8b"},
        advice_history=["• Hold up Village Rites."],
    )
    assert report["settings"]["license_key"] == "***"
    assert report["settings"]["ollama_model"] == "qwen3:8b"
    assert report["game_state_snapshot"]["opponent"]["hand_count"] == 4
    assert "hand: 4" in report["board_summary"]
    assert len(report["raw_zones"]) == 3
    assert len(report["recent_llm_calls"]) == 1
    assert "Hold up Village Rites" in report["recent_llm_calls"][0]["advice"]
    assert "DETAILED LOGS: ENABLED" in report["player_log_tail"]

    out_path = save_debug_report(session, output_dir=tmp_path / "reports", settings={"license_key": "secret"})
    assert out_path.is_file()
    parsed = json.loads(out_path.read_text(encoding="utf-8"))
    assert parsed["settings"]["license_key"] == "***"


def test_main_window_debug_shortcut_outlook_and_plan_display(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    monkeypatch.setenv("MTGACOACH_SKIP_ENGINE_START", "1")
    reset_settings()
    sm = SettingsManager(tmp_path / "settings.json")
    monkeypatch.setattr("arenamcp.desktop.main_window.get_settings", lambda: sm)
    monkeypatch.setattr("arenamcp.open_coach.get_settings", lambda: sm)
    monkeypatch.setattr("arenamcp.llm_backend.get_settings", lambda: sm)
    monkeypatch.setattr("arenamcp.debug_report.DEBUG_REPORTS_DIR", tmp_path / "debug_reports")

    from PySide6.QtWidgets import QApplication

    from arenamcp.desktop.main_window import MainWindow

    app = QApplication.instance() or QApplication([])
    assert app is not None
    win = MainWindow()

    win._on_state_ui(
        {
            "local_seat_id": 1,
            "turn": {"turn_number": 8, "priority_player": 1, "phase": "Phase_Main2"},
            "you": {"life": 23, "hand": [{"name": "Mountain"}]},
            "opponent": {"life": 25, "hand_count": 4},
            "outlook": {"label": "ahead", "pct": 64, "facts": "clocks 2 vs 4"},
            "deck_playbook": "Boros Aggro — curve out and burn",
            "game_plan": "Close with direct damage · Next: hold Bolt",
        }
    )
    assert "You 23 / Opp 25 (4 cards)" in win.turn_label.text()
    assert "Ahead (64%)" in win.outlook_chip.text()
    assert "Boros Aggro" in win.plan_label.text()
    assert "Close with direct damage" in win.plan_label.text()

    saved_path = win._save_debug_report()
    assert saved_path is not None
    assert saved_path.is_file()
    assert saved_path.parent == tmp_path / "debug_reports"
    assert str(saved_path) in win.advice_log.toPlainText()
    assert saved_path.name in win.statusBar().currentMessage()
    win.close()


def test_open_coach_draft_advisor_fallback_speaks_pick(monkeypatch) -> None:
    advice: list[str] = []

    class _FakeCardDB:
        def get_card_by_arena_id(self, grp_id: int) -> CardInfo | None:
            cards = {
                5001: CardInfo(
                    name="Murder",
                    type_line="Instant",
                    mana_cost="{1}{B}{B}",
                    oracle_text="Destroy target creature.",
                ),
                5002: CardInfo(
                    name="Grizzly Bears",
                    type_line="Creature — Bear",
                    mana_cost="{1}{G}",
                    oracle_text="",
                ),
            }
            return cards.get(grp_id)

        def get_ability_text(self, grp_id: int) -> str:
            return ""

    class _FakeDraftStats:
        def get_color_pair_stats(self, set_code: str):
            return None

        def get_draft_rating(self, name: str, set_code: str):
            return None

    class _FailingBackend(LLMBackend):
        def complete(self, *args, **kwargs) -> str:
            return "[BACKEND ERROR] offline"

    monkeypatch.setattr("arenamcp.card_lookup.get_card_database", lambda: _FakeCardDB())
    session = OpenCoachSession(
        on_advice=advice.append,
        backend=_FailingBackend(base_url="http://localhost:11434/v1", model="qwen3:8b"),
    )
    session._draft_stats_cache = _FakeDraftStats()

    spoken = session._advise_draft_pack(
        {
            "event_name": "PremierDraft_FDN_20261201",
            "set_code": "FDN",
            "pack_number": 1,
            "pick_number": 1,
            "picks_per_pack": 1,
            "cards_in_pack": [5001, 5002],
            "picked_cards": [],
        }
    )
    assert "Pack 1 Pick 1: Take" in spoken
    assert advice == [spoken]
