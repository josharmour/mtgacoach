"""Regression tests for Nurturing Pixie self-bounce targeting and empty SelectTargets commits.

Covers BUG-7DC465E5 and BUG-AEED65FA:
1. Self-bounce triggers ("return up to one target ... you control to its owner's hand")
   must not be classified as harmful removal that overrides the model's deliberate pick
   of our own permanent (e.g. bouncing Seam Rip with Nurturing Pixie).
2. submit_option() and _try_interactive_safe_default() must accept NO_TARGETS_DECISION
   ("__no_targets__") as an empty target selection for optional ("up to N") SelectTargets.
3. Windows BepInEx clients speaking reflect-1 must route explicit empty submit_targets([])
   commits through MacBridgeAdapter so "Submit 0" works without auto-filling a slot, while
   legacy BepInEx clients without reflect-1 still refuse empty target submissions.
"""

from __future__ import annotations

import threading
from types import SimpleNamespace

import pytest
from tests.test_mac_bridge_adapter import FakeGame, targets_request

from arenamcp.action_planner import DECLINE_DECISION, NO_TARGETS_DECISION, ActionPlanner
from arenamcp.autopilot_bridge import _BridgeSubmitMixin
from arenamcp.decisions import DecisionOption, PendingDecision, TargetSlot, submit_option
from arenamcp.gre_bridge import GREBridge, GREBridgeError
from arenamcp.mac_bridge_adapter import BEPINEX_RUNTIME, MacBridgeAdapter
from arenamcp.target_effects import target_effect_is_harmful

NURTURING_PIXIE_ABILITY = (
    "When CARDNAME enters, return up to one target non-Faerie, nonland permanent you control "
    "to its owner's hand. If a permanent was returned this way, put a +1/+1 counter on CARDNAME."
)
SUNPEARL_KIRIN_ABILITY = (
    "When this creature enters, return up to one other target nonland permanent you control "
    "to its owner's hand. If it was a token, draw a card."
)
RESCUE_ORACLE = "Return target permanent you control to its owner's hand."
VETERAN_SURVIVOR_ABILITY = (
    "Survival — At the beginning of your second main phase, if this creature is tapped, "
    "exile up to one target card from a graveyard."
)


class _StubBackend:
    def __init__(self, reply: str | Exception) -> None:
        self._reply = reply
        self.prompts: list[str] = []

    def complete(self, system_prompt: str, user_prompt: str, **_kwargs) -> str:
        self.prompts.append(user_prompt)
        if isinstance(self._reply, Exception):
            raise self._reply
        return self._reply


def _planner(reply: str | Exception) -> ActionPlanner:
    planner = ActionPlanner.__new__(ActionPlanner)
    planner._backend = _StubBackend(reply)
    planner._timeout = 5.0
    return planner


def _optional_target_decision(
    candidates: list[tuple[int, str]],
    *,
    min_targets: int = 0,
    can_cancel: bool = False,
    source_id: int = 434,
) -> PendingDecision:
    ids = tuple(iid for iid, _ in candidates)
    return PendingDecision(
        request_id=(333, 490),
        request_type="SelectTargets",
        options=tuple(
            DecisionOption(
                option_id=f"tgt:{iid}",
                label=f"target {iid}",
                meta={"instanceId": iid, "highlight": hl, "sourceId": source_id},
            )
            for iid, hl in candidates
        ),
        slots=(
            TargetSlot(
                target_idx=1,
                min_targets=min_targets,
                max_targets=1,
                selected=0,
                candidate_ids=ids,
            ),
        ),
        min_select=min_targets,
        max_select=1,
        can_cancel=can_cancel,
        source_label="Nurturing Pixie",
    )


