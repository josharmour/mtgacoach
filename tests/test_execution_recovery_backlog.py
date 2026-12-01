"""Offline regressions for ledger #325/#326/#327; never connect to Arena."""

import logging
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from tests.test_decision_watchdog import Clock, stalled_search_coach
from tests.test_decision_watchdog import server_game_state as offline_server_game_state  # noqa: F401
from tests.test_relaunch_readiness import native_bridge
from tests.test_standalone_coaching_loop import make_loop_coach, make_state, run_loop

from arenamcp.autopilot import AutopilotEngine
from arenamcp.autopilot_models import AutopilotConfig, AutopilotState
from arenamcp.gre_bridge import BridgeDecisionPoller, GREBridge
from arenamcp.mac_bridge_adapter import AdapterError, MacBridgeAdapter

pytestmark = pytest.mark.usefixtures("offline_server_game_state")


@pytest.mark.parametrize("frequency", ["start_of_turn", "smart", "every_priority"])
def test_block_trigger_survives_stale_payment_label(monkeypatch, frequency):
    state = make_state(pending="Pay Costs", decision_type="pay_costs")
    state["local_seat_id"] = 1
    state["turn"].update(active_player=2, priority_player=2, phase="Phase_Combat", step="DeclareBlock")
    coach = make_loop_coach(state, ["combat_blockers"])
    coach.advice_frequency = frequency
    coach._bridge_poller.connected = True
    coach._bridge_poller.latest_pending = lambda: None
    coach._autopilot_enabled = True
    engine = SimpleNamespace(
        requires_desktop_poll=False,
        is_window_given_up=lambda s: False,
        process_trigger=Mock(return_value=True),
    )
    coach._autopilot = engine
    run_loop(monkeypatch, coach, 1)
    engine.process_trigger.assert_called_once()
    assert engine.process_trigger.call_args.args[1] == "combat_blockers"


def test_block_trigger_does_not_cross_turn_ownership(monkeypatch):
    state = make_state()
    state["local_seat_id"] = 1
    coach = make_loop_coach(state, ["combat_blockers"])
    coach._autopilot_enabled = True
    coach._autopilot = SimpleNamespace(
        requires_desktop_poll=False,
        is_window_given_up=lambda s: False,
        process_trigger=Mock(return_value=True),
    )
    run_loop(monkeypatch, coach, 1)
    coach._autopilot.process_trigger.assert_not_called()


@pytest.mark.parametrize("trigger", ["stack_spell_yours", "stack_spell_opponent"])
@pytest.mark.parametrize("autoplay", [False, True])
def test_quiet_stack_priority_reaches_autopilot_only(monkeypatch, trigger, autoplay):
    state = make_state()
    state["stack"] = [{"name": "Trigger", "controller_seat_id": 2}]
    coach = make_loop_coach(state, [trigger])
    coach._autopilot_enabled = autoplay
    coach._autopilot = SimpleNamespace(
        requires_desktop_poll=False,
        is_window_given_up=lambda s: False,
        process_trigger=Mock(return_value=True),
    )
    run_loop(monkeypatch, coach, 1)
    assert coach._autopilot.process_trigger.call_count == int(autoplay)
    assert not coach._coach.calls


def frozen_adapter():
    send = Mock(
        return_value={
            "ok": False,
            "error": "main thread did not answer in time (ticks=36202); outcome unknown",
        }
    )
    return MacBridgeAdapter(send), send


def test_identical_failed_frame_polls_latch_and_bound_all_reflection():
    adapter, send = frozen_adapter()
    for _ in range(3):
        assert not adapter.handle({"action": "get_pending_actions"})["ok"]
    assert "36202" in adapter.client_frozen_reason
    calls = send.call_count
    for action in ["get_pending_actions", "get_game_state", "submit_pass", "queue_match"] * 3:
        assert adapter.handle({"action": action})["client_frozen"]
    assert send.call_count == calls == 3
    # Socket pings are not proof that Unity has recovered.
    adapter._cmd_ping = lambda cmd, timeout: {"ok": True}
    assert adapter.handle({"action": "ping"})["ok"]
    assert adapter.client_frozen_reason
    # New handshake constructs a new adapter; no stale latch crosses clients.
    assert MacBridgeAdapter(send).client_frozen_reason is None


