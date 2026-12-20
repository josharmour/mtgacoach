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


def test_online_tactical_default_bounded_thinking_budget_and_controls() -> None:
    patreon = LLMBackend(
        base_url=MTGACOACH_ONLINE_URL,
        model=MTGACOACH_ONLINE_MODEL,
        api_key="sk-patron-test",
        provider_name="MTGA Coach Custom Model",
        prompt_profile="hosted_full",
    )

    # Default tactical calls (coach.advice / coach.question / None) with tiny max_tokens
    # must always attach bounded thinking_token_budget=192 and bump max_tokens >= 1024.
    for call_class in ("coach.advice", "coach.question", None):
        payload, headers = patreon._build_payload(
            "sys",
            "usr",
            max_tokens=128,
            temperature=0.25,
            call_class=call_class,
            priority=None,
            enable_thinking=None,
            reasoning_effort=None,
            thinking_token_budget=None,
            response_format=None,
        )
        assert headers["User-Agent"] == "mtgacoach-open/5.0"
        assert payload["thinking_token_budget"] == 192
        assert payload["max_tokens"] >= 1024
        assert payload["chat_template_kwargs"] == {"enable_thinking": True}

    # Sideboard and draft.pick default to 256 token thinking budget.
    for call_class in ("coach.sideboard", "draft.pick"):
        payload, _ = patreon._build_payload(
            "sys",
            "usr",
            max_tokens=128,
            temperature=0.25,
            call_class=call_class,
            priority=None,
            enable_thinking=None,
            reasoning_effort=None,
            thinking_token_budget=None,
            response_format=None,
        )
        assert payload["thinking_token_budget"] == 256
        assert payload["max_tokens"] >= 1024
        assert payload["chat_template_kwargs"] == {"enable_thinking": True}

    # Explicit budget clamps to [64, 512] and ensures max_tokens >= max(effective_max, 1024, clamped + 768).
    low_payload, _ = patreon._build_payload(
        "sys",
        "usr",
        max_tokens=128,
        temperature=0.25,
        call_class="coach.advice",
        priority=None,
        enable_thinking=None,
        reasoning_effort=None,
        thinking_token_budget=20,
        response_format=None,
    )
    assert low_payload["thinking_token_budget"] == 64
    assert low_payload["max_tokens"] == 1024

    high_payload, _ = patreon._build_payload(
        "sys",
        "usr",
        max_tokens=200,
        temperature=0.25,
        call_class="coach.advice",
        priority=None,
        enable_thinking=None,
        reasoning_effort=None,
        thinking_token_budget=900,
        response_format=None,
    )
    assert high_payload["thinking_token_budget"] == 512
    assert high_payload["max_tokens"] == 1280

    # Control: explicit enable_thinking=False disables thinking without injecting a budget.
    off_payload, _ = patreon._build_payload(
        "sys",
        "usr",
        max_tokens=128,
        temperature=0.25,
        call_class="draft.pick",
        priority=None,
        enable_thinking=False,
        reasoning_effort=None,
        thinking_token_budget=None,
        response_format=None,
    )
    assert off_payload["chat_template_kwargs"] == {"enable_thinking": False}
    assert "thinking_token_budget" not in off_payload
    assert off_payload["max_tokens"] == 128

    # Control: local Ollama backend never injects hosted thinking_token_budget,
    # and ensures safe max_tokens headroom for local reasoning models.
    local = LLMBackend(base_url="http://localhost:11434/v1", model="qwen3:8b")
    local_payload, _ = local._build_payload(
        "sys",
        "usr",
        max_tokens=128,
        temperature=0.25,
        call_class="coach.advice",
        priority=None,
        enable_thinking=None,
        reasoning_effort=None,
        thinking_token_budget=None,
        response_format=None,
    )
    assert "thinking_token_budget" not in local_payload
    assert "chat_template_kwargs" not in local_payload
    assert local_payload["max_tokens"] >= 2048


def test_open_coach_queues_turn4_trigger_when_busy_and_handles_main1_transition(monkeypatch) -> None:
    class _FakeCardDB:
        def get_card_by_arena_id(self, grp_id: int) -> CardInfo | None:
            cards = {
                1001: CardInfo(
                    name="Mountain",
                    type_line="Basic Land — Mountain",
                    mana_cost="",
                    oracle_text="{T}: Add {R}.",
                ),
                1002: CardInfo(
                    name="Lightning Strike",
                    type_line="Instant",
                    mana_cost="{1}{R}",
                    oracle_text="Lightning Strike deals 3 damage to any target.",
                ),
                1003: CardInfo(
                    name="Sheoldred, the Apocalypse",
                    type_line="Legendary Creature — Phyrexian Praetor",
                    mana_cost="{2}{B}{B}",
                    oracle_text="Deathtouch",
                ),
            }
            return cards.get(grp_id)

        def get_ability_text(self, grp_id: int) -> str:
            return ""

    monkeypatch.setattr("arenamcp.card_lookup.get_card_database", lambda: _FakeCardDB())

    def _chunk(
        turn_number: int, active: int, priority: int, phase: str, *, include_threat: bool = False
    ) -> str:
        bf_ids = [201] if include_threat else []
        objs = [
            {"instanceId": 101, "grpId": 1001, "ownerSeatId": 1, "controllerSeatId": 1, "zoneId": 10},
            {"instanceId": 102, "grpId": 1002, "ownerSeatId": 1, "controllerSeatId": 1, "zoneId": 10},
        ]
        if include_threat:
            objs.append(
                {
                    "instanceId": 201,
                    "grpId": 1003,
                    "ownerSeatId": 2,
                    "controllerSeatId": 2,
                    "zoneId": 20,
                    "power": {"value": 4},
                    "toughness": {"value": 5},
                }
            )
        return (
            "[UnityCrossThreadLogger]GreToClientEvent\n"
            + json.dumps(
                {
                    "greToClientEvent": {
                        "greToClientMessages": [
                            {
                                "type": "GREMessageType_GameStateMessage",
                                "systemSeatIds": [1],
                                "gameStateMessage": {
                                    "gameStateId": turn_number * 100 + (10 if "Main" in phase else 1),
                                    "players": [
                                        {"systemSeatNumber": 1, "lifeTotal": 18},
                                        {"systemSeatNumber": 2, "lifeTotal": 16},
                                    ],
                                    "turnInfo": {
                                        "turnNumber": turn_number,
                                        "activePlayer": active,
                                        "priorityPlayer": priority,
                                        "phase": phase,
                                    },
                                    "zones": [
                                        {
                                            "zoneId": 10,
                                            "type": "ZoneType_Hand",
                                            "ownerSeatId": 1,
                                            "objectInstanceIds": [101, 102],
                                        },
                                        {
                                            "zoneId": 20,
                                            "type": "ZoneType_Battlefield",
                                            "objectInstanceIds": bf_ids,
                                        },
                                    ],
                                    "gameObjects": objs,
                                },
                            }
                        ]
                    }
                }
            )
            + "\n"
        )

    turn3_entered = threading.Event()
    release_turn3 = threading.Event()
    turn4_queued = threading.Event()
    turn4_rendered = threading.Event()
    calls_seen: list[tuple[int, str, str | None]] = []
    advice_seen: list[str] = []
    frames_seen: list[dict] = []

    def _on_overlay(frame: dict) -> None:
        frames_seen.append(frame)
        # request_advice emits advice before its overlay, both after get_advice returns.
        if frame["mode"] == "match" and any("Lightning Strike" in msg for msg in advice_seen):
            turn4_rendered.set()

    session = OpenCoachSession(
        on_advice=advice_seen.append,
        on_overlay=_on_overlay,
        backend=LLMBackend(base_url="http://localhost:11434/v1", model="qwen3:8b"),
    )
    request_advice = session.request_advice

    def _observe_request(**kwargs) -> str:
        result = request_advice(**kwargs)
        if kwargs.get("trigger") == "new_turn":
            turn4_queued.set()
        return result

    monkeypatch.setattr(session, "request_advice", _observe_request)

    def _fake_get_advice(state: dict, *, trigger: str | None = None, **_kw) -> str:
        tnum = int((state.get("turn") or {}).get("turn_number") or 0)
        phase = str((state.get("turn") or {}).get("phase") or "")
        calls_seen.append((tnum, phase, trigger))
        if tnum == 3:
            turn3_entered.set()
            assert release_turn3.wait(timeout=5.0)
            return "Watch out for Sheoldred, the Apocalypse."
        return "Cast Lightning Strike targeting Sheoldred, the Apocalypse."

    monkeypatch.setattr(session.coach, "get_advice", _fake_get_advice)

    # Opponent Turn 3 Beginning should NOT trigger premature "new_turn"
    session._on_log_chunk(_chunk(3, active=2, priority=2, phase="Phase_Beginning", include_threat=False))
    assert calls_seen == []

    # Opponent Turn 3 plays Sheoldred -> triggers threat_detected and holds _advice_lock
    session._on_log_chunk(_chunk(3, active=2, priority=2, phase="Phase_Main1", include_threat=True))
    assert turn3_entered.wait(timeout=5.0)

    # While Turn 3 advice is STILL in flight: Turn 4 starts in Beginning (priority=1) then enters Main 1 (priority=1)
    session._on_log_chunk(_chunk(4, active=1, priority=1, phase="Phase_Beginning", include_threat=True))
    session._on_log_chunk(_chunk(4, active=1, priority=1, phase="Phase_Main1", include_threat=True))

    # With Turn 3 still blocked, the new_turn request returns after queuing.
    try:
        assert turn4_queued.wait(timeout=5.0)
        with session._lock:
            assert session._pending_trigger is not None
            assert session._pending_trigger["trigger"] == "new_turn"
    finally:
        release_turn3.set()

    # Release Turn 3 -> Turn 4 MUST drain automatically on fresh Turn 4 Main 1 snapshot and emit Match overlay!
    assert turn4_rendered.wait(timeout=5.0)

    assert len(calls_seen) == 2
    assert calls_seen[0] == (3, "Phase_Main1", "threat_detected")
    assert calls_seen[1] == (4, "Phase_Main1", "new_turn")
    assert any("Lightning Strike" in msg for msg in advice_seen)
    match_frames = [f for f in frames_seen if f["mode"] == "match"]
    assert match_frames
    assert any(c["card"] == "Lightning Strike" for c in match_frames[-1]["match_callouts"])