def _pixie_state(
    *,
    candidates: list[tuple[int, str, str]],
    oracle: str = NURTURING_PIXIE_ABILITY,
    source_id: int = 434,
) -> dict:
    """Build a Nurturing Pixie ETB SelectTargets state matching BUG-7DC465E5 / BUG-AEED65FA."""
    battlefield = [
        {
            "instance_id": iid,
            "name": name,
            "type_line": "Enchantment" if name == "Seam Rip" else "Creature",
            "power": None if name == "Seam Rip" else 2,
            "toughness": None if name == "Seam Rip" else 2,
            "controller_seat_id": 2,
            "owner_seat_id": 2,
        }
        for iid, name, _hl in candidates
    ]
    return {
        "players": [
            {"seat_id": 1, "is_local": False, "life_total": 10},
            {"seat_id": 2, "is_local": True, "life_total": 20},
        ],
        "turn": {"turn_number": 10, "active_player": 2, "priority_player": 2, "phase": "Main1"},
        "battlefield": battlefield,
        "stack": [
            {
                "instance_id": source_id,
                "grp_id": 171735,
                "name": "Nurturing Pixie ability",
                "object_kind": "ABILITY",
                "controller_seat_id": 2,
                "owner_seat_id": 2,
                "parent_instance_id": 432,
                "oracle_text": oracle,
            }
        ],
        "decision_context": {
            "type": "target_selection",
            "source_card": "Nurturing Pixie",
            "source_id": source_id,
            "source_oracle_text": oracle,
            "targets": [
                {
                    "targetIdx": 1,
                    "maxTargets": 1,
                    "targets": [
                        {
                            "targetInstanceId": iid,
                            "legalAction": "SelectAction_Select",
                            "highlight": f"HighlightType_{hl}",
                        }
                        for iid, _name, hl in candidates
                    ],
                }
            ],
        },
    }


# --- 1. Target polarity for self-bounce vs hostile bounce ---------------------


@pytest.mark.parametrize(
    "oracle",
    [
        NURTURING_PIXIE_ABILITY,
        SUNPEARL_KIRIN_ABILITY,
        RESCUE_ORACLE,
        "Return up to two target permanents you control to their owners' hands.",
        "Return target artifact you control to your hand.",
    ],
)
def test_self_bounce_has_neutral_polarity(oracle: str) -> None:
    assert target_effect_is_harmful(oracle) is None


@pytest.mark.parametrize(
    "oracle",
    [
        "Return target creature to its owner's hand.",
        "Return target nonland permanent an opponent controls to its owner's hand.",
        "Return target creature you don't control to its owner's hand.",
        "Return target creature you do not control to its owner's hand.",
        "Return up to two target nonland permanents to their owners' hands.",
        "Return target creature you control and target creature you don't control to their owners' hands.",
        "Return target creature blocking a creature you control to its owner's hand.",
        "Return target creature an opponent controls with power less than the number of artifacts you control to its owner's hand.",
        "Return target creature you don't control with mana value less than the number of lands you control to its owner's hand.",
        "Return target creature an opponent controls to its owner's hand, then return a permanent you control to its owner's hand.",
    ],
)
def test_hostile_or_unrestricted_bounce_stays_harmful(oracle: str) -> None:
    assert target_effect_is_harmful(oracle) is True


# --- 2. Nurturing Pixie + Seam Rip planner entry-point tests ------------------


@pytest.mark.parametrize("with_controllers", [True, False])
def test_nurturing_pixie_keeps_llm_pick_of_own_seam_rip(with_controllers: bool) -> None:
    """BUG-7DC465E5 & BUG-AEED65FA: bouncing our own Seam Rip must NOT be overridden."""
    candidates = [
        (341, "Optimistic Scavenger", "Tepid"),
        (347, "Veteran Survivor", "Tepid"),
        (395, "Seam Rip", "Tepid"),
        (425, "Token", "Cold"),
    ]
    decision = _optional_target_decision([(iid, hl) for iid, _n, hl in candidates])
    state = _pixie_state(candidates=candidates)
    payload = (
        '{"option_ids": ["tgt:395"], "target_controllers": {"tgt:395": "self"}, '
        '"reasoning": "Return Seam Rip to hand to reuse its exile trigger and grow Nurturing Pixie."}'
        if with_controllers
        else '{"option_ids": ["tgt:395"], '
        '"reasoning": "Return Seam Rip to hand to reuse its exile trigger and grow Nurturing Pixie."}'
    )
    assert _planner(payload).plan_decision_options(decision, state) == ["tgt:395"]


def test_nurturing_pixie_single_seam_rip_candidate_kept() -> None:
    """BUG-7DC465E5 exact single-candidate board (Seam Rip tgt:340 only)."""
    candidates = [(340, "Seam Rip", "Tepid")]
    decision = _optional_target_decision([(340, "Tepid")])
    state = _pixie_state(candidates=candidates)
    reply = (
        '{"option_ids": ["tgt:340"], '
        '"reasoning": "Return Seam Rip to hand to reuse its exile trigger and grow Nurturing Pixie to 2/2."}'
    )
    assert _planner(reply).plan_decision_options(decision, state) == ["tgt:340"]