@pytest.mark.parametrize("middle", ["progress", "success", "unrelated"])
def test_three_consecutive_identical_ticks_required(middle):
    adapter, _ = frozen_adapter()
    adapter.handle({"action": "get_pending_actions"})
    old = adapter._cmd_get_pending_actions
    if middle == "success":
        adapter._cmd_get_pending_actions = lambda c, t: {"ok": True, "has_pending": False}
    else:

        def fail(c, t):
            raise AdapterError(
                "main thread did not answer in time (ticks=36203)"
                if middle == "progress"
                else "missing request"
            )

        adapter._cmd_get_pending_actions = fail
    adapter.handle({"action": "get_pending_actions"})
    adapter._cmd_get_pending_actions = old
    adapter.handle({"action": "get_pending_actions"})
    adapter.handle({"action": "get_pending_actions"})
    assert adapter.client_frozen_reason is None


def test_frozen_client_blocks_existing_automation_readiness_and_alerts_once():
    adapter, _ = frozen_adapter()
    for _ in range(3):
        adapter.handle({"action": "get_pending_actions"})
    bridge = GREBridge()
    bridge._connected = bridge._handshake_complete = True
    bridge._mac_adapter = adapter
    bridge.client_runtime = "il2cpp-macos"
    assert bridge.automation_blocker() == adapter.client_frozen_reason
    coach = stalled_search_coach(Clock(), 30)
    coach._bridge_poller = BridgeDecisionPoller(bridge)
    assert not coach._bridge_poller.connected
    coach._bridge_poller.latest_pending = Mock(side_effect=AssertionError("must not poll frozen Arena"))
    for _ in range(3):
        assert coach._tick_decision_watchdog(make_state()) == "paused"
    assert coach._autopilot._state == AutopilotState.PAUSED
    assert len(coach.speak_advice_calls) == 1
    assert coach.speech_categories == ["essential"]
    assert not coach._autopilot.safe_defaults


@pytest.mark.parametrize(
    "ping_resp",
    [
        {"ok": True},
        {"ok": True, "ticks": 36202},
        {"ok": True, "ticks": 36201},
        {"ok": True, "ticks": True},
        {"ok": False, "ticks": 99999},
    ],
)
def test_non_advancing_or_failed_ping_keeps_frozen_latch(monkeypatch, ping_resp):
    adapter, _ = frozen_adapter()
    for _ in range(3):
        adapter.handle({"action": "get_pending_actions"})
    bridge = native_bridge(monkeypatch)
    bridge._mac_adapter = adapter
    bridge._send_command_raw = Mock(return_value=ping_resp)

    assert not bridge.probe_frozen_recovery()
    assert adapter.client_frozen_reason
    assert bridge.client_frozen_reason == adapter.client_frozen_reason


def test_ping_tick_advance_clears_frozen_latch_through_gre_bridge(monkeypatch):
    responses = [
        {"ok": False, "error": "main thread did not answer in time (ticks=36202); outcome unknown"},
        {"ok": False, "error": "main thread did not answer in time (ticks=36202); outcome unknown"},
        {"ok": False, "error": "main thread did not answer in time (ticks=36202); outcome unknown"},
        {"ok": True, "results": [None]},
    ]
    send = Mock(side_effect=lambda cmd, timeout=None: responses.pop(0))
    adapter = MacBridgeAdapter(send)
    for _ in range(3):
        assert not adapter.handle({"action": "get_pending_actions"})["ok"]
    assert "36202" in adapter.client_frozen_reason

    bridge = native_bridge(monkeypatch)
    bridge._mac_adapter = adapter
    bridge._send_command_raw = Mock(return_value={"ok": True, "ticks": 36203})

    assert bridge.probe_frozen_recovery()
    assert adapter.client_frozen_reason is None
    assert bridge.automation_blocker() is None
    res = bridge._send_command({"action": "get_pending_actions"})
    assert res == {"ok": True, "has_pending": False, "request_type": None}


