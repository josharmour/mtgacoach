"""Workstream 3 (Flywheel Prerequisite #0) tests:
- End-to-end non-PII trace correlation metadata in ProxyBackend
- Exact 1:1 Langfuse trace join + legacy time-window fallback
- Redacted human-takeover & disengagement telemetry in autopilot + match_bundle
"""

from __future__ import annotations

import copy
import gzip
import importlib.util
import io
import json
import logging
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from tests.proxy_fakes import FakeAPIError, FakeClient, make_backend, ok_stream

from arenamcp import autopilot as autopilot_module
from arenamcp import autopilot_telemetry as at
from arenamcp import match_bundle as mb
from arenamcp.action_planner import ActionType, GameAction
from arenamcp.autopilot import AutopilotConfig, AutopilotEngine
from arenamcp.autopilot_bug_capture import AutopilotBugCapture, load_recovery_summary_from_files
from arenamcp.backends import proxy
from arenamcp.standalone_autopilot_capture import _AutopilotCaptureMixin

REPO_ROOT = Path(__file__).resolve().parents[1]
LANGFUSE_PATH = REPO_ROOT / "tools" / "match_review" / "langfuse.py"


def _load_langfuse_module():
    if not LANGFUSE_PATH.is_file():
        pytest.skip("dev-only gitignored tools/match_review/langfuse.py not present")
    spec = importlib.util.spec_from_file_location("match_review_langfuse_test", LANGFUSE_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(autouse=True)
def _clean_flywheel_state(monkeypatch):
    """Isolate process-wide trace context, metadata rejections, and takeover stores."""
    proxy.clear_active_match_context()
    proxy.reset_metadata_state()
    at.clear_takeover_events()
    monkeypatch.setattr(mb, "_bundled_match_ids", set())
    yield
    proxy.clear_active_match_context()
    proxy.reset_metadata_state()
    at.clear_takeover_events()


# ===========================================================================
# 1. Proxy trace context, LiteLLM metadata injection, zero-PII & controls
# ===========================================================================


def test_trace_context_injects_litellm_metadata_headers_and_metrics(monkeypatch, caplog):
    monkeypatch.setattr(
        proxy,
        "get_client_metadata",
        lambda: {"install_id": "inst_abcdef123456", "version": "4.0.237", "frontend": "pyside"},
    )
    be = make_backend([ok_stream("Cast Lightning Bolt.")])

    with caplog.at_level(logging.INFO, logger=proxy.__name__):
        with proxy.trace_context(
            match_id="match-1234-abcd",
            decision_seq=7,
            call_class="decision.typed",
            policy_version="policy-v3",
            deck_hash="sha256:0123456789abcdef",
        ) as outer:
            assert outer["match_id"] == "match-1234-abcd"
            with proxy.trace_context(decision_seq=8, correlation_id="corr_7788"):
                ans = be.complete("sys", "user")
            # Inner override exited; outer remains intact.
            assert proxy.get_trace_context()["decision_seq"] == 7

    assert ans == "Cast Lightning Bolt."
    assert proxy.get_trace_context() == {}

    sent = be._client.calls[0]
    meta = sent["extra_body"]["metadata"]
    assert meta == {
        "match_id": "match-1234-abcd",
        "decision_seq": 8,
        "call_class": "decision.typed",
        "install_id": "inst_abcdef123456",
        "app_version": "4.0.237",
        "policy_version": "policy-v3",
        "deck_hash": "sha256:0123456789abcdef",
        "correlation_id": "corr_7788",
        "trace_id": "match-1234-abcd:d8",
    }
    assert sent["extra_headers"] == {
        "X-MTGACoach-Trace-Match": "match-1234-abcd",
        "X-MTGACoach-Decision-Seq": "8",
    }
    metrics = be.last_request_metrics
    assert metrics["match_id"] == "match-1234-abcd"
    assert metrics["decision_seq"] == 8
    assert metrics["trace_id"] == "match-1234-abcd:d8"
    assert "'trace_id': 'match-1234-abcd:d8'" in caplog.text
    assert "'decision_seq': 8" in caplog.text


def test_active_match_context_propagates_to_worker_threads_and_clears():
    proxy.set_active_match_context(
        match_id="match-thread-99",
        policy_version="v2.1",
        deck_hash="abcd1234",
    )
    be = make_backend([ok_stream("Plan ready")])
    captured: list[dict] = []

    def worker() -> None:
        with proxy.trace_context(decision_seq=4):
            be.complete("sys", "user", call_class="background.game_plan")
            captured.append(be._client.calls[-1]["extra_body"]["metadata"])

    t = threading.Thread(target=worker)
    t.start()
    t.join(timeout=5)
    assert len(captured) == 1
    assert captured[0]["match_id"] == "match-thread-99"
    assert captured[0]["decision_seq"] == 4
    assert captured[0]["policy_version"] == "v2.1"
    assert captured[0]["deck_hash"] == "abcd1234"
    assert captured[0]["call_class"] == "background.game_plan"

    proxy.set_active_match_context(None)
    assert proxy.get_trace_context() == {}


def test_zero_pii_enforcement_blocks_emails_keys_names_and_paths(monkeypatch, caplog):
    monkeypatch.setattr(
        proxy,
        "get_client_metadata",
        lambda: {"install_id": "inst_clean_99", "version": "4.0.237", "frontend": "pyside"},
    )
    be = proxy.ProxyBackend.create_online(license_key="sk-live-secret-license-9999")
    be._client = FakeClient([ok_stream("ok")])

    with caplog.at_level(logging.DEBUG, logger=proxy.__name__):
        with proxy.trace_context(
            match_id="match-clean-1",
            decision_seq=2,
            policy_version="Alice#12345",  # MTGA tag rejected (#)
            deck_hash="user@example.com",  # email rejected (@)
            correlation_id="sk-secret-token-12345",  # secret prefix rejected
            trace_id="/Users/alice/private",  # home path rejected
            email="secret@example.com",  # non-allowlisted key dropped
            license_key="sk-live-secret-license-9999",
            player_name="PlayerOne#12345",
            account_id="T3MARZNUZRD4RDKHEA6GNFXM3M",
        ):
            be.complete("sys", "user", call_class="decision.typed")

    sent = be._client.calls[0]
    meta = sent["extra_body"]["metadata"]
    assert set(meta).issubset(proxy.ALLOWED_TRACE_METADATA_KEYS)
    assert meta["match_id"] == "match-clean-1"
    assert meta["decision_seq"] == 2
    assert "policy_version" not in meta
    assert "deck_hash" not in meta
    assert "correlation_id" not in meta
    assert meta["trace_id"] == "match-clean-1:d2"

    serialized = json.dumps(sent) + caplog.text
    for forbidden in (
        "secret@example.com",
        "user@example.com",
        "sk-live-secret-license-9999",
        "sk-secret-token-12345",
        "PlayerOne",
        "Alice#12345",
        "T3MARZNUZRD4RDKHEA6GNFXM3M",
        "/Users/alice",
    ):
        assert forbidden not in serialized


def test_opposite_controls_unconfigured_local_ollama_and_server_rejection():
    # 1. Bare non-online backend with no trace context does NOT inject metadata.
    bare = make_backend([ok_stream("ok")])
    assert bare.complete("sys", "user") == "ok"
    assert "metadata" not in bare._client.calls[0]["extra_body"]
    assert "extra_headers" not in bare._client.calls[0]
    assert bare.last_request_metrics["match_id"] is None
    assert bare.last_request_metrics["decision_seq"] is None
    assert bare.last_request_metrics["trace_id"] == bare.last_request_metrics["call_id"]

    # 2. Non-LiteLLM Ollama endpoint omits metadata even when trace_context is active.
    ollama = proxy.ProxyBackend(model="gemma3", base_url="http://localhost:11434/v1")
    ollama._client = FakeClient([ok_stream("ok")])
    with proxy.trace_context(match_id="match-ollama", decision_seq=1):
        assert ollama.complete("sys", "user") == "ok"
    assert "metadata" not in ollama._client.calls[0]["extra_body"]
    assert "extra_headers" not in ollama._client.calls[0]
    assert ollama.last_request_metrics["trace_id"] == "match-ollama:d1"

    # 3. Strict endpoint rejecting metadata with HTTP 400 drops it, retries once, and remembers.
    reject = FakeAPIError("400 Bad Request: unknown field 'metadata' in request body", status_code=400)
    strict = make_backend([reject, ok_stream("recovered"), ok_stream("next")])
    with proxy.trace_context(match_id="match-strict", decision_seq=5):
        assert strict.complete("sys", "user") == "recovered"
        assert strict.complete("sys", "user") == "next"
    assert len(strict._client.calls) == 3
    assert "metadata" in strict._client.calls[0]["extra_body"]
    assert "metadata" not in strict._client.calls[1]["extra_body"]
    assert "extra_headers" not in strict._client.calls[1]
    assert "metadata" not in strict._client.calls[2]["extra_body"]
    assert not proxy.metadata_enabled(strict._base_url, strict.model)


# ===========================================================================
# 2. Langfuse exact 1:1 join + legacy time-window fallback control
# ===========================================================================


def _iso_utc(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat().replace("+00:00", "Z")


def test_langfuse_exact_match_id_decision_seq_and_correlation_join():
    lf = _load_langfuse_module()
    t0 = 1791092500.0

    traces = [
        # Concurrent OTHER match at exact same timestamp — must be excluded!
        {
            "id": "other-m-d0",
            "timestamp": _iso_utc(t0),
            "latency": 0.9,
            "metadata": {"match_id": "other-match", "decision_seq": 0, "install_id": "inst_other"},
        },
        # Target match decision 0 via top-level metadata
        {
            "id": "target-m:d0",
            "timestamp": _iso_utc(t0 + 0.1),
            "latency": 1.2,
            "metadata": {"match_id": "target-m", "decision_seq": 0, "install_id": "inst_mine"},
        },
        # Target match decision 1 via LiteLLM nested requester_metadata + correlation_id
        {
            "id": "lf-gen-99",
            "timestamp": _iso_utc(t0 + 4.0),
            "latency": 2.4,
            "metadata": {
                "requester_metadata": {
                    "match_id": "target-m",
                    "decision_seq": 1,
                    "correlation_id": "corr_d1_abc",
                    "install_id": "inst_mine",
                }
            },
        },
    ]

    matched, mode = lf.match_traces_for_match(traces, match_id="target-m", install_id="inst_mine")
    assert mode == "exact_metadata"
    assert [t["id"] for t in matched] == ["target-m:d0", "lf-gen-99"]

    seq_only, seq_mode = lf.match_traces_for_match(traces, match_id="target-m", decision_seq=1)
    assert seq_mode == "exact_match_decision_seq"
    assert [t["id"] for t in seq_only] == ["lf-gen-99"]

    decisions = [
        {"decision_seq": 0, "timestamp": t0},
        {"decision_seq": 1, "timestamp": t0 + 4.2, "trace": {"correlation_id": "corr_d1_abc"}},
    ]
    joined = lf.join_decision_traces(decisions, traces, match_id="target-m")
    assert joined[0]["join_method"] == "exact_match_decision_seq"
    assert joined[0]["trace"]["id"] == "target-m:d0"
    assert joined[1]["join_method"] == "exact_correlation_id"
    assert joined[1]["trace"]["id"] == "lf-gen-99"

    summary = lf.summarize(matched, join_mode=mode)
    assert summary["traces"] == 2
    assert summary["join_mode"] == "exact_metadata"


def test_langfuse_legacy_fallback_and_cross_match_exclusion():
    lf = _load_langfuse_module()
    t0 = 1791092500.0

    legacy_traces = [
        {"id": "legacy-1", "timestamp": _iso_utc(t0 + 0.5), "latency": 1.1, "metadata": {}},
        {"id": "legacy-2", "timestamp": _iso_utc(t0 + 12.0), "latency": 1.8},
    ]
    matched, mode = lf.match_traces_for_match(legacy_traces, match_id="old-bundle-match")
    assert mode == "time_window_fallback"
    assert len(matched) == 2

    decisions = [
        {"timestamp": t0},
        {"timestamp": t0 + 11.5},
    ]
    joined = lf.join_decision_traces(decisions, legacy_traces, match_id="old-bundle-match", window_s=5.0)
    assert [j["join_method"] for j in joined] == ["time_window_fallback", "time_window_fallback"]
    assert [j["trace"]["id"] for j in joined] == ["legacy-1", "legacy-2"]

    # Opposite control: traces explicitly tagged with a DIFFERENT match_id must NOT fall back!
    foreign_only = [
        {"id": "other-1", "timestamp": _iso_utc(t0 + 0.2), "metadata": {"match_id": "different-match"}},
    ]
    foreign_matched, foreign_mode = lf.match_traces_for_match(foreign_only, match_id="my-match")
    assert foreign_matched == []
    assert foreign_mode == "none"
    foreign_joined = lf.join_decision_traces([{"timestamp": t0}], foreign_only, match_id="my-match")
    assert foreign_joined[0]["join_method"] == "unmatched"
    assert foreign_joined[0]["trace"] is None


def test_langfuse_fetch_traces_http_and_unconfigured_control(monkeypatch):
    lf = _load_langfuse_module()
    monkeypatch.setattr(lf, "ENV_FILE", Path("/nonexistent/match_review/.env"))
    for k in ("LANGFUSE_HOST", "LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY"):
        monkeypatch.delenv(k, raising=False)
    assert not lf.configured()
    assert lf.fetch_traces(datetime.now(), datetime.now(), match_id="m1") == []
    assert lf.fetch_traces_for_bundle({"match_id": "m1"}) == ([], "not_configured")

    monkeypatch.setenv("LANGFUSE_HOST", "http://langfuse.test")
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk-test")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-test")
    urls: list[str] = []

    def fake_urlopen(req, timeout=30):
        urls.append(req.full_url)
        if "/api/public/traces/match-1%3Ad3" in req.full_url:
            body = json.dumps({"id": "match-1:d3", "metadata": {"match_id": "match-1", "decision_seq": 3}})
        else:
            body = json.dumps(
                {
                    "data": [
                        {"id": "t-other", "metadata": {"match_id": "match-2", "decision_seq": 0}},
                        {"id": "t-hit", "metadata": {"match_id": "match-1", "decision_seq": 2}},
                    ]
                }
            )
        return io.BytesIO(body.encode("utf-8"))

    monkeypatch.setattr(lf.urllib.request, "urlopen", fake_urlopen)
    direct = lf.fetch_traces(None, None, trace_id="match-1:d3")
    assert [t["id"] for t in direct] == ["match-1:d3"]
    assert any("/api/public/traces/match-1%3Ad3" in u for u in urls)

    filtered = lf.fetch_traces(datetime.now(), datetime.now(), match_id="match-1", decision_seq=2)
    assert [t["id"] for t in filtered] == ["t-hit"]


# ===========================================================================
# 3. Takeover events, attribution, recovery diffs, redaction & consent gate
# ===========================================================================


class _DummyBridge:
    connected = True

    def connect(self):
        return True


def _make_engine(monkeypatch) -> AutopilotEngine:
    monkeypatch.setattr(autopilot_module, "get_bridge", lambda: _DummyBridge())
    eng = AutopilotEngine(
        planner=None,
        get_game_state=lambda: {},
        config=AutopilotConfig(dry_run=True),
    )
    eng._bug_report_fn = lambda *a, **k: None
    eng._last_exec_success_ts = 0.0
    return eng


class _Plan:
    def __init__(self, action):
        self.actions = [action]
        self.overall_strategy = "Tempo pressure"
        self.voice_advice = "Cast Arcane Signet"


def test_takeover_capture_attribution_and_self_recovery_exclusion(monkeypatch):
    eng = _make_engine(monkeypatch)
    planned = GameAction(action_type=ActionType.CAST_SPELL, card_name="Arcane Signet")
    state = {
        "match_id": "m-attr-1",
        "local_seat_id": 1,
        "opponent_name": "EvilOpponent#9999",
        "turn": {"turn_number": 3, "phase": "Phase_Main1", "active_player": 1},
        "players": [{"seat_id": 1, "life_total": 20, "is_local": True}, {"seat_id": 2, "life_total": 18}],
        "hand": [{"name": "Arcane Signet"}, {"name": "Lightning Bolt"}],
        "battlefield": [{"name": "Mountain", "owner_seat_id": 1}],
        "legal_actions": ["Cast Arcane Signet", "Cast Lightning Bolt", "Pass"],
    }

    # 1. Human override: autopilot planned Arcane Signet, human cast Lightning Bolt.
    eng._record_user_takeover(
        _Plan(planned),
        state,
        reason="plan_went_stale_after_llm",
        human_observed_action={"action_type": "cast_spell", "card_name": "Lightning Bolt"},
        decision_seq=5,
    )

    # 2. Human recovery: autopilot stalled / stuck and human executed the recovery.
    eng.record_takeover_event(
        game_state=state,
        trigger_reason="autopilot_stuck",
        autopilot_planned_action=planned,
        human_observed_action={"action_type": "select_x", "numeric_value": 2},
        decision_seq=6,
        automatic=True,
    )

    # 3. Unknown: plan expired with no observed human action.
    eng._record_user_takeover(
        _Plan(GameAction(action_type=ActionType.DECLARE_ATTACKERS, card_name="Goblin Guide")),
        {"match_id": "m-attr-1", "turn": {"turn_number": 4, "phase": "Phase_Combat"}},
        reason="plan_went_stale_during_countdown",
        decision_seq=7,
    )

    # 4. Self-recovered replan: autopilot executed the planned card moments later -> excluded!
    replan_action = GameAction(action_type=ActionType.CAST_SPELL, card_name="Sol Ring")
    eng._record_user_takeover(
        _Plan(replan_action),
        {"match_id": "m-attr-1", "turn": {"turn_number": 4, "phase": "Phase_Main2"}},
        reason="plan_went_stale_after_llm",
        decision_seq=8,
    )
    eng._reclassify_matching_takeovers(replan_action)

    events = at.get_takeover_events_for_match("m-attr-1")
    assert len(events) == 3
    assert [e["attribution"] for e in events] == ["human_override", "human_recovery", "unknown"]
    assert [e["decision_seq"] for e in events] == [5, 6, 7]

    required_keys = {
        "timestamp",
        "match_id",
        "turn",
        "phase",
        "decision_seq",
        "trigger_reason",
        "autopilot_planned_action",
        "human_observed_action",
        "state_snapshot_compact",
        "attribution",
    }
    for ev in events:
        assert required_keys.issubset(ev)
    assert events[0]["autopilot_planned_action"]["card_name"] == "Arcane Signet"
    assert events[0]["human_observed_action"]["card_name"] == "Lightning Bolt"
    assert "opponent_name" not in json.dumps(events[0]["state_snapshot_compact"])
    assert "EvilOpponent#9999" not in json.dumps(events[0]["state_snapshot_compact"])


def test_standalone_recovery_capture_records_diffs_and_override_vs_recovery(tmp_path, monkeypatch):
    monkeypatch.setattr("arenamcp.standalone_autopilot_capture.LOG_DIR", tmp_path)

    class Runtime(_AutopilotCaptureMixin):
        def __init__(self, state, plan):
            self.ui = Mock()
            self.settings = Mock()
            self._autopilot_enabled = True
            self.plan = plan
            self.state = state
            self._autopilot = SimpleNamespace(on_abort=lambda: None)
            self._start_recovery_observer = Mock()

        def _capture_observed_state(self, state=None):
            return copy.deepcopy(self.state if state is None else state)

        def _collect_autopilot_info(self):
            return {"enabled": self._autopilot_enabled, "pending_plan": self.plan}

        def _collect_bridge_state(self):
            return {"pending": self.state.get("pending_decision")}

    # User manual pause while autopilot planned attacking with Emrakul; user cast Wrath instead -> human_override!
    rt = Runtime(
        state={
            "match_id": "match-rec-1",
            "turn": {"turn_number": 5, "phase": "Phase_Main1"},
            "pending_decision": "Main Phase Priority",
            "hand": [{"name": "Wrath of God"}],
            "battlefield": [{"name": "Emrakul"}],
            "action_history": [],
            "opponent_name": "SecretFoe#4321",
        },
        plan={"action": "declare_attackers", "card": "Emrakul"},
    )
    rt.capture_autopilot_bug("override-cap-1", "clicked")
    rt.attach_autopilot_bug_screenshots(
        "override-cap-1", {"mtga": "/Users/alice/bug_reports/override-cap-1_mtga.png"}
    )
    rt.state.update(
        pending_decision=None,
        hand=[],
        graveyard=[{"name": "Wrath of God"}],
        action_history=[{"action_type": "cast_spell", "card_name": "Wrath of God"}],
    )
    rt._autopilot_bug_capture.observe(rt.state)
    rt._finish_autopilot_recovery("autopilot_resumed")

    events = at.get_takeover_events_for_match("match-rec-1")
    assert len(events) == 1
    ev = events[0]
    assert ev["attribution"] == "human_override"
    assert ev["autopilot_planned_action"]["card_name"] == "Emrakul"
    assert ev["human_observed_action"]["card_name"] == "Wrath of God"
    assert len(ev["recovery_action_diffs"]) >= 1
    assert ev["recovery_action_diffs"][0]["new_actions"][0]["card_name"] == "Wrath of God"
    assert "screenshots" not in json.dumps(ev)
    assert "SecretFoe#4321" not in json.dumps(ev)
    assert "/Users/alice" not in json.dumps(ev)


def test_match_bundle_embeds_redacted_takeovers_and_recovery_diffs(tmp_path):
    bug_dir = tmp_path / "bug_reports"
    bug_dir.mkdir()
    match_id = "match-bundle-takeover-1"
    secret = "sk-takeoversecret987654321"
    email = "pilot@example.com"
    opp_name = "HiddenBoss#5555"

    # Create a completed local AutopilotBugCapture with planted secrets, screenshots & speech transcript.
    recorder = AutopilotBugCapture(bug_dir)
    recorder.begin(
        "stuck-cap-1",
        {
            "automatic": True,
            "stuck_detection": {"reason": f"No target selection progress for {opp_name} ({email})"},
            "speech_transcript": "VERBATIM PRIVATE AUDIO DO NOT UPLOAD",
            "autopilot": {"pending_plan": {"action": "select_x", "x": 5}},
            "game_state": {
                "match_id": match_id,
                "local_seat_id": 1,
                "opponent_name": opp_name,
                "player_names": {1: "LocalHero#1111", 2: opp_name},
                "turn": {"turn_number": 6, "phase": "Phase_Main1"},
                "pending_decision": "Select X",
                "action_history": [],
            },
        },
    )
    recorder.attach_screenshots("stuck-cap-1", {"mtga": str(bug_dir / "stuck-cap-1_mtga.png")})
    recorder.observe(
        {
            "match_id": match_id,
            "turn": {"turn_number": 6, "phase": "Phase_Main1"},
            "pending_decision": None,
            "action_history": [
                {"action_type": "select_x", "numeric_value": 2, "detail": f"key {secret} /Users/alice/x"}
            ],
        }
    )
    recorder.finish("autopilot_resumed")
    assert load_recovery_summary_from_files(recorder.report_path)["attribution"] == "human_recovery"

    # Also write a capture for a DIFFERENT match — must NOT leak into this match's bundle!
    other_rec = AutopilotBugCapture(bug_dir)
    other_rec.begin(
        "other-match-cap",
        {"automatic": True, "game_state": {"match_id": "unrelated-match-999"}},
    )
    other_rec.finish("match_ended")

    # Record an in-memory human_override event with planted PII & forbidden fields.
    at.record_takeover_event(
        match_id=match_id,
        turn=3,
        phase="Phase_Combat",
        decision_seq=4,
        trigger_reason=f"override vs {opp_name} {email} {secret} /Users/alice/path",
        autopilot_planned_action={"action_type": "declare_attackers", "card_name": "Grizzly Bears"},
        human_observed_action={"action_type": "cast_spell", "card_name": "Giant Growth"},
        attribution="human_override",
    )

    ctx = mb.begin_match(match_id, coach_log_path=tmp_path / "none.log", player_log_path=None)
    ctx.started_at = time.time() - 60
    bundle = mb.build_bundle(
        ctx,
        install_id="inst_flywheel_001",
        result="win",
        final_state={"match_id": match_id, "local_seat_id": 1, "opponent_name": opp_name},
        packet={"match_id": match_id, "decisions": [{"outcome": "executed", "timestamp": time.time()}]},
        settings={"share_match_logs": True, "license_key": secret},
        bug_dir=bug_dir,
        takeover_events=[
            {
                "timestamp": time.time() - 10,
                "match_id": match_id,
                "trigger_reason": "manual_check",
                "attribution": "unknown",
                "screenshots": {"mtga": "/Users/alice/leaked.png"},
                "speech_transcript": "LEAKED SPEECH",
                "license_key": secret,
            }
        ],
    )

    assert bundle["schema"] == mb.SCHEMA_VERSION == 1
    takeovers = bundle["takeover_events"]
    assert len(takeovers) == 3
    attributions = {t["attribution"] for t in takeovers}
    assert {"human_override", "human_recovery", "unknown"} == attributions
    assert all(t.get("match_id") != "unrelated-match-999" for t in takeovers)

    recovery_ev = next(t for t in takeovers if t.get("capture_id") == "stuck-cap-1")
    assert recovery_ev["recovery_action_diffs"]
    assert recovery_ev["human_observed_action"]["numeric_value"] == 2

    serialized = json.dumps(bundle)
    for forbidden in (
        secret,
        email,
        opp_name,
        "LocalHero#1111",
        "/Users/alice",
        "VERBATIM PRIVATE AUDIO",
        "LEAKED SPEECH",
        "stuck-cap-1_mtga.png",
        "leaked.png",
        '"screenshots"',
        '"speech_transcript"',
    ):
        assert forbidden not in serialized, f"Leaked forbidden content: {forbidden}"


def test_opposite_control_share_match_logs_false_blocks_takeovers_and_upload(tmp_path):
    match_id = "match-optout-1"
    bug_dir = tmp_path / "bug_reports"
    bundle_dir = tmp_path / "match_bundles"
    packet_path = tmp_path / f"packet_{match_id}.json"
    packet_path.write_text(
        json.dumps({"match_id": match_id, "decisions": [{"outcome": "executed", "timestamp": time.time()}]}),
        encoding="utf-8",
    )

    at.record_takeover_event(
        match_id=match_id,
        turn=2,
        phase="Phase_Main1",
        decision_seq=1,
        trigger_reason="user_override",
        autopilot_planned_action={"action_type": "play_land", "card_name": "Forest"},
        human_observed_action={"action_type": "cast_spell", "card_name": "Llanowar Elves"},
    )
    recorder = AutopilotBugCapture(bug_dir)
    recorder.begin("optout-cap", {"automatic": False, "game_state": {"match_id": match_id}})
    recorder.finish("user_finished")

    ctx = mb.begin_match(match_id, coach_log_path=tmp_path / "none.log", player_log_path=None)
    ctx.started_at = time.time() - 30
    opt_out_settings = {
        "share_match_logs": False,
        "license_key": "sk-validlicense123456",
        "install_id": "inst_1",
    }

    # 1. Direct build_bundle with share_match_logs=False omits takeover telemetry.
    bundle = mb.build_bundle(
        ctx,
        install_id="inst_1",
        packet_path=packet_path,
        settings=opt_out_settings,
        bug_dir=bug_dir,
    )
    assert bundle["takeover_events"] == []

    # 2. process_match uploads and saves NOTHING when share_match_logs=False.
    uploads: list[tuple] = []

    def opener(url, data, headers, timeout):
        uploads.append((url, data, headers))
        return 200, "ok"

    saved = mb.process_match(
        ctx,
        settings=opt_out_settings,
        packet_path=packet_path,
        bug_dir=bug_dir,
        bundle_dir=bundle_dir,
        opener=opener,
    )
    assert saved is None
    assert uploads == []
    assert not bundle_dir.exists()

    # 3. schedule_upload returns None and starts no upload thread when share_match_logs=False.
    thread = mb.schedule_upload(
        ctx,
        settings=opt_out_settings,
        packet_path=packet_path,
        bug_dir=bug_dir,
        bundle_dir=bundle_dir,
        opener=opener,
    )
    assert thread is None
    assert uploads == []

    # 4. Positive control: flipping share_match_logs=True embeds takeovers and uploads redacted gzip.
    opt_in_settings = {**opt_out_settings, "share_match_logs": True}
    saved_ok = mb.process_match(
        ctx,
        settings=opt_in_settings,
        packet_path=packet_path,
        bug_dir=bug_dir,
        bundle_dir=bundle_dir,
        opener=opener,
        sleep=lambda _: None,
    )
    assert saved_ok is not None
    assert len(uploads) == 1
    uploaded_bundle = json.loads(gzip.decompress(uploads[0][1]))
    assert len(uploaded_bundle["takeover_events"]) == 2


def test_p0_3_action_planner_emits_int_decision_seq_and_deck_hash_including_repair(monkeypatch):
    """P0-3: ActionPlanner emits int decision_seq + deck_hash to ProxyBackend metadata (incl. repair & bad turn)."""
    from types import SimpleNamespace

    from arenamcp.action_planner import ActionPlanner
    from arenamcp.decisions import DecisionOption, PendingDecision

    captured_calls: list[dict] = []
    responses = [
        '{"option_ids": ["pass"], "reasoning": "hold"}',
        "INVALID NOT JSON DECLARATION",  # forces combat repair call
        '{"action_type": "declare_attackers", "attacker_names": []}',
    ]

    class _FakeClient:
        def with_options(self, **kwargs):
            return self

        class chat:
            class completions:
                @staticmethod
                def create(**kwargs):
                    captured_calls.append(dict(kwargs))
                    text = responses.pop(0) if responses else '{"option_ids": ["pass"], "reasoning": "ok"}'
                    if kwargs.get("stream"):
                        chunk = SimpleNamespace(
                            choices=[
                                SimpleNamespace(
                                    delta=SimpleNamespace(content=text, reasoning_content=None),
                                    finish_reason="stop",
                                )
                            ],
                            model="glm-5.3-flash",
                            usage=None,
                        )
                        return iter([chunk])
                    msg = SimpleNamespace(content=text, reasoning_content=None)
                    return SimpleNamespace(
                        choices=[SimpleNamespace(message=msg, finish_reason="stop")],
                        model="glm-5.3-flash",
                        usage=None,
                    )

    backend = proxy.ProxyBackend(model="current", api_key="sk-test", base_url="http://127.0.0.1:4000/v1")
    monkeypatch.setattr(backend, "_get_client", lambda: _FakeClient())
    planner = ActionPlanner(backend, timeout=15.0, separate_strategy_planning=False, land_drop_first=False)

    state = {
        "match_id": "match-p03-join",
        "local_seat_id": 1,
        "deck_cards": [1001, 1002, 1003, 1004],
        "turn": {"turn_number": 3, "phase": "Phase_Main1", "active_player": 1},
        "players": [
            {"seat_id": 1, "is_local": True, "life": 20},
            {"seat_id": 2, "is_local": False, "life": 20},
        ],
        "battlefield": [],
        "hand": [],
        "stack": [],
    }
    dec = PendingDecision(
        (1, 7),
        "ActionsAvailable",
        (
            DecisionOption("opt1", "Cast Spell", payable=True, meta={"actionType": "ActionType_Cast"}),
            DecisionOption("pass", "Pass"),
        ),
    )
    planner.plan_decision_options(dec, state)
    assert len(captured_calls) == 1
    meta0 = captured_calls[0]["extra_body"]["metadata"]
    assert isinstance(meta0["decision_seq"], int) and meta0["decision_seq"] >= 1
    assert meta0["match_id"] == "match-p03-join"
    assert meta0.get("deck_hash")
    assert captured_calls[0]["extra_headers"]["X-MTGACoach-Decision-Seq"] == str(meta0["decision_seq"])

    # Malformed non-dict turn control in _trace_context_kwargs must not raise AttributeError.
    bad_trace = planner._trace_context_kwargs({**state, "turn": "malformed-turn"})
    assert isinstance(bad_trace["decision_seq"], int) and bad_trace["decision_seq"] > meta0["decision_seq"]
    assert bad_trace["match_id"] == "match-p03-join"

    # Combat plan + repair call both inherit monotonic int decision_seq and deck_hash.
    captured_calls.clear()
    planner.plan_actions(state, "decision_required", ["Attack with: Bear [id:10]"])
    assert len(captured_calls) >= 2  # initial combat call + repair call
    for call in captured_calls:
        meta = call["extra_body"]["metadata"]
        assert isinstance(meta["decision_seq"], int) and meta["decision_seq"] > meta0["decision_seq"]
        assert meta["match_id"] == "match-p03-join"
        assert meta.get("deck_hash") == meta0["deck_hash"]


def test_p1_5_complete_with_image_retries_once_on_metadata_rejection(monkeypatch):
    """P1-5: complete_with_image drops metadata on 400 rejection instead of poisoning _vision_dead."""
    import copy
    from types import SimpleNamespace

    calls: list[dict] = []

    class _BadRequestError(Exception):
        status_code = 400

    class _FakeClient:
        def with_options(self, **kwargs):
            return self

        class chat:
            class completions:
                @staticmethod
                def create(**kwargs):
                    calls.append(copy.deepcopy(kwargs))
                    if "metadata" in (kwargs.get("extra_body") or {}):
                        raise _BadRequestError("400 Bad Request: unknown field 'metadata'")
                    msg = SimpleNamespace(content="board ok", reasoning_content=None)
                    return SimpleNamespace(
                        choices=[SimpleNamespace(message=msg, finish_reason="stop")],
                        model="vision-strict",
                        usage=None,
                    )

    backend = proxy.ProxyBackend(
        model="vision-strict",
        api_key="sk-test",
        base_url="http://127.0.0.1:4999/v1",
    )
    monkeypatch.setattr(backend, "_get_client", lambda: _FakeClient())
    with proxy.trace_context(match_id="match-vision-1", decision_seq=2):
        out = backend.complete_with_image("sys", "usr", b"\x89PNG\r\n\x1a\n")
    assert out == "board ok"
    assert len(calls) == 2
    assert "metadata" in calls[0]["extra_body"]
    assert "metadata" not in calls[1]["extra_body"]
    assert "extra_headers" not in calls[1]
    assert backend._vision_fail_count == 0
    assert getattr(backend, "_vision_dead", False) is False


def test_p2_2_match_bundle_handles_iso_string_takeover_timestamps(tmp_path):
    """P2-2: ISO-8601 timestamps on takeover events do not crash build_bundle."""
    ctx = mb.begin_match("match-iso-ts", coach_log_path=tmp_path / "none.log", player_log_path=None)
    bundle = mb.build_bundle(
        ctx,
        install_id="inst_iso",
        settings={"share_match_logs": True},
        takeover_events=[
            {
                "timestamp": "2026-12-01T12:00:00Z",
                "match_id": "match-iso-ts",
                "trigger_reason": "user_override",
                "attribution": "human_override",
            },
            {
                "timestamp": "not-a-timestamp",
                "match_id": "match-iso-ts",
                "trigger_reason": "user_recovery",
                "attribution": "human_recovery",
            },
        ],
    )
    assert len(bundle["takeover_events"]) == 2


def test_dual_model_tactical_and_strategic_routing_with_thinking_split(monkeypatch):
    """Dual-model routing sends decision.* to tactical (thinking off), game_plan to strategic (thinking on), and keeps commentary on default."""
    monkeypatch.setenv("ARENAMCP_TACTICAL_MODEL", "or-gemma-4-31b")
    monkeypatch.setenv("ARENAMCP_STRATEGIC_MODEL", "or-gemma-4-31b")
    monkeypatch.setenv(
        "ARENAMCP_THINKING_ROWS",
        json.dumps(
            {
                "*": {
                    "decision": "none",
                    "plan": "cap_low",
                    "playbook": "none",
                    "announcer": "none",
                    "probe": "none",
                }
            }
        ),
    )

    be = proxy.ProxyBackend.create_online(model="current", license_key="sk-test")
    be._client = FakeClient(
        [ok_stream('{"action":"pass"}'), ok_stream('{"role":"aggressor"}'), ok_stream("Great turn!")]
    )

    # 1. Tactical call: routed to or-gemma-4-31b with thinking OFF even when pivotal/high requested.
    be.complete(
        "sys",
        "usr",
        call_class="decision.typed",
        reasoning_effort="high",
        pivotal=True,
    )
    tactical_call = be._client.calls[0]
    assert tactical_call["model"] == "or-gemma-4-31b"
    assert tactical_call["extra_body"]["reasoning"] == {"enabled": False}
    assert be.last_request_metrics["model"] == "or-gemma-4-31b"
    assert be.last_served_model is None  # tactical/strategic override never mutates default served_model

    # 2. Strategic game_plan call: routed to or-gemma-4-31b with thinking ON (capped to low).
    be.complete(
        "sys",
        "usr",
        call_class="background.game_plan",
        reasoning_effort="high",
        background=True,
    )
    strategic_call = be._client.calls[1]
    assert strategic_call["model"] == "or-gemma-4-31b"
    assert strategic_call["extra_body"]["reasoning"] == {"effort": "low"}
    assert be.last_request_metrics["model"] == "or-gemma-4-31b"
    assert be.last_served_model is None

    # 3. Commentary call: stays on default model ("current"), does not pay OpenRouter.
    be.complete("sys", "usr", call_class="background.commentary", background=True)
    commentary_call = be._client.calls[2]
    assert commentary_call["model"] == "current"
    assert be.last_request_metrics["model"] == "current"

    # 4. Opposite control: with overrides cleared, both decision.* and background.game_plan stay on "current".
    monkeypatch.delenv("ARENAMCP_TACTICAL_MODEL", raising=False)
    monkeypatch.delenv("ARENAMCP_STRATEGIC_MODEL", raising=False)
    monkeypatch.delenv("ARENAMCP_THINKING_ROWS", raising=False)
    be._client = FakeClient([ok_stream("ok1"), ok_stream("ok2")])
    be.complete("sys", "usr", call_class="decision.typed")
    be.complete("sys", "usr", call_class="background.game_plan", background=True)
    assert be._client.calls[0]["model"] == "current"
    assert be._client.calls[1]["model"] == "current"