def test_nurturing_pixie_honors_explicit_no_targets_from_llm() -> None:
    candidates = [(340, "Seam Rip", "Tepid")]
    decision = _optional_target_decision([(340, "Tepid")])
    state = _pixie_state(candidates=candidates)
    reply = (
        '{"option_ids": [], "reasoning": "Keep Seam Rip on the battlefield so their threat stays exiled."}'
    )
    assert _planner(reply).plan_decision_options(decision, state) == []


def test_nurturing_pixie_llm_failure_submits_zero_targets_instead_of_bouncing_or_declining() -> None:
    candidates = [(347, "Veteran Survivor", "Tepid"), (395, "Seam Rip", "Tepid")]
    decision = _optional_target_decision([(347, "Tepid"), (395, "Tepid")], can_cancel=False)
    state = _pixie_state(candidates=candidates)
    assert _planner(RuntimeError("LLM down")).plan_decision_options(decision, state) == []


def test_control_harmful_bounce_still_overrides_own_permanent_pick() -> None:
    """Opposite-decision control: unrestricted hostile bounce still refuses to bounce our own permanent."""
    candidates = [(340, "Seam Rip", "Tepid")]
    decision = _optional_target_decision([(340, "Tepid")], min_targets=1, can_cancel=True)
    state = _pixie_state(
        candidates=candidates,
        oracle="Return target nonland permanent to its owner's hand.",
    )
    reply = '{"option_ids": ["tgt:340"], "reasoning": "bounce permanent"}'
    assert _planner(reply).plan_decision_options(decision, state) == [DECLINE_DECISION]


def test_control_nurturing_pixie_still_avoids_arena_cold_token_pick() -> None:
    """Arena's Cold cue (e.g. token that would vanish if bounced) still retargets off the Cold pick."""
    candidates = [(395, "Seam Rip", "Tepid"), (425, "Token", "Cold")]
    decision = _optional_target_decision([(395, "Tepid"), (425, "Cold")])
    state = _pixie_state(candidates=candidates)
    reply = '{"option_ids": ["tgt:425"], "reasoning": "bounce something"}'
    assert _planner(reply).plan_decision_options(decision, state) == ["tgt:395"]


# --- 3. NO_TARGETS_DECISION sentinel in submit_option & watchdog safe default -


def test_submit_option_accepts_no_targets_sentinel_only_when_optional() -> None:
    sent: list[list[int]] = []
    bridge = SimpleNamespace(submit_targets=lambda ids: sent.append(ids) or True)

    optional = _optional_target_decision([(373, "Cold")], min_targets=0)
    assert submit_option(bridge, optional, [NO_TARGETS_DECISION]) is True
    assert sent == [[]]

    mandatory = _optional_target_decision([(373, "Cold")], min_targets=1)
    assert submit_option(bridge, mandatory, [NO_TARGETS_DECISION]) is False
    assert sent == [[]]


def test_watchdog_safe_default_submits_empty_targets_without_auto_respond() -> None:
    """BUG-AEED65FA: watchdog safe default must commit 0 targets instead of hitting auto_respond()."""

    class _Engine(_BridgeSubmitMixin):
        def _decision_type(self, game_state):
            return "target_selection"

        def _log_execution_path(self, *_a, **_k):
            pass

        def _record_autopilot_decision(self, *_a, **_k):
            pass

    submitted: list[list[int]] = []
    auto_responded: list[bool] = []
    candidate = {
        "targetInstanceId": 373,
        "targetIdx": 1,
        "grpId": 92090,
        "legalAction": "Select",
        "highlight": "Cold",
    }
    pending = {
        "has_pending": True,
        "request_type": "SelectTargets",
        "request_class": "SelectTargetsRequest",
        "game_state_id": 244,
        "msg_id": 352,
        "can_cancel": False,
        "source_id": 400,
        "target_selections": [
            {
                "targetIdx": 1,
                "minTargets": 0,
                "maxTargets": 1,
                "selectedTargets": 0,
                "targets": [candidate],
            }
        ],
        "target_candidates": [candidate],
    }

    bridge = SimpleNamespace(
        connected=True,
        connect=lambda: True,
        get_pending_actions=lambda: pending,
        submit_targets=lambda ids: submitted.append(ids) or True,
        cancel_action=lambda: False,
        auto_respond=lambda: auto_responded.append(True) or True,
    )
    engine = _Engine()
    engine._config = SimpleNamespace(dry_run=False)
    engine._gre_bridge = bridge
    engine._progress_bridge = lambda *_a, **_k: bridge

    state = {
        "players": [{"seat_id": 1, "is_local": False}, {"seat_id": 2, "is_local": True}],
        "battlefield": [],
        "graveyard": [
            {
                "instance_id": 373,
                "name": "Sheltered by Ghosts",
                "controller_seat_id": 2,
                "owner_seat_id": 2,
            }
        ],
        "stack": [
            {
                "instance_id": 400,
                "name": "Veteran Survivor ability",
                "object_kind": "ABILITY",
                "controller_seat_id": 2,
                "oracle_text": VETERAN_SURVIVOR_ABILITY,
            }
        ],
        "decision_context": {"type": "target_selection", "source_id": 400},
    }

    ok = engine._try_interactive_safe_default(state, trigger="watchdog")
    assert ok is True
    assert submitted == [[]]
    assert auto_responded == []