def test_poller_does_not_flap_while_frozen_and_resumes_on_tick_advance(monkeypatch):
    pending = {"ok": True, "has_pending": True, "request_type": "ActionsAvailable", "actions": []}
    responses = [
        {"ok": True, "results": [None]},  # initial idle poll
        {"ok": False, "error": "main thread did not answer in time (ticks=36202); outcome unknown"},
        {"ok": False, "error": "main thread did not answer in time (ticks=36202); outcome unknown"},
        {"ok": False, "error": "main thread did not answer in time (ticks=36202); outcome unknown"},
    ]
    send = Mock(side_effect=lambda cmd, timeout=None: responses.pop(0))
    adapter = MacBridgeAdapter(send)
    bridge = native_bridge(monkeypatch)
    bridge._mac_adapter = adapter
    poller = BridgeDecisionPoller(bridge)

    # Start live with an active prefetch entry, then stall 3 polls until freeze latches.
    assert poller.poll() is None
    assert poller._was_connected
    poller._prefetched = (0.0, pending)
    poller._prefetched_generation = bridge.connection_generation
    poller._prefetch_fp = (bridge.connection_generation, poller._response_fingerprint(pending))
    for _ in range(3):
        assert poller.poll() is None
    assert adapter.client_frozen_reason

    for _ in range(35):
        assert poller.poll() is None
        assert not poller._prefetch_once()
        assert not poller.connected
    assert not poller._was_connected
    assert poller._prefetched is None
    assert poller._consecutive_errors == 0
    assert not poller._fallback_mode
    assert send.call_count == 4

    # Frozen il2cpp-android probes are also suppressed cleanly.
    bridge.client_runtime = "il2cpp-android"
    assert not poller.connected
    bridge.client_runtime = "il2cpp-macos"

    bridge._send_command_raw = Mock(return_value={"ok": True, "ticks": 36203})
    assert bridge.probe_frozen_recovery()
    bridge.get_pending_actions = Mock(return_value=pending)

    assert poller._prefetch_once()
    trigger = poller.poll()
    assert poller.connected
    assert trigger is not None
    assert trigger["trigger"] == "decision_required"


def test_watchdog_resumes_frozen_autopilot_but_preserves_manual_pause(monkeypatch):
    adapter, _ = frozen_adapter()
    for _ in range(3):
        adapter.handle({"action": "get_pending_actions"})
    bridge = native_bridge(monkeypatch)
    bridge._mac_adapter = adapter

    engine = AutopilotEngine.__new__(AutopilotEngine)
    engine._config = AutopilotConfig()
    engine._abort_event = threading.Event()
    engine._state = AutopilotState.IDLE
    engine._automation_wait_reason = None
    engine._gre_bridge = bridge

    coach = stalled_search_coach(Clock(), 30)
    coach._autopilot = engine
    coach._bridge_poller = BridgeDecisionPoller(bridge)

    assert coach._tick_decision_watchdog(make_state()) == "paused"
    assert engine._state == AutopilotState.PAUSED
    assert engine._automation_wait_reason == adapter.client_frozen_reason

    bridge._send_command_raw = Mock(return_value={"ok": True, "ticks": 36203})
    assert bridge.probe_frozen_recovery()
    coach._bridge_poller.latest_pending = Mock(return_value=None)
    assert coach._tick_decision_watchdog(make_state()) is None
    assert engine._state == AutopilotState.IDLE
    assert engine._automation_wait_reason is None

    # Control: an ordinary manual pause present BEFORE a freeze must stay paused after thaw.
    engine._state = AutopilotState.PAUSED
    for _ in range(3):
        adapter.handle({"action": "get_pending_actions"})
    assert coach._tick_decision_watchdog(make_state()) == "paused"
    assert engine._automation_wait_reason is None
    assert bridge.probe_frozen_recovery()
    assert coach._tick_decision_watchdog(make_state()) is None
    assert engine._state == AutopilotState.PAUSED