def test_open_coach_blank_patreon_key_surfaces_clear_message(monkeypatch, tmp_path: Path) -> None:
    reset_settings()
    sm = SettingsManager(tmp_path / "settings.json")
    sm.set("provider", "mtgacoach", save=False)
    sm.set("license_key", "", save=True)
    monkeypatch.setattr("arenamcp.open_coach.get_settings", lambda: sm)
    monkeypatch.setattr("arenamcp.llm_backend.get_settings", lambda: sm)

    statuses: list[str] = []
    backend_called: list[bool] = []
    session = OpenCoachSession(on_status=statuses.append)
    monkeypatch.setattr(
        session.coach,
        "get_advice",
        lambda *_a, **_kw: backend_called.append(True) or "Should not run",
    )

    msg_manual = session.request_advice(force=True)
    assert "Enter your Pro trial or Patreon license key" in msg_manual
    assert "Model & Voice Settings" in msg_manual
    assert "cannot reach" not in msg_manual.lower()

    msg_q = session.ask_question("What should I play?")
    assert "Enter your Pro trial or Patreon license key" in msg_q
    assert backend_called == []
    assert any("Enter your Pro trial or Patreon license key" in s for s in statuses)

    # Control: once a key is saved and backend updated, advice calls reach the coach normally.
    sm.set("license_key", "sk-patron-valid", save=True)
    session.set_backend(create_backend())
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
                                "turnNumber": 1,
                                "activePlayer": 1,
                                "priorityPlayer": 1,
                                "phase": "Phase_Main1",
                            },
                            "zones": [],
                            "gameObjects": [],
                        },
                    }
                ]
            }
        }
    )
    ok = session.request_advice(force=True)
    assert ok == "Should not run"
    assert backend_called == [True]