# --- 4. Windows BepInEx reflect-1 empty target commit -------------------------


def _bepinex_bridge_with_game(game: FakeGame) -> GREBridge:
    bridge = GREBridge.__new__(GREBridge)
    bridge._pipe_lock = threading.Lock()
    bridge._connected = True
    bridge._handshake_pending = False
    bridge.client_runtime = BEPINEX_RUNTIME
    bridge.connection_generation = 1
    bridge.last_submission_at = 0.0
    bridge.invalidate_game_state_cache = lambda: None
    bridge._note_command = lambda *_a, **_k: None
    bridge._raw_commands: list[dict] = []

    def raw_send(cmd: dict, timeout=None, *, expected_generation=None):
        bridge._raw_commands.append(cmd)
        if cmd.get("action") == "reflect_batch":
            return game.send(cmd, timeout)
        return {"ok": True, "via": "raw_bepinex"}

    bridge._send_command_raw = raw_send
    bridge._mac_adapter = MacBridgeAdapter(
        lambda cmd, timeout=None: raw_send(cmd, timeout, expected_generation=1),
        BEPINEX_RUNTIME,
    )
    return bridge


def test_bepinex_reflect1_commits_empty_optional_targets_via_adapter() -> None:
    """Windows BepInEx with reflect-1 commits 'Submit 0' via MacBridgeAdapter._cmd_submit_targets."""
    request = targets_request(5, 0)
    request["TargetSelections"]["$items"][0]["minTargets_"] = 0
    game = FakeGame(request)
    bridge = _bepinex_bridge_with_game(game)

    assert bridge._mac_adapter.handles(
        {"action": "submit_targets", "target_instance_id": None, "target_instance_ids": []}
    )
    assert not bridge._mac_adapter.handles(
        {"action": "submit_targets", "target_instance_id": 340, "target_instance_ids": [340]}
    )

    assert bridge.submit_targets([]) is True
    (commit_batch,) = game.submits()
    assert [op["value"]["enum"] for op in commit_batch if op.get("member") == "Type"] == ["SubmitTargetsReq"]
    assert not any(op.get("member") == "TargetInstanceId" for op in commit_batch)
    # Non-empty target picks still take the fast native BepInEx C# handler.
    assert bridge.submit_targets([340]) is True
    assert any(cmd.get("action") == "submit_targets" for cmd in bridge._raw_commands)


def test_bepinex_reflect1_refuses_empty_commit_when_target_is_required() -> None:
    """Opposite-decision control: mandatory SelectTargets (minTargets=1) must not commit empty."""
    game = FakeGame(targets_request(5, 0))  # minTargets_ = 1
    bridge = _bepinex_bridge_with_game(game)

    assert bridge.submit_targets([]) is False
    assert game.submits() == []


def test_legacy_bepinex_without_reflect1_refuses_empty_target_commit() -> None:
    """Opposite-decision control: raw BepInEx without reflect-1 must never receive empty submit_targets."""
    bridge = GREBridge.__new__(GREBridge)
    bridge._pipe_lock = threading.Lock()
    bridge._connected = True
    bridge._handshake_pending = False
    bridge.client_runtime = BEPINEX_RUNTIME
    bridge.connection_generation = 1
    bridge._mac_adapter = None
    bridge._note_command = lambda *_a, **_k: None
    raw_calls: list[dict] = []
    bridge._send_command_raw = lambda cmd, *a, **k: raw_calls.append(cmd) or {"ok": True}

    assert bridge.submit_targets([]) is False
    assert raw_calls == []

    with pytest.raises(GREBridgeError, match="empty target selection"):
        bridge._send_command(
            {"action": "submit_targets", "target_instance_id": None, "target_instance_ids": []}
        )
    with pytest.raises(GREBridgeError, match="empty target selection"):
        bridge._send_command({"action": "submit_targets"})
    assert raw_calls == []