def test_toggle_autopilot_re_alerts_while_frozen_and_probes_recovery(monkeypatch):
    adapter, _ = frozen_adapter()
    for _ in range(3):
        adapter.handle({"action": "get_pending_actions"})
    bridge = native_bridge(monkeypatch)
    bridge._mac_adapter = adapter
    bridge._send_command_raw = Mock(return_value={"ok": True, "ticks": 36202})  # still frozen

    coach = stalled_search_coach(Clock(), 30)
    engine = AutopilotEngine.__new__(AutopilotEngine)
    engine._config = AutopilotConfig()
    engine._abort_event = threading.Event()
    engine._state = AutopilotState.IDLE
    engine._automation_wait_reason = None
    engine._gre_bridge = bridge
    engine._lock = threading.Lock()
    engine.on_abort = lambda: engine._abort_event.set()
    engine._clear_events = lambda: engine._abort_event.clear()
    coach._autopilot = engine
    coach._bridge_poller = BridgeDecisionPoller(bridge)
    coach._suspend_auto_queue = Mock()
    coach._sync_narration_mode = Mock()
    coach._finish_autopilot_recovery = Mock()
    coach.cancel_concede = Mock()
    coach._oops_clear = Mock()

    assert coach._tick_decision_watchdog(make_state()) == "paused"
    assert len(coach.speak_advice_calls) == 1
    assert engine._state == AutopilotState.PAUSED

    assert coach.toggle_autopilot() is False
    assert coach.toggle_autopilot() is True
    assert bridge._send_command_raw.call_count == 1
    assert coach._tick_decision_watchdog(make_state()) == "paused"
    assert len(coach.speak_advice_calls) == 2

    # When Arena has recovered, toggling Autopilot ON probes and unpauses immediately.
    bridge._send_command_raw = Mock(return_value={"ok": True, "ticks": 36203})
    assert coach.toggle_autopilot() is False
    assert coach.toggle_autopilot() is True
    assert bridge.client_frozen_reason is None
    assert engine._state == AutopilotState.IDLE
    assert engine._automation_wait_reason is None
    assert coach._autopilot_control_status() == "AP:ON"
    assert coach._bridge_poller.connected


def test_frozen_autoplay_does_not_spam_forced_decision_required(monkeypatch, caplog):
    adapter, _ = frozen_adapter()
    for _ in range(3):
        adapter.handle({"action": "get_pending_actions"})
    bridge = native_bridge(monkeypatch)
    bridge._mac_adapter = adapter

    state = make_state(pending="Priority", decision_type="priority")
    coach = make_loop_coach(state=state, triggers=[])
    coach._autopilot_enabled = True
    coach._autopilot = AutopilotEngine.__new__(AutopilotEngine)
    coach._autopilot._config = AutopilotConfig()
    coach._autopilot._abort_event = threading.Event()
    coach._autopilot._state = AutopilotState.IDLE
    coach._autopilot._automation_wait_reason = None
    coach._autopilot._gre_bridge = bridge
    coach._autopilot.requires_desktop_poll = False
    coach._decision_watchdog = Mock(reset=Mock())
    coach._bridge_poller = BridgeDecisionPoller(bridge)

    with caplog.at_level(logging.INFO):
        run_loop(monkeypatch, coach, 3)

    assert "forced decision_required" not in caplog.text.lower()
    assert coach._autopilot._state == AutopilotState.PAUSED

    # Opposite-decision control: dry_run advisory mode still runs the log backstop once.
    caplog.clear()
    coach._running = True
    coach._autopilot._config.dry_run = True
    with caplog.at_level(logging.INFO):
        run_loop(monkeypatch, coach, 1)
    assert "Forced decision_required for Priority" in caplog.text


def test_concurrent_ping_recovery_has_no_typeerror_race():
    errors: list[BaseException] = []
    send = Mock(
        return_value={
            "ok": False,
            "error": "main thread did not answer in time (ticks=36202); outcome unknown",
        }
    )
    adapter = MacBridgeAdapter(send)
    barrier = threading.Barrier(3)

    def freeze_worker():
        try:
            barrier.wait()
            for _ in range(100):
                adapter.handle({"action": "get_pending_actions"})
        except BaseException as exc:
            errors.append(exc)

    def ping_worker():
        try:
            barrier.wait()
            for tick in range(36202, 36302):
                adapter.observe_ping({"ok": True, "ticks": tick})
        except BaseException as exc:
            errors.append(exc)

    threads = [
        threading.Thread(target=freeze_worker),
        threading.Thread(target=ping_worker),
        threading.Thread(target=ping_worker),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5.0)
    assert not errors