def test_local_api_key_persistence_backend_discovery_redaction_and_dialog(
    monkeypatch, tmp_path: Path
) -> None:
    from arenamcp.debug_report import _redact_settings

    reset_settings()
    settings_path = tmp_path / "settings.json"
    sm = SettingsManager(settings_path)
    assert sm.get("local_api_key") == ""
    monkeypatch.setattr("arenamcp.llm_backend.get_settings", lambda: sm)

    # Control: blank local_api_key falls back to "ollama"
    b_default = create_backend()
    assert b_default.api_key == "ollama"

    # Non-empty local_api_key persists and wires into create_backend()
    sm.set("local_api_key", "sk-local-llama-secret", save=True)
    reloaded = SettingsManager(settings_path)
    assert reloaded.get("local_api_key") == "sk-local-llama-secret"
    b_auth = create_backend()
    assert b_auth.api_key == "sk-local-llama-secret"
    assert _redact_settings(reloaded.as_dict())["local_api_key"] == "***"

    # Real local HTTP server requiring Bearer auth on /v1/models (like key-protected llama-server)
    seen_auth_headers: list[str | None] = []

    class _AuthModelsHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def do_GET(self):
            auth = self.headers.get("Authorization")
            seen_auth_headers.append(auth)
            if self.path == "/api/tags":
                self.send_response(404)
                self.end_headers()
                return
            if self.path == "/v1/models":
                if auth != "Bearer sk-local-llama-secret":
                    self.send_response(401)
                    self.end_headers()
                    return
                body = json.dumps({"data": [{"id": "gemma-4-local-gguf"}]}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _AuthModelsHandler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        url = f"http://127.0.0.1:{port}/v1"
        # Control: without API key -> 401 -> no models, no Authorization header sent
        assert list_ollama_models(url) == []
        assert all(h is None for h in seen_auth_headers)

        seen_auth_headers.clear()
        # With API key -> sends Bearer header -> discovers models cleanly
        assert list_ollama_models(url, api_key="sk-local-llama-secret") == ["gemma-4-local-gguf"]
        assert "Bearer sk-local-llama-secret" in seen_auth_headers
    finally:
        srv.shutdown()
        srv.server_close()

    # SettingsDialog UI field: loads saved key, forwards to Detect Models, persists on Save
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication

    from arenamcp.desktop.settings_dialog import SettingsDialog

    monkeypatch.setattr("arenamcp.desktop.settings_dialog.get_settings", lambda: sm)
    detected_calls: list[tuple[str, str]] = []

    def _fake_detect(url: str, timeout: float = 3.0, api_key: str = "") -> list[str]:
        detected_calls.append((url, api_key))
        return ["gemma-4-local-gguf"]

    monkeypatch.setattr("arenamcp.desktop.settings_dialog.list_ollama_models", _fake_detect)
    QApplication.instance() or QApplication([])
    dlg = SettingsDialog()
    assert dlg.local_api_key.text() == "sk-local-llama-secret"
    dlg.local_api_key.setText("sk-new-key")
    dlg._detect_ollama()
    assert detected_calls == [("http://localhost:11434/v1", "sk-new-key")]
    dlg.reject()
    assert sm.get("local_api_key") == "sk-local-llama-secret"

    dlg2 = SettingsDialog()
    dlg2.local_api_key.setText("sk-saved-key")
    dlg2._save_and_close()
    assert sm.get("local_api_key") == "sk-saved-key"


def test_open_coach_drops_stale_blocker_advice_and_dedups_combat_step(monkeypatch) -> None:
    class _FakeCardDB:
        def get_card_by_arena_id(self, grp_id: int) -> CardInfo | None:
            cards = {
                2001: CardInfo(
                    name="Giant Wall",
                    type_line="Creature — Wall",
                    mana_cost="{2}{W}",
                    oracle_text="Defender",
                ),
                2002: CardInfo(
                    name="Grizzly Bears",
                    type_line="Creature — Bear",
                    mana_cost="{1}{G}",
                    oracle_text="",
                ),
                2003: CardInfo(
                    name="Giant Growth",
                    type_line="Instant",
                    mana_cost="{G}",
                    oracle_text="Target creature gets +3/+3 until end of turn.",
                ),
            }
            return cards.get(grp_id)

        def get_ability_text(self, grp_id: int) -> str:
            return ""

    monkeypatch.setattr("arenamcp.card_lookup.get_card_database", lambda: _FakeCardDB())

    def _combat_chunk(
        *,
        gsid: int,
        turn_number: int,
        active: int,
        priority: int,
        phase: str,
        step: str,
        declare_blockers_req: bool = False,
        declare_attackers_req: bool = False,
        attacking: bool = True,
        stack_spell: bool = False,
    ) -> str:
        zones = [
            {"zoneId": 20, "type": "ZoneType_Battlefield", "objectInstanceIds": [301, 302]},
            {"zoneId": 30, "type": "ZoneType_Stack", "objectInstanceIds": [401] if stack_spell else []},
        ]
        objs = [
            {
                "instanceId": 301,
                "grpId": 2001,
                "ownerSeatId": 1,
                "controllerSeatId": 1,
                "zoneId": 20,
                "power": {"value": 3},
                "toughness": {"value": 5},
            },
            {
                "instanceId": 302,
                "grpId": 2002,
                "ownerSeatId": 2,
                "controllerSeatId": 2,
                "zoneId": 20,
                "power": {"value": 2},
                "toughness": {"value": 2},
                "attackState": "AttackState_Attacking" if attacking else "AttackState_None",
            },
        ]
        if stack_spell:
            objs.append(
                {
                    "instanceId": 401,
                    "grpId": 2003,
                    "ownerSeatId": 2,
                    "controllerSeatId": 2,
                    "zoneId": 30,
                }
            )
        msgs: list[dict] = [
            {
                "type": "GREMessageType_GameStateMessage",
                "systemSeatIds": [1],
                "gameStateMessage": {
                    "gameStateId": gsid,
                    "players": [
                        {"systemSeatNumber": 1, "lifeTotal": 18},
                        {"systemSeatNumber": 2, "lifeTotal": 18},
                    ],
                    "turnInfo": {
                        "turnNumber": turn_number,
                        "activePlayer": active,
                        "priorityPlayer": priority,
                        "decisionPlayer": 1 if (declare_blockers_req or declare_attackers_req) else priority,
                        "phase": phase,
                        "step": step,
                    },
                    "zones": zones,
                    "gameObjects": objs,
                },
            }
        ]
        if declare_blockers_req:
            msgs.append(
                {
                    "type": "GREMessageType_DeclareBlockersReq",
                    "systemSeatIds": [1],
                    "declareBlockersReq": {
                        "blockers": [{"blockerInstanceId": 301, "attackerInstanceIds": [302]}]
                    },
                }
            )
        if declare_attackers_req:
            msgs.append(
                {
                    "type": "GREMessageType_DeclareAttackersReq",
                    "systemSeatIds": [1],
                    "declareAttackersReq": {"qualifiedAttackers": [{"attackerInstanceId": 301}]},
                }
            )
        return (
            "[UnityCrossThreadLogger]GreToClientEvent\n"
            + json.dumps({"greToClientEvent": {"greToClientMessages": msgs}})
            + "\n"
        )

    # --- (a) Blocker advice returning AFTER Step_DeclareBlock -> Step_CombatDamage is dropped ---
    advice_seen: list[str] = []
    frames_seen: list[dict] = []
    entered_block = threading.Event()
    release_block = threading.Event()
    finished_block = threading.Event()
    cancel_events_observed: list[threading.Event] = []

    backend = LLMBackend(base_url="http://localhost:11434/v1", model="qwen3:8b")
    session = OpenCoachSession(
        on_advice=advice_seen.append,
        on_overlay=frames_seen.append,
        backend=backend,
    )
    session.game_state.match_id = "m-combat-1"

    def _slow_blocker_advice(state: dict, *, trigger: str | None = None, **_kw) -> str:
        ev = backend._active_tactical_cancel
        if ev is not None:
            cancel_events_observed.append(ev)
        entered_block.set()
        assert release_block.wait(timeout=5.0)
        finished_block.set()
        return "Block Grizzly Bears with Giant Wall."

    monkeypatch.setattr(session.coach, "get_advice", _slow_blocker_advice)

    # Enter opponent's Declare Blockers step
    session._on_log_chunk(
        _combat_chunk(
            gsid=10,
            turn_number=4,
            active=2,
            priority=1,
            phase="Phase_Combat",
            step="Step_DeclareBlock",
            declare_blockers_req=True,
        )
    )
    assert entered_block.wait(timeout=5.0)
    assert len(cancel_events_observed) == 1
    assert not cancel_events_observed[0].is_set()

    # Player submits blockers and Arena advances to Step_CombatDamage BEFORE LLM returns
    session._on_log_chunk(
        _combat_chunk(
            gsid=11,
            turn_number=4,
            active=2,
            priority=2,
            phase="Phase_Combat",
            step="Step_CombatDamage",
            declare_blockers_req=False,
        )
    )
    # Active cancel_event MUST be signaled immediately on step advance!
    assert cancel_events_observed[0].is_set()

    release_block.set()
    assert finished_block.wait(timeout=5.0)
    # Allow request_advice thread to finish its post-LLM staleness drop check
    with session._advice_lock:
        pass

    assert advice_seen == []
    assert [f for f in frames_seen if f.get("mode") == "match"] == []

    # --- (b) Duplicate triggers in the SAME Step_DeclareBlock window only emit ONCE ---
    calls_b: list[str | None] = []
    advice_b: list[str] = []
    frames_b: list[dict] = []
    first_call_done = threading.Event()
    second_call_done = threading.Event()

    session2 = OpenCoachSession(
        on_advice=advice_b.append,
        on_overlay=frames_b.append,
        backend=LLMBackend(base_url="http://localhost:11434/v1", model="qwen3:8b"),
    )
    session2.game_state.match_id = "m-combat-2"

    def _fast_combat_advice(state: dict, *, trigger: str | None = None, **_kw) -> str:
        calls_b.append(trigger)
        if len(calls_b) == 1:
            first_call_done.set()
            return "Block Grizzly Bears with Giant Wall."
        second_call_done.set()
        return "Hold up Giant Wall after combat trick."

    monkeypatch.setattr(session2.coach, "get_advice", _fast_combat_advice)

    # Chunk 1: Step_DeclareBlock entered (fires combat_blockers)
    session2._on_log_chunk(
        _combat_chunk(
            gsid=20,
            turn_number=5,
            active=2,
            priority=1,
            phase="Phase_Combat",
            step="Step_DeclareBlock",
            declare_blockers_req=False,
        )
    )
    assert first_call_done.wait(timeout=5.0)
    with session2._advice_lock:
        pass
    assert len(calls_b) == 1
    assert advice_b == ["Block Grizzly Bears with Giant Wall."]
    assert any(f.get("mode") == "match" for f in frames_b)

    # Chunk 2: DeclareBlockersReq arrives in the EXACT SAME Step_DeclareBlock (decision_required)
    session2._on_log_chunk(
        _combat_chunk(
            gsid=21,
            turn_number=5,
            active=2,
            priority=1,
            phase="Phase_Combat",
            step="Step_DeclareBlock",
            declare_blockers_req=True,
        )
    )
    with session2._advice_lock:
        pass
    # Still only ONE call and ONE emitted advice!
    assert len(calls_b) == 1
    assert len(advice_b) == 1

    # Control: opponent puts a combat trick on the stack during Step_DeclareBlock -> SHOULD fire fresh advice!
    session2._on_log_chunk(
        _combat_chunk(
            gsid=22,
            turn_number=5,
            active=2,
            priority=1,
            phase="Phase_Combat",
            step="Step_DeclareBlock",
            declare_blockers_req=True,
            stack_spell=True,
        )
    )
    assert second_call_done.wait(timeout=5.0)
    with session2._advice_lock:
        pass
    assert len(calls_b) == 2
    assert len(advice_b) == 2

    # --- (c) Duplicate triggers in Step_DeclareAttack also dedup cleanly ---
    atk_calls: list[str | None] = []
    atk_done = threading.Event()
    session3 = OpenCoachSession(
        backend=LLMBackend(base_url="http://localhost:11434/v1", model="qwen3:8b"),
    )
    session3.game_state.match_id = "m-combat-3"
    monkeypatch.setattr(
        session3.coach,
        "get_advice",
        lambda _s, *, trigger=None, **_kw: (
            atk_calls.append(trigger),
            atk_done.set(),
            "Attack with Giant Wall.",
        )[2],
    )
    session3._on_log_chunk(
        _combat_chunk(
            gsid=30,
            turn_number=6,
            active=1,
            priority=1,
            phase="Phase_Combat",
            step="Step_DeclareAttack",
            declare_attackers_req=False,
            attacking=False,
        )
    )
    assert atk_done.wait(timeout=5.0)
    with session3._advice_lock:
        pass
    session3._on_log_chunk(
        _combat_chunk(
            gsid=31,
            turn_number=6,
            active=1,
            priority=1,
            phase="Phase_Combat",
            step="Step_DeclareAttack",
            declare_attackers_req=True,
            attacking=False,
        )
    )
    with session3._advice_lock:
        pass
    assert len(atk_calls) == 1


def test_local_ollama_thinking_headroom_and_priority_preemption(monkeypatch) -> None:
    """Local backends keep thinking ON with safe max_tokens headroom and preempt background work."""
    import time
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from arenamcp.game_plan import is_skipped_call_text

    # 1. Payload headroom & thinking-ON safeguard for local models
    local = LLMBackend(base_url="http://localhost:11434/v1", model="qwen3:8b")

    tac_payload, tac_hdrs = local._build_payload(
        "sys",
        "usr",
        max_tokens=512,
        temperature=0.25,
        call_class="coach.advice",
        priority=None,
        enable_thinking=None,
        reasoning_effort=None,
        thinking_token_budget=None,
        response_format=None,
    )
    assert tac_payload["max_tokens"] >= 2048
    assert "reasoning_effort" not in tac_payload
    assert "thinking_token_budget" not in tac_payload
    assert "X-MTGACoach-Call-Class" not in tac_hdrs

    # Strategic calls NEVER disable thinking even if enable_thinking=False is passed
    for strat_cls in (
        "background.game_plan",
        "background.deck_playbook",
        "background.deck_study",
        "draft.build",
    ):
        strat_payload, _ = local._build_payload(
            "sys",
            "plan",
            max_tokens=1000,
            temperature=0.0,
            call_class=strat_cls,
            priority=10,
            enable_thinking=False,
            reasoning_effort=None,
            thinking_token_budget=None,
            response_format=None,
        )
        assert strat_payload["max_tokens"] >= 4096
        assert "reasoning_effort" not in strat_payload

    # Pivotal tactical / draft / sideboard calls keep thinking ON by default with >= 2048 headroom
    for tac_cls in ("decision.mulligan", "draft.pick", "coach.sideboard", "coach.question"):
        piv_payload, _ = local._build_payload(
            "sys",
            "usr",
            max_tokens=512,
            temperature=0.25,
            call_class=tac_cls,
            priority=None,
            enable_thinking=None,
            reasoning_effort=None,
            thinking_token_budget=None,
            response_format=None,
        )
        assert piv_payload["max_tokens"] >= 2048
        assert "reasoning_effort" not in piv_payload

    # Explicit enable_thinking=False on non-strategic call uses reasoning_effort="none"
    fast_payload, _ = local._build_payload(
        "sys",
        "quick",
        max_tokens=256,
        temperature=0.2,
        call_class="coach.advice",
        priority=None,
        enable_thinking=False,
        reasoning_effort=None,
        thinking_token_budget=None,
        response_format=None,
    )
    assert fast_payload["reasoning_effort"] == "none"

    # 2. Foreground priority defers new local background calls during active + cooldown window
    local_gate = LLMBackend(base_url="http://localhost:11434/v1", model="qwen3:8b", local_bg_cooldown_s=2.0)
    with local_gate.foreground_priority():
        assert local_gate.is_foreground_busy() is True
        skipped = local_gate.complete("sys", "bg", call_class="background.game_plan")
        assert is_skipped_call_text(skipped)
        assert "request cancelled (dropped)" in skipped
    # Still within cooldown immediately after foreground completes
    assert local_gate.is_foreground_busy() is True
    skipped_cd = local_gate.complete("sys", "bg", call_class="background.deck_playbook")
    assert "request cancelled (dropped)" in skipped_cd
    # Zero circuit-breaker failures recorded for skipped background work
    assert local_gate.circuit_snapshot()["consecutive_failures"] == 0

    # Control: hosted online backend never defers background calls via local cooldown
    hosted = LLMBackend(
        base_url=MTGACOACH_ONLINE_URL,
        model=MTGACOACH_ONLINE_MODEL,
        api_key="sk-test",
        provider_name="MTGA Coach Pro (Hosted)",
    )
    with hosted.foreground_priority():
        assert hosted.is_foreground_busy() is False

    # 3. Live local SSE streaming + real socket preemption when foreground arrives mid-background
    bg_started = threading.Event()
    bg_aborted = threading.Event()

    class _SSEHandler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            return

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            is_bg_req = body["messages"][-1]["content"] == "SLOW_BG"
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            if is_bg_req:
                bg_started.set()
                try:
                    for idx in range(100):
                        chunk = json.dumps(
                            {"choices": [{"delta": {"reasoning": f"step {idx} "}, "finish_reason": None}]}
                        )
                        self.wfile.write(f"data: {chunk}\n\n".encode())
                        self.wfile.flush()
                        time.sleep(0.05)
                except (BrokenPipeError, ConnectionResetError, OSError):
                    bg_aborted.set()
                return

            # Fast foreground SSE response (with reasoning + content chunks)
            for delta, fin in [
                ({"reasoning": "check lethal"}, None),
                ({"content": "Cast Swords "}, None),
                ({"content": "to Plowshares."}, None),
                ({}, "stop"),
            ]:
                chunk = json.dumps({"choices": [{"delta": delta, "finish_reason": fin}]})
                self.wfile.write(f"data: {chunk}\n\n".encode())
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()

    server = ThreadingHTTPServer(("127.0.0.1", 0), _SSEHandler)
    port = server.server_address[1]
    srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
    srv_thread.start()
    try:
        live_local = LLMBackend(
            base_url=f"http://127.0.0.1:{port}/v1",
            model="qwen3:8b",
            local_bg_cooldown_s=1.0,
        )
        bg_result: list[str] = []

        def _run_bg():
            bg_result.append(live_local.complete("sys", "SLOW_BG", call_class="background.game_plan"))

        bg_thread = threading.Thread(target=_run_bg, daemon=True)
        bg_thread.start()
        assert bg_started.wait(timeout=3.0)

        t0 = time.monotonic()
        fg_out = live_local.complete("sys", "FAST_FG", call_class="coach.advice")
        elapsed = time.monotonic() - t0
        bg_thread.join(timeout=3.0)

        assert fg_out == "Cast Swords to Plowshares."
        assert elapsed < 2.0
        assert bg_aborted.wait(timeout=3.0)
        assert len(bg_result) == 1
        assert "request cancelled (dropped)" in bg_result[0]
        assert live_local.circuit_snapshot()["consecutive_failures"] == 0
    finally:
        server.shutdown()
        server.server_close()


def test_local_streaming_edge_cases_mulligan_abort_and_session_hooks() -> None:
    """Verify chunked SSE, JSON fallback, 400 retry, deadline, mulligan abort_tactical, and session gating."""
    import time
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    mulligan_in_prefill = threading.Event()
    mulligan_release = threading.Event()
    advice_streaming = threading.Event()
    question_started = threading.Event()
    question_release = threading.Event()
    retry_bodies: list[dict] = []

    class _EdgeHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_args):
            return

        def _send_chunk(self, payload_bytes: bytes) -> None:
            header = f"{len(payload_bytes):x}\r\n".encode("ascii")
            self.wfile.write(header + payload_bytes + b"\r\n")
            self.wfile.flush()

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            tag = body["messages"][-1]["content"]

            if tag == "CHUNKED_SSE":
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Transfer-Encoding", "chunked")
                self.send_header("Connection", "close")
                self.end_headers()
                for line in (
                    b'data: {"choices":[{"delta":{"reasoning":"math"}}]}\n\n',
                    b'data: {"choices":[{"message":{"content":"Attack all."},"finish_reason":"stop"}]}\n\n',
                    b"data: [DONE]\n\n",
                ):
                    self._send_chunk(line)
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()
                return

            if tag == "PLAIN_JSON":
                raw = json.dumps(
                    {"choices": [{"finish_reason": "stop", "message": {"content": "Keep hand."}}]}
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(raw)
                return

            if tag == "RETRY_400":
                retry_bodies.append(body)
                if "response_format" in body or "reasoning_effort" in body:
                    err = b"unsupported field"
                    self.send_response(400)
                    self.send_header("Content-Length", str(len(err)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(err)
                    return
                raw = json.dumps(
                    {"choices": [{"finish_reason": "stop", "message": {"content": "Retry ok."}}]}
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(raw)
                return

            if tag == "INCOMPLETE_SSE":
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(b'data: {"choices":[{"delta":{"reasoning":"cut off"}}]}\n\n')
                self.wfile.flush()
                return

            if tag == "SLOW_STREAM_DEADLINE":
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Connection", "close")
                self.end_headers()
                try:
                    for _ in range(40):
                        self.wfile.write(b'data: {"choices":[{"delta":{"reasoning":"tick"}}]}\n\n')
                        self.wfile.flush()
                        time.sleep(0.05)
                except OSError:
                    pass
                return

            if tag == "MULLIGAN_PREFILL":
                # Simulate prompt-eval pause before headers arrive
                mulligan_in_prefill.set()
                mulligan_release.wait(timeout=5.0)
                return

            if tag == "ADVICE_STREAM":
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Connection", "close")
                self.end_headers()
                advice_streaming.set()
                try:
                    for _ in range(60):
                        self.wfile.write(b'data: {"choices":[{"delta":{"reasoning":"wait"}}]}\n\n')
                        self.wfile.flush()
                        time.sleep(0.05)
                except OSError:
                    pass
                return

            if tag == "QUESTION_SAFE":
                question_started.set()
                question_release.wait(timeout=3.0)
                raw = json.dumps(
                    {"choices": [{"finish_reason": "stop", "message": {"content": "Two outs left."}}]}
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(raw)

    server = ThreadingHTTPServer(("127.0.0.1", 0), _EdgeHandler)
    port = server.server_address[1]
    srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
    srv_thread.start()
    try:
        be = LLMBackend(base_url=f"http://127.0.0.1:{port}/v1", model="qwen3:8b", local_bg_cooldown_s=1.0)

        # (a) Chunked HTTP/1.1 SSE + choice.message fallback
        assert be.complete("sys", "CHUNKED_SSE", call_class="coach.advice") == "Attack all."

        # (b) Plain application/json fallback
        assert be.complete("sys", "PLAIN_JSON", call_class="coach.advice") == "Keep hand."

        # (c) HTTP 400 strips response_format + reasoning_effort and succeeds on retry
        assert (
            be.complete(
                "sys",
                "RETRY_400",
                call_class="coach.advice",
                enable_thinking=False,
                response_format={"type": "json_object"},
            )
            == "Retry ok."
        )
        assert len(retry_bodies) == 2
        assert "response_format" in retry_bodies[0] and "reasoning_effort" in retry_bodies[0]
        assert "response_format" not in retry_bodies[1] and "reasoning_effort" not in retry_bodies[1]

        # (d) Mid-stream incomplete SSE records a failure rather than silently succeeding
        inc = be.complete("sys", "INCOMPLETE_SSE", call_class="coach.advice")
        assert inc.startswith("[BACKEND ERROR]")
        assert be.circuit_snapshot()["consecutive_failures"] == 1
        assert be.complete("sys", "PLAIN_JSON", call_class="coach.advice") == "Keep hand."
        assert be.circuit_snapshot()["consecutive_failures"] == 0

        # (e) Total wall-clock deadline fires even when server dribbles tokens every 50ms
        t0 = time.monotonic()
        timed_out = be.complete(
            "sys", "SLOW_STREAM_DEADLINE", call_class="coach.advice", request_timeout_s=0.25
        )
        assert timed_out.startswith("[BACKEND ERROR]")
        assert (time.monotonic() - t0) < 1.5
        assert be.complete("sys", "PLAIN_JSON", call_class="coach.advice") == "Keep hand."

        # (f) abort_tactical() cancels decision.mulligan mid-prefill with zero failures
        mull_ev = threading.Event()
        be.set_tactical_cancel_event(mull_ev)
        mull_out: list[str] = []
        t_mull = threading.Thread(
            target=lambda: mull_out.append(
                be.complete("sys", "MULLIGAN_PREFILL", call_class="decision.mulligan")
            ),
            daemon=True,
        )
        t_mull.start()
        assert mulligan_in_prefill.wait(timeout=3.0)
        t0 = time.monotonic()
        be.abort_tactical()
        t_mull.join(timeout=3.0)
        mulligan_release.set()
        be.set_tactical_cancel_event(None)
        assert (time.monotonic() - t0) < 1.5
        assert mull_out == ["[BACKEND ERROR] request cancelled"]
        assert be.circuit_snapshot()["consecutive_failures"] == 0

        # (g) abort_tactical() cancels streaming coach.advice WITHOUT killing concurrent coach.question
        adv_ev = threading.Event()
        be.set_tactical_cancel_event(adv_ev)
        adv_out: list[str] = []
        q_out: list[str] = []
        t_adv = threading.Thread(
            target=lambda: adv_out.append(be.complete("sys", "ADVICE_STREAM", call_class="coach.advice")),
            daemon=True,
        )
        t_q = threading.Thread(
            target=lambda: q_out.append(be.complete("sys", "QUESTION_SAFE", call_class="coach.question")),
            daemon=True,
        )
        t_adv.start()
        t_q.start()
        assert advice_streaming.wait(timeout=3.0)
        assert question_started.wait(timeout=3.0)
        be.abort_tactical()
        t_adv.join(timeout=3.0)
        question_release.set()
        t_q.join(timeout=3.0)
        be.set_tactical_cancel_event(None)
        assert adv_out == ["[BACKEND ERROR] request cancelled"]
        assert q_out == ["Two outs left."]
        assert be.circuit_snapshot()["consecutive_failures"] == 0

        # (h) OpenCoachSession skips _maybe_refresh_game_plan when foreground is busy
        #     and calls abort_tactical() when _on_log_chunk sees the decision window advance
        session = OpenCoachSession(backend=be)
        reforms: list[bool] = []
        aborted_calls: list[bool] = []

        class _FakeMgr:
            def request_reform(self, *_a, **_kw):
                reforms.append(True)

        session.coach._game_plan_mgr = _FakeMgr()  # type: ignore[assignment]
        snap = {"turn": {"turn_number": 3, "phase": "Phase_Main1"}}
        with be.foreground_priority():
            session._maybe_refresh_game_plan(snap)
        assert reforms == []

        stale_ev = threading.Event()
        session._active_advice_window = (None, None, 1, "Phase_Main1", "", "")
        session._active_advice_cancel = stale_ev
        orig_abort = be.abort_tactical
        be.abort_tactical = lambda: (aborted_calls.append(True), orig_abort())[1]  # type: ignore[method-assign]
        chunk = (
            "[UnityCrossThreadLogger]12/19/2026 7:00:00 PM: Match to Player: GreToClientEvent\n"
            + json.dumps(
                {
                    "greToClientEvent": {
                        "greToClientMessages": [
                            {
                                "type": "GREMessageType_GameStateMessage",
                                "systemSeatIds": [1],
                                "gameStateMessage": {
                                    "gameStateId": 99,
                                    "turnInfo": {
                                        "turnNumber": 2,
                                        "activePlayer": 1,
                                        "priorityPlayer": 1,
                                        "phase": "Phase_Main1",
                                    },
                                    "players": [
                                        {"systemSeatNumber": 1, "lifeTotal": 20},
                                        {"systemSeatNumber": 2, "lifeTotal": 20},
                                    ],
                                },
                            }
                        ]
                    }
                }
            )
            + "\n"
        )
        session._on_log_chunk(chunk)
        assert stale_ev.is_set()
        assert aborted_calls == [True]
    finally:
        server.shutdown()
        server.server_close()


def test_local_client_thinking_budget_and_brawl_deck_trimming() -> None:
    """Verify local tactical client-side thinking cap + Pass 2 finalizer, strategic exemption, and Brawl trimming."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    seen_reqs: list[dict] = []
    pass2_started = threading.Event()
    release_pass2 = threading.Event()

    class _BudgetHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_args):
            return

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            seen_reqs.append(body)
            user_text = body["messages"][-1]["content"]

            # Pass 1 HTTP 400 when response_format is sent (triggers Pass 1 retry still capped!)
            if "RETRY_PASS1_400" in user_text and "response_format" in body:
                err = b"unsupported response_format"
                self.send_response(400)
                self.send_header("Content-Length", str(len(err)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(err)
                return

            # Pass 2 finalizer (has reasoning_effort="none")
            if body.get("reasoning_effort") == "none":
                if "RETRY_PASS2_400" in user_text:
                    err = b"unsupported reasoning_effort"
                    self.send_response(400)
                    self.send_header("Content-Length", str(len(err)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(err)
                    return
                if "ABORT_IN_PASS2" in user_text:
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    try:
                        self.wfile.write(b'data: {"choices":[{"delta":{"content":"Hold "}}]}\n\n')
                        self.wfile.flush()
                        pass2_started.set()
                        release_pass2.wait(timeout=5.0)
                    except OSError:
                        pass
                    return
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(
                    b'data: {"choices":[{"delta":{"content":"Cast Beast Within on Teval."},"finish_reason":"stop"}]}\n\n'
                )
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()
                return

            # Retry after Pass 2 HTTP 400 (reasoning_effort stripped)
            if "Output ONLY the final answer now." in user_text:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(
                    b'data: {"choices":[{"delta":{"content":"Fallback answer ok."},"finish_reason":"stop"}]}\n\n'
                )
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()
                return

            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Connection", "close")
            self.end_headers()

            if user_text == "SHORT_THINK":
                # Finishes thinking within 2 chunks (< cap) -> single pass!
                self.wfile.write(b'data: {"choices":[{"delta":{"reasoning":"quick check "}}]}\n\n')
                self.wfile.write(b'data: {"choices":[{"delta":{"reasoning":"lethal!"}}]}\n\n')
                self.wfile.write(
                    b'data: {"choices":[{"delta":{"content":"Attack for lethal."},"finish_reason":"stop"}]}\n\n'
                )
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()
                return

            if user_text == "WHITESPACE_ONLY_THINK":
                # Whitespace-only reasoning chunks hit cap -> Pass 2 must not emit empty notes block
                try:
                    for _ in range(10):
                        self.wfile.write(b'data: {"choices":[{"delta":{"reasoning":"   "}}]}\n\n')
                        self.wfile.flush()
                except OSError:
                    pass
                return

            if user_text == "DRAFT_MEDIUM_THINK":
                # 12 reasoning chunks: > tactical cap (4), < draft cap (224) -> completes in 1 pass
                for idx in range(12):
                    line = json.dumps({"choices": [{"delta": {"reasoning": f"pick {idx} "}}]})
                    self.wfile.write(f"data: {line}\n\n".encode())
                self.wfile.write(
                    b'data: {"choices":[{"delta":{"content":"Pick Removal."},"finish_reason":"stop"}]}\n\n'
                )
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()
                return

            if user_text == "STRATEGIC_LONG":
                # Strategic calls emit 230 reasoning chunks (> both tactical 4 and draft 224) -> uncapped!
                for idx in range(230):
                    line = json.dumps({"choices": [{"delta": {"reasoning": f"p{idx} "}}]})
                    self.wfile.write(f"data: {line}\n\n".encode())
                self.wfile.write(
                    b'data: {"choices":[{"delta":{"content":"{\\"plan\\": \\"ramp\\"}"},"finish_reason":"stop"}]}\n\n'
                )
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()
                return

            # Tactical rambling stream (100 reasoning chunks -> triggers Pass 1 cap -> Pass 2)
            try:
                for idx in range(100):
                    line = json.dumps({"choices": [{"delta": {"reasoning": f"step{idx} "}}]})
                    self.wfile.write(f"data: {line}\n\n".encode())
                    self.wfile.flush()
            except OSError:
                pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), _BudgetHandler)
    port = server.server_address[1]
    srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
    srv_thread.start()
    try:
        be = LLMBackend(
            base_url=f"http://127.0.0.1:{port}/v1",
            model="qwen3:8b",
            local_tactical_thinking_budget=4,
            local_bg_cooldown_s=0.0,
        )

        # 1. Tactical rambling hits client-side cap (4 chunks) and completes cleanly via Pass 2
        seen_reqs.clear()
        out = be.complete("sys", "RAMBLE_TACTICAL", call_class="coach.advice")
        assert out == "Cast Beast Within on Teval."
        assert len(seen_reqs) == 2
        assert "reasoning_effort" not in seen_reqs[0]
        assert seen_reqs[1]["reasoning_effort"] == "none"
        assert seen_reqs[1]["max_tokens"] == 1024
        assert "RAMBLE_TACTICAL" in seen_reqs[1]["messages"][-1]["content"]
        assert "step0 step1 step2 step3" in seen_reqs[1]["messages"][-1]["content"]
        assert be.circuit_snapshot()["consecutive_failures"] == 0

        # 2. Control: short thinking completes in 1 pass without invoking Pass 2
        seen_reqs.clear()
        short_out = be.complete("sys", "SHORT_THINK", call_class="coach.advice")
        assert short_out == "Attack for lethal."
        assert len(seen_reqs) == 1

        # 3. Control: strategic calls are NEVER capped (even > 224 chunks), while draft.pick and
        #    coach.sideboard use the higher 224-chunk budget rather than the 4-chunk tactical cap.
        for strat_cls in ("background.game_plan", "background.deck_playbook", "draft.build"):
            seen_reqs.clear()
            strat_out = be.complete("sys", "STRATEGIC_LONG", call_class=strat_cls)
            assert strat_out == '{"plan": "ramp"}'
            assert len(seen_reqs) == 1
        for draft_cls in ("draft.pick", "coach.sideboard"):
            seen_reqs.clear()
            draft_out = be.complete("sys", "DRAFT_MEDIUM_THINK", call_class=draft_cls)
            assert draft_out == "Pick Removal."
            assert len(seen_reqs) == 1

        # 4. Pass 2 HTTP 400 retry strips reasoning_effort, restores >=2048 max_tokens, and succeeds
        seen_reqs.clear()
        retry_out = be.complete("sys", "RETRY_PASS2_400", call_class="coach.advice")
        assert retry_out == "Fallback answer ok."
        assert len(seen_reqs) == 3
        assert seen_reqs[1].get("reasoning_effort") == "none"
        assert seen_reqs[1]["max_tokens"] == 1024
        assert "reasoning_effort" not in seen_reqs[2]
        assert seen_reqs[2]["max_tokens"] >= 2048
        assert be.circuit_snapshot()["consecutive_failures"] == 0

        # 5. Pass 1 HTTP 400 retry strips response_format, then hits cap and completes cleanly via Pass 2
        #    without re-sending response_format.
        seen_reqs.clear()
        p1_retry_out = be.complete(
            "sys",
            "RETRY_PASS1_400",
            call_class="coach.advice",
            response_format={"type": "json_object"},
        )
        assert p1_retry_out == "Cast Beast Within on Teval."
        assert len(seen_reqs) == 3
        assert "response_format" in seen_reqs[0]
        assert "response_format" not in seen_reqs[1]
        assert "response_format" not in seen_reqs[2]
        assert seen_reqs[2].get("reasoning_effort") == "none"
        assert be.circuit_snapshot()["consecutive_failures"] == 0

        # 6. Whitespace-only reasoning deltas do not emit an empty [Reasoning notes completed:] block
        seen_reqs.clear()
        ws_out = be.complete("sys", "WHITESPACE_ONLY_THINK", call_class="coach.advice")
        assert ws_out == "Cast Beast Within on Teval."
        assert "[Reasoning notes completed:" not in seen_reqs[1]["messages"][-1]["content"]
        assert "Output ONLY the final answer now." in seen_reqs[1]["messages"][-1]["content"]

        # 7. abort_tactical() firing during Pass 2 cancels cleanly with zero circuit-breaker failures
        seen_reqs.clear()
        pass2_started.clear()
        release_pass2.clear()
        cancel_ev = threading.Event()
        be.set_tactical_cancel_event(cancel_ev)
        abort_result: list[str] = []

        def _run_abort_target() -> None:
            abort_result.append(be.complete("sys", "ABORT_IN_PASS2", call_class="coach.advice"))

        t = threading.Thread(target=_run_abort_target)
        t.start()
        assert pass2_started.wait(timeout=3.0), "Pass 2 never started"
        be.abort_tactical()
        t.join(timeout=3.0)
        release_pass2.set()
        be.set_tactical_cancel_event(None)
        assert abort_result == ["[BACKEND ERROR] request cancelled"]
        assert be.circuit_snapshot()["consecutive_failures"] == 0

        # 8. OpenCoachSession trims 99-card Brawl deck_cards on local_compact routine & non-library
        #    turns, while preserving deck_cards for real GRE SelectN search/scry/surveil decisions,
        #    groupContext searches, ask_question, and hosted_full.
        seen_deck_lens: list[tuple[str, int]] = []
        sess = OpenCoachSession(backend=be)
        sess.game_state.deck_cards = list(range(80001, 80100))
        sess.apply_gre_event(
            {
                "greToClientEvent": {
                    "greToClientMessages": [
                        {
                            "type": "GREMessageType_GameStateMessage",
                            "systemSeatIds": [1],
                            "gameStateMessage": {
                                "gameStateId": 10,
                                "turnInfo": {
                                    "turnNumber": 5,
                                    "activePlayer": 1,
                                    "priorityPlayer": 1,
                                    "phase": "Phase_Main1",
                                },
                                "players": [
                                    {"systemSeatNumber": 1, "lifeTotal": 25},
                                    {"systemSeatNumber": 2, "lifeTotal": 25},
                                ],
                            },
                        }
                    ]
                }
            }
        )

        def _capture_advice(state, *, question=None, **_kw):
            seen_deck_lens.append(("q" if question else "turn", len(state.get("deck_cards") or [])))
            return "Play Forest."

        sess.coach.get_advice = _capture_advice  # type: ignore[method-assign]

        # Routine local_compact turn -> deck_cards omitted
        sess.request_advice(force=True, trigger="new_turn")
        # Real GRE SelectNReq Scry -> deck_cards preserved
        sess.apply_gre_event(
            {
                "greToClientEvent": {
                    "greToClientMessages": [
                        {
                            "type": "GREMessageType_SelectNReq",
                            "systemSeatIds": [1],
                            "selectNReq": {
                                "minSel": 0,
                                "maxSel": 2,
                                "context": {"context": "SelectionContext_Scry"},
                                "ids": [101, 102],
                            },
                        }
                    ]
                }
            }
        )
        sess.request_advice(force=True, trigger="decision_required")
        # SelectNReq with groupContext search inside context_raw -> deck_cards preserved
        sess.game_state.pending_decision = "Select Cards"
        sess.game_state.decision_context = {
            "type": "select_n",
            "context_raw": {"groupContext": "GroupingContext_SearchLibrary"},
        }
        sess.game_state.publish_snapshot()
        sess.request_advice(force=True, trigger="decision_required")
        # Non-library SelectNReq (Discard) -> deck_cards still omitted on local_compact
        sess.apply_gre_event(
            {
                "greToClientEvent": {
                    "greToClientMessages": [
                        {
                            "type": "GREMessageType_SelectNReq",
                            "systemSeatIds": [1],
                            "selectNReq": {
                                "minSel": 1,
                                "maxSel": 1,
                                "context": {"context": "SelectionContext_Discard"},
                                "ids": [103],
                            },
                        }
                    ]
                }
            }
        )
        sess.request_advice(force=True, trigger="decision_required")
        sess.game_state.pending_decision = None
        sess.game_state.decision_context = None
        sess.game_state.publish_snapshot()
        # Ask question ("What are my outs?") -> deck_cards preserved
        sess.ask_question("What are my outs?")
        # Hosted full profile -> deck_cards preserved on routine turn
        be.prompt_profile = "hosted_full"
        sess.request_advice(force=True, trigger="new_turn")

        assert seen_deck_lens == [
            ("turn", 0),
            ("turn", 99),
            ("turn", 99),
            ("turn", 0),
            ("q", 99),
            ("turn", 99),
        ]
    finally:
        release_pass2.set()
        server.shutdown()
        server.server_close()


def test_second_and_third_mulligan_refire_cancel_stale_and_dedup() -> None:
    """Clicking Mulligan fires advice for Mulligan #2/#3 with exact mulligan_count, cancels stale #1, and deduplicates."""
    import time

    from arenamcp.mulligan_policy import mulligans_from_state
    from arenamcp.open_coach import OpenCoachSession, build_coach_snapshot

    sess = OpenCoachSession()
    m1_started = threading.Event()
    m1_release = threading.Event()
    fired: list[tuple[str | None, str | None, int | None, list[int]]] = []
    fired_lock = threading.Lock()
    cancel_events: list[threading.Event] = []

    def _capture_req(*, force: bool = False, trigger: str | None = None, threat=None) -> str:
        snap = build_coach_snapshot(sess.game_state)
        entry = (
            trigger,
            snap.get("pending_decision"),
            mulligans_from_state(snap),
            [int(c.get("instance_id") or 0) for c in (snap.get("hand") or [])],
        )
        with fired_lock:
            idx = len(fired)
            fired.append(entry)
        if idx == 0:
            # Simulate Mulligan #1 advice still in-flight when user clicks Mulligan
            ev = threading.Event()
            with sess._lock:
                sess._active_advice_window = sess._decision_window(snap)
                sess._active_advice_cancel = ev
            cancel_events.append(ev)
            m1_started.set()
            m1_release.wait(timeout=3.0)
        return "Keep."

    sess.request_advice = _capture_req  # type: ignore[method-assign]

    def _emit_gre(messages: list[dict]) -> None:
        payload = {"greToClientEvent": {"greToClientMessages": messages}}
        sess._on_log_chunk("[UnityCrossThreadLogger]GreToClientEvent\n" + json.dumps(payload) + "\n")

    def _wait_fired(expected: int) -> None:
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            with fired_lock:
                if len(fired) >= expected:
                    return
            time.sleep(0.01)

    # 1. Opening hand (Mulligan #1, mulliganCount omitted -> 0)
    _emit_gre(
        [
            {
                "type": "GREMessageType_GameStateMessage",
                "systemSeatIds": [1],
                "gameStateMessage": {
                    "gameStateId": 2,
                    "gameInfo": {"matchID": "mull-test-1", "gameNumber": 1},
                    "players": [
                        {"systemSeatNumber": 1, "lifeTotal": 20},
                        {"systemSeatNumber": 2, "lifeTotal": 20},
                    ],
                    "zones": [
                        {
                            "zoneId": 31,
                            "type": "ZoneType_Hand",
                            "ownerSeatId": 1,
                            "objectInstanceIds": [165, 164],
                        }
                    ],
                    "gameObjects": [
                        {"instanceId": 165, "grpId": 80001, "zoneId": 31, "ownerSeatId": 1},
                        {"instanceId": 164, "grpId": 80002, "zoneId": 31, "ownerSeatId": 1},
                    ],
                },
            },
            {
                "type": "GREMessageType_MulliganReq",
                "systemSeatIds": [1],
                "mulliganReq": {"mulliganType": "MulliganType_London"},
            },
        ]
    )
    assert m1_started.wait(timeout=2.0), "Mulligan #1 advice did not fire"

    # 2. Opposite control: benign GRE update during Mulligan #1 (same hand & mull=0)
    #    must NOT cancel in-flight Mulligan #1 or fire a duplicate trigger.
    _emit_gre(
        [
            {
                "type": "GREMessageType_GameStateMessage",
                "systemSeatIds": [1],
                "gameStateMessage": {
                    "gameStateId": 3,
                    "players": [{"systemSeatNumber": 2, "lifeTotal": 20}],
                },
            }
        ]
    )
    time.sleep(0.05)
    assert not cancel_events[0].is_set()
    with fired_lock:
        assert len(fired) == 1

    # 3. Player clicks Mulligan -> Arena sends new hand [285, 284] + players[].mulliganCount=1 + PromptReq
    #    BEFORE MulliganReq arrives. Must cancel stale Mulligan #1 AND fire Mulligan #2 with mull=1!
    _emit_gre(
        [
            {
                "type": "GREMessageType_GameStateMessage",
                "systemSeatIds": [1],
                "gameStateMessage": {
                    "gameStateId": 4,
                    "players": [{"systemSeatNumber": 1, "lifeTotal": 20, "mulliganCount": 1}],
                    "zones": [
                        {
                            "zoneId": 31,
                            "type": "ZoneType_Hand",
                            "ownerSeatId": 1,
                            "objectInstanceIds": [285, 284],
                        }
                    ],
                    "gameObjects": [
                        {"instanceId": 285, "grpId": 80003, "zoneId": 31, "ownerSeatId": 1},
                        {"instanceId": 284, "grpId": 80004, "zoneId": 31, "ownerSeatId": 1},
                    ],
                },
            },
            {
                "type": "GREMessageType_PromptReq",
                "systemSeatIds": [1],
                "promptReq": {"prompt": {"text": "Waiting for opponent"}},
            },
        ]
    )
    m1_release.set()
    assert cancel_events[0].is_set(), "Mulligan #2 must cancel stale in-flight Mulligan #1 advice"
    _wait_fired(2)

    # 4. Opposite control: MulliganReq(mulliganCount=1) arriving ~300ms later for the exact same
    #    [285, 284] hand must deduplicate cleanly (NO duplicate Mulligan #2 trigger!).
    _emit_gre(
        [
            {
                "type": "GREMessageType_MulliganReq",
                "systemSeatIds": [1],
                "mulliganReq": {"mulliganType": "MulliganType_London", "mulliganCount": 1},
            }
        ]
    )
    time.sleep(0.05)
    with fired_lock:
        assert len(fired) == 2

    # 5. Player clicks Mulligan a 2nd time (mulligan to 5): new hand [385, 384] with omitted
    #    players[].mulliganCount first, then MulliganReq(mulliganCount=2) -> must fire for new hand
    #    and re-fire when mulliganCount increments from 1 -> 2.
    _emit_gre(
        [
            {
                "type": "GREMessageType_GameStateMessage",
                "systemSeatIds": [1],
                "gameStateMessage": {
                    "gameStateId": 5,
                    "zones": [
                        {
                            "zoneId": 31,
                            "type": "ZoneType_Hand",
                            "ownerSeatId": 1,
                            "objectInstanceIds": [385, 384],
                        }
                    ],
                    "gameObjects": [
                        {"instanceId": 385, "grpId": 80005, "zoneId": 31, "ownerSeatId": 1},
                        {"instanceId": 384, "grpId": 80006, "zoneId": 31, "ownerSeatId": 1},
                    ],
                },
            }
        ]
    )
    _wait_fired(3)
    _emit_gre(
        [
            {
                "type": "GREMessageType_MulliganReq",
                "systemSeatIds": [1],
                "mulliganReq": {"mulliganType": "MulliganType_London", "mulliganCount": 2},
            }
        ]
    )
    _wait_fired(4)

    # 6. Player clicks Keep -> GroupReq(GroupingContext_LondonMulligan) fires Mulligan Bottom with mull=2
    _emit_gre(
        [
            {
                "type": "GREMessageType_GroupReq",
                "systemSeatIds": [1],
                "groupReq": {
                    "instanceIds": [385, 384],
                    "context": "GroupingContext_LondonMulligan",
                },
            }
        ]
    )
    _wait_fired(5)

    with fired_lock:
        assert fired == [
            ("decision_required", "Mulligan", 0, [165, 164]),
            ("decision_required", "Mulligan", 1, [285, 284]),
            ("decision_required", "Mulligan", 1, [385, 384]),
            ("decision_required", "Mulligan", 2, [385, 384]),
            ("decision_required", "Mulligan Bottom", 2, [385, 384]),
        ]
