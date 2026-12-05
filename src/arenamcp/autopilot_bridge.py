"""GRE-bridge submission helpers for AutopilotEngine, extracted from autopilot.py.

Pure move: methods are unchanged and mixed back into AutopilotEngine."""

import logging
import time
from dataclasses import replace
from typing import Any

from arenamcp.action_planner import ActionPlan, ActionType, GameAction
from arenamcp.autopilot_models import ClickResult, ExecutionPath
from arenamcp.autopilot_targets import (
    _match_target_in_battlefield,
    _normalize_planner_card_name,
)
from arenamcp.combat_receipt import bind_combat_confirmation, bind_combat_state, record_native_combat
from arenamcp.mana import mana_cost_to_cmc
from arenamcp.sideboarding import is_sideboarding

logger = logging.getLogger(__name__)


def _targets_optional(pending: dict[str, Any]) -> bool:
    """Every target slot of a SelectTargets request can be left empty ("up to N")."""
    slots = pending.get("target_selections") or []
    if not slots:
        return False
    for slot in slots:
        slot = slot or {}
        needed = int(slot.get("minTargets", 1) or 0) - int(slot.get("selectedTargets") or 0)
        if needed > 0:
            return False
    return True


def _progress_bridge_for(engine, game_state=None):
    factory = getattr(engine, "_progress_bridge", None)
    return factory(game_state) if callable(factory) else engine._gre_bridge


def bridge_shows_pending(game_state: dict[str, Any]) -> bool:
    """The connected bridge reports a live request MTGA is waiting on us to answer.

    game_engine_busy is a 1.5-2.0 s timer started by LoopCount/SyntheticEvent
    annotations in the log (gamestate_annotations). When the bridge already
    shows the next request, the engine is not busy any more: the timer only
    delayed the answer (2026-10-11 audit).
    """
    if not game_state.get("_bridge_connected"):
        return False
    trigger = game_state.get("_bridge_trigger") or {}
    return bool(
        game_state.get("_bridge_has_pending")
        or game_state.get("_bridge_request_type")
        or game_state.get("_bridge_request_class")
        or (isinstance(trigger, dict) and trigger.get("has_pending"))
    )


# Combat acknowledgment polling (attackers and blockers are two-step GRE
# round-trips): poll interval, the minimum wait before a verdict read from an
# absent request, and the old fixed waits as upper bounds.
_COMBAT_ACK_POLL_S = 0.03
_COMBAT_ACK_SETTLE_S = 0.4
_ATTACK_ACK_MAX_WAIT_S = 1.4
_BLOCK_ACK_MAX_WAIT_S = 0.8


def _attack_declaration_reasoning(
    kept_names: list[str],
    held: list[tuple[str, str]],
    note: str = "",
    mandatory_names: list[str] | None = None,
) -> str:
    """Explain the attack declaration the bridge will actually submit.

    The final guard can remove attackers after the model wrote its reason,
    or add a creature the rules require to attack. The submitted reason must
    describe what remains; the model's original reason is kept in
    ``model_reasoning`` for diagnostics (ledger #36).
    """
    from arenamcp.narration import spoken_list, spoken_name

    parts: list[str] = []
    if kept_names:
        parts.append(f"Attacking with {spoken_list([spoken_name(name) for name in kept_names])}")
    forced = [name for name in mandatory_names or [] if name in kept_names]
    if forced:
        forced_spoken = spoken_list([spoken_name(name) for name in forced])
        if len(forced) == len(kept_names):
            parts[-1] += " (must attack)"
        else:
            parts.append(f"{forced_spoken} must attack")
    if held:
        reasons = "; ".join(f"{spoken_name(name)}: {reason}" for name, reason in held)
        parts.append(f"held back {reasons}" if kept_names else f"Held back {reasons}")
    if note:
        parts.append(note)
    return "; ".join(parts) + "."


def _await_blockers_refresh(bridge: Any, pending: dict[str, Any]) -> dict[str, Any] | None:
    """The DeclareBlockers request after our update, as soon as the GRE re-issues it.

    Was a fixed 0.8 s sleep, then one poll. Polls every 30 ms and returns
    early only on positive evidence: a DeclareBlockers request with a new
    (game_state_id, msg_id). Otherwise it waits the full 0.8 s and returns
    the poll taken then, as before.
    """
    original = (pending.get("game_state_id"), pending.get("msg_id"))
    known = any(value is not None for value in original)
    deadline = time.monotonic() + _BLOCK_ACK_MAX_WAIT_S
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return bridge.get_pending_actions()
        time.sleep(min(_COMBAT_ACK_POLL_S, remaining))
        if time.monotonic() >= deadline:
            return bridge.get_pending_actions()
        if not known:
            continue
        still = bridge.get_pending_actions()
        if (
            still
            and still.get("has_pending")
            and "DeclareBlockers" in str(still.get("request_class", ""))
            and (still.get("game_state_id"), still.get("msg_id")) != original
        ):
            return still


class _BridgeSubmitMixin:
    def _try_gre_bridge(
        self,
        action: GameAction,
        game_state: dict[str, Any],
    ) -> ClickResult | None:
        """Try to execute an action via the GRE bridge (direct submission).

        Returns a ClickResult if the bridge handled it, or None to fall
        through to mouse-click execution.
        """
        bridge = _progress_bridge_for(self, game_state)
        if game_state.get("game_engine_busy") and not bridge_shows_pending(game_state):
            return None

        if not bridge.connect():
            return None

        method = action.action_type.value
        if method in self._gre_bridge_failed_methods:
            return None

        # DECLARE ATTACKERS and DECLARE BLOCKERS bypass the bridge-idle check
        # because their dedicated methods query get_pending_actions() directly
        # and will fail gracefully if no request is actually pending.
        # The bridge-idle check uses game_state metadata that may not be
        # populated at the moment this method is called, causing false skips.
        if action.action_type == ActionType.DECLARE_ATTACKERS:
            return self._try_bridge_declare_attackers(action)

        if action.action_type == ActionType.DECLARE_BLOCKERS:
            return self._try_gre_bridge_blockers(action)

        if game_state.get("_bridge_connected") and not (
            game_state.get("_bridge_request_type")
            or game_state.get("_bridge_request_class")
            or game_state.get("_bridge_has_pending")
        ):
            # Snapshot may be stale — re-poll the bridge before bailing.
            # During chained interaction windows (e.g. Eerie/ETB triggers
            # firing right after a target submission) the snapshot can briefly
            # show no pending while the live bridge already has the next
            # request queued.
            try:
                live = bridge.get_pending_actions() or {}
            except Exception:
                live = {}
            if not live.get("has_pending"):
                logger.info(
                    "GRE bridge execution skipped: bridge is connected but reports no pending window (live re-poll confirmed)"
                )
                return None
            logger.info(
                "GRE bridge stale-snapshot recovery: live poll shows pending "
                f"{live.get('request_class') or live.get('request_type')!r}; proceeding"
            )

        gre_ref = getattr(action, "gre_action_ref", None)

        optional_button_window = None
        if action.action_type == ActionType.CLICK_BUTTON and (action.card_name or "").lower().strip() in {
            "accept",
            "yes",
            "decline",
            "no",
        }:
            # A queued yes/no answer belongs only to its optional dialog. A
            # successful ETB Accept commonly opens Search on the next tick;
            # never route the leftover button to pass/Done in that new window.
            try:
                live_optional = bridge.get_pending_actions() or {}
            except Exception:
                live_optional = {}
            optional_button_window = bool(
                live_optional.get("has_pending")
                and live_optional.get("ok") is not False
                and "Optional"
                in str(live_optional.get("request_class") or live_optional.get("request_type") or "")
            )
            if not optional_button_window:
                return ClickResult(
                    True, 0, 0, action.card_name, "GRE bridge (stale-skip: optional dialog changed)"
                )

        # CLICK_BUTTON on an OptionalActionMessageRequest must go through
        # submit_optional, NOT submit_pass — the latter is rejected by MTGA
        # ("Cannot pass on current interaction"). Issue #161 was filed because
        # this branch lumped CLICK_BUTTON with pass/resolve and surfaced
        # bridge_submit_failed when the LLM tried to accept an ETB trigger.
        if action.action_type in (
            ActionType.CLICK_BUTTON,
            ActionType.ACTIVATE_ABILITY,
            ActionType.CAST_SPELL,
        ):
            bridge_request_class = (
                game_state.get("_bridge_request_class") or game_state.get("_bridge_request_type") or ""
            )
            decision_type = (game_state.get("decision_context") or {}).get("type") or ""
            is_optional_window = "Optional" in str(bridge_request_class) or decision_type == "optional_action"
            if optional_button_window is not None:
                is_optional_window = optional_button_window
            # activate_ability / cast_spell against an OptionalActionMessage
            # window ("Use Alseid's ability?") is the planner answering that
            # exact yes/no — accept it. Without this mapping the action falls
            # through to the action matcher, which finds no Cast/Activate
            # entries on an Optional request and pauses as bridge_submit_failed
            # (#252). Only CLICK_BUTTON may decline; wanting to activate/cast
            # IS the accept.
            if is_optional_window and action.action_type in (
                ActionType.ACTIVATE_ABILITY,
                ActionType.CAST_SPELL,
            ):
                if bridge.submit_optional(True):
                    self._log_execution_path(
                        ExecutionPath.GRE_AWARE,
                        f"{action.action_type.value} ({action.card_name or '?'}): "
                        "optional window — submit_optional(accept=True)",
                    )
                    return ClickResult(True, 0, 0, action.card_name or "accept", "GRE bridge")
                logger.info(
                    "GRE bridge submit_optional failed for "
                    f"{action.action_type.value}; surfacing manual-required to caller"
                )
                self._gre_bridge_failed_methods.add(method)
                return None
            if action.action_type == ActionType.CLICK_BUTTON and is_optional_window:
                button_name = (action.card_name or "").lower().strip()
                # The LLM occasionally leaves card_name empty when the prompt
                # is a yes/no benefit (e.g. "Search your library?"). Default
                # to accept when the name doesn't explicitly decline — the
                # earlier auto-decline path already handled the "no
                # meaningful actions" case, so reaching here means the LLM
                # actively chose a side.
                if button_name in ("decline", "cancel", "no", "skip"):
                    accept = False
                else:
                    accept = True
                expected_optional = (
                    (live_optional["game_state_id"], live_optional["msg_id"])
                    if optional_button_window
                    and live_optional.get("game_state_id") is not None
                    and live_optional.get("msg_id") is not None
                    else None
                )
                submitted_optional = (
                    bridge.submit_optional(accept, expected_request_id=expected_optional)
                    if expected_optional is not None
                    else bridge.submit_optional(accept)
                )
                if submitted_optional:
                    self._log_execution_path(
                        ExecutionPath.GRE_AWARE,
                        f"click_button: submit_optional(accept={accept}) via GRE bridge",
                    )
                    return ClickResult(
                        True, 0, 0, button_name or ("accept" if accept else "decline"), "GRE bridge"
                    )
                logger.info("GRE bridge submit_optional failed; surfacing manual-required to caller")
                self._gre_bridge_failed_methods.add(method)
                return None

        # NUMERIC_INPUT with a chosen value (X spells) — P3-1.
        #
        # submit_x is the right command, not submit_numeric (issue #390): an
        # X cost arrives as a CastingTimeOption_NumericInputRequest *child* of
        # a CastingTimeOptionRequest, and the plugin's HandleSubmitNumeric only
        # matches a standalone NumericInputRequest — so the parent-type
        # mismatch failed and every X cast fell through to MANUAL REQUIRED.
        # HandleSubmitX walks ChildRequests for the numeric child and also
        # accepts a standalone NumericInputRequest, making it a superset;
        # submit_numeric stays as a fallback for plugin builds predating the
        # submit_x command.
        # X=0 is a real answer (2026-09-24: Green Sun's Zenith for X=0 went to
        # MANUAL REQUIRED three times because 0 was read as "no value").
        if action.action_type == ActionType.NUMERIC_INPUT and action.numeric_value is not None:
            value = int(action.numeric_value)
            from arenamcp.play_safety import pending_x_source, useful_tutor_x, x_choice_reason

            source = pending_x_source(game_state)
            if not useful_tutor_x(game_state, source, value) or (
                source and x_choice_reason(game_state, source, value)
            ):
                self._pause_for_manual("X value has no useful effect", game_state)
                return ClickResult(False, 0, 0, f"X={value}", "No useful X effect")
            if bridge.submit_x(value) or bridge.submit_numeric(value):
                self._log_execution_path(ExecutionPath.GRE_AWARE, f"numeric_input: X={value} via GRE bridge")
                return ClickResult(True, 0, 0, f"X={value}", "GRE bridge")
            logger.info("GRE bridge submit_x/submit_numeric failed; surfacing manual-required")
            self._gre_bridge_failed_methods.add(method)
            return None

        # PASS / RESOLVE / generic CLICK_BUTTON — use bridge submit_pass
        if action.action_type in (ActionType.PASS_PRIORITY, ActionType.RESOLVE, ActionType.CLICK_BUTTON):
            # "Done (confirm attackers/blockers)" is not a pass — submit_pass
            # is always illegal on combat declaration requests ("Cannot pass
            # on current interaction", 7x MANUAL REQUIRED spam 2026-07-05).
            # Route it to an empty combat declaration instead.
            request_type = (
                game_state.get("_bridge_request_type") or game_state.get("_bridge_request_class") or ""
            )
            if "AssignDamage" in request_type:
                # Arena's Done submits the assignment on screen; submit_pass is
                # refused on AssignDamage (#102, 2026-10-19 12:22:20 MANUAL
                # REQUIRED). Submit the deterministic split instead.
                return self._try_gre_bridge_assign_damage(
                    GameAction(action_type=ActionType.ASSIGN_DAMAGE, reasoning=action.reasoning),
                    game_state,
                )
            if action.action_type == ActionType.CLICK_BUTTON and request_type:
                if request_type in (
                    "Order",
                    "OrderReq",
                    "OrderRequest",
                    "OrderTriggers",
                    "OrderTriggersReq",
                    "OrderTriggersRequest",
                ) and (action.card_name or "").lower().strip() in ("done", "confirm", "submit"):
                    # Sylvan Library's put-back ordering is an OrderRequest,
                    # not priority. Keep its offered order through SubmitOrder.
                    # Return even on failure: never fall through to submit_pass.
                    return self._try_gre_bridge_order(action, game_state)
                if "SelectReplacement" in request_type:
                    # Order Replacement's "Done" keeps Arena's first/default
                    # replacement; submit_pass is refused on this request
                    # (2026-10-04 22:50:48 MANUAL REQUIRED). Decline stays decline.
                    return self._try_gre_bridge_select_replacement(action, game_state)
                if "DeclareAttacker" in request_type:
                    # "Done (confirm attackers)" — MTGA may have auto-selected
                    # attackers. Submitting empty clears those selections and
                    # can silently fizzle the attack step. Check the combat
                    # solver first for beneficial attackers, matching the
                    # preflight pattern in autopilot.py:2295-2331.
                    # Cluster: issues #398-#402 (5x bridge_submit_failed).
                    # The model's own "Done" while attackers are offered and no
                    # attack is planned is a decision not to attack (2026-10-18
                    # 13:56:23: the solver swapped it for Diviner of Victory,
                    # which died): only the authoritative overrides replace it.
                    hold = self._explicit_no_attack(action)
                    if game_state.get("_bridge_connected"):
                        solver_action = (
                            self._authoritative_attack_action(game_state)
                            if hold
                            else self._solver_attack_action(game_state)
                        )
                        if solver_action is not None and solver_action.attacker_names:
                            solver_names = solver_action.attacker_names
                            solver_action.override_note = solver_action.override_note or (
                                "Done named no attackers, so the combat solver picked them"
                            )
                            logger.info(
                                "click_button(done) on DeclareAttacker with "
                                f"{'authoritative' if hold else 'solver-picked'} attackers: {solver_names}; "
                                "routing through declare_attackers instead of empty submit"
                            )
                            return self._try_bridge_declare_attackers(solver_action)
                    if hold:
                        logger.info(
                            "click_button(done) on DeclareAttacker: honouring the plan's choice not to attack"
                        )
                    from arenamcp.combat_targets import attack_candidates

                    if game_state.get("_bridge_connected") and any(
                        isinstance(entry, dict) and entry.get("mustAttack")
                        for entry in (attack_candidates(game_state) or [])
                    ):
                        logger.info(
                            "click_button(done) on DeclareAttacker with mustAttack creature(s); "
                            "routing through declare_attackers to satisfy mandatory attack"
                        )
                        return self._try_bridge_declare_attackers(
                            GameAction(
                                action_type=ActionType.DECLARE_ATTACKERS,
                                reasoning=action.reasoning,
                                model_choice=action.model_choice,
                                guard_hold=True,
                            )
                        )
                    with record_native_combat() as recording:
                        bind_combat_state(game_state, game_state.get("_bridge_trigger"))
                        confirmed = bridge.submit_attackers([])
                    if confirmed:
                        self._log_execution_path(
                            ExecutionPath.GRE_AWARE,
                            "click_button(done): empty attacker declaration via GRE bridge",
                        )
                        result = ClickResult(
                            True,
                            0,
                            0,
                            "no attacks",
                            "GRE bridge",
                            submitted_action=GameAction(
                                action_type=ActionType.DECLARE_ATTACKERS,
                                reasoning=action.reasoning,
                                model_choice=action.model_choice,
                            ),
                        )
                        self._record_combat_decision("DeclareAttackers", action, result, recording=recording)
                        return result
                    self._gre_bridge_failed_methods.add(method)
                    return None
                if "DeclareBlocker" in request_type:
                    with record_native_combat() as recording:
                        bind_combat_state(game_state, game_state.get("_bridge_trigger"))
                        confirmed = bridge.submit_blockers([])
                    if confirmed:
                        self._log_execution_path(
                            ExecutionPath.GRE_AWARE,
                            "click_button(done): empty blocker declaration via GRE bridge",
                        )
                        result = ClickResult(
                            True,
                            0,
                            0,
                            "no blocks",
                            "GRE bridge",
                            submitted_action=GameAction(
                                action_type=ActionType.DECLARE_BLOCKERS,
                                reasoning=action.reasoning,
                                model_choice=action.model_choice,
                            ),
                        )
                        self._record_combat_decision("DeclareBlockers", action, result, recording=recording)
                        return result
                    self._gre_bridge_failed_methods.add(method)
                    return None
            if bridge.submit_pass():
                self._log_execution_path(
                    ExecutionPath.GRE_AWARE, f"{action.action_type.value}: submitted via GRE bridge (pass)"
                )
                return ClickResult(True, 0, 0, "pass", "GRE bridge")
            logger.info("GRE bridge pass failed; surfacing manual-required to caller")
            self._gre_bridge_failed_methods.add(method)
            return None

        # MULLIGAN — submit keep/mulligan via bridge
        if action.action_type in (ActionType.MULLIGAN_KEEP, ActionType.MULLIGAN_MULL):
            keep = action.action_type == ActionType.MULLIGAN_KEEP
            if bridge.submit_mulligan(keep):
                self._log_execution_path(
                    ExecutionPath.GRE_AWARE, f"mulligan: {'keep' if keep else 'mulligan'} via GRE bridge"
                )
                return ClickResult(True, 0, 0, "mulligan", "GRE bridge")
            logger.info("GRE bridge mulligan failed, surfacing manual-required to caller")
            self._gre_bridge_failed_methods.add(method)
            return None

        # CHOOSE STARTING PLAYER — submit play/draw via bridge
        if action.action_type == ActionType.CHOOSE_STARTING_PLAYER:
            local_seat = None
            opp_seat = None
            for p in game_state.get("players", []):
                if p.get("is_local"):
                    local_seat = p.get("seat_id")
                else:
                    opp_seat = p.get("seat_id")
            # play_or_draw field from LLM: "play" means we go first (our seat)
            seat = local_seat if getattr(action, "play_or_draw", "play") == "play" else opp_seat
            if seat and bridge.submit_choose_starting_player(seat):
                self._log_execution_path(
                    ExecutionPath.GRE_AWARE, f"choose_starting_player: seat {seat} via GRE bridge"
                )
                return ClickResult(True, 0, 0, "choose_starting_player", "GRE bridge")
            logger.info("GRE bridge choose_starting_player failed; surfacing manual-required to caller")
            self._gre_bridge_failed_methods.add(method)
            return None

        # SELECT TARGET — submit via bridge if target instance IDs are resolvable
        if action.action_type == ActionType.SELECT_TARGET:
            return self._try_gre_bridge_select_target(action)

        # ASSIGN_DAMAGE — submit combat damage assignments via bridge.
        if action.action_type == ActionType.ASSIGN_DAMAGE:
            result = self._try_gre_bridge_assign_damage(action, game_state)
            if result is not None:
                return result

        # DISTRIBUTE — submit a distribution decision via bridge.
        if action.action_type == ActionType.DISTRIBUTE:
            result = self._try_gre_bridge_distribute(action, game_state)
            if result is not None:
                return result

        # ORDER_TRIGGERS / ORDER_BLOCKERS — submit ordering via bridge.
        # Routed by inspecting the bridge request class: OrderRequest →
        # submit_order; SelectFromGroupsRequest / GroupRequest → submit_group.
        if action.action_type in (
            ActionType.ORDER_TRIGGERS,
            ActionType.ORDER_BLOCKERS,
            ActionType.ORDER_COMBAT_DAMAGE,
        ):
            result = self._try_gre_bridge_order(action, game_state)
            if result is not None:
                return result

        # SELECT_REPLACEMENT — choose a replacement effect (or decline if optional).
        if action.action_type == ActionType.SELECT_REPLACEMENT:
            result = self._try_gre_bridge_select_replacement(action, game_state)
            if result is not None:
                return result

        # SELECT_N / SEARCH_LIBRARY / SELECT_COUNTERS — submit via bridge.
        # The legacy mouse path (kept only when bridge-only mode is off) clicks
        # by list index and
        # frequently misses the actual option positions (causing stuck loops
        # on things like Lluwen's ETB search).
        if action.action_type in (
            ActionType.SELECT_N,
            ActionType.SEARCH_LIBRARY,
            ActionType.SELECT_COUNTERS,
        ):
            # Scry / surveil / similar library-top ordering is a GroupRequest,
            # not a SelectN. Route it through submit_group so the client sends
            # the proper GroupResp with top/bottom zones populated.
            bridge_req_type = (
                game_state.get("_bridge_request_type") or game_state.get("_bridge_request_class") or ""
            )
            if "Group" in str(bridge_req_type):
                result = self._try_gre_bridge_scry(action, game_state)
                if result is not None:
                    return result

            result = self._try_gre_bridge_select_n(action, game_state)
            if result is not None:
                return result

        # MODAL CHOICE / CASTING OPTIONS — submit via bridge by matching
        # CastingTimeOption entries (actionType="CastingTimeOption").
        # The generic type-match path can't handle these because the bridge
        # uses "CastingTimeOption" not "ActionType_Cast" etc.
        if action.action_type in (ActionType.MODAL_CHOICE, ActionType.CASTING_OPTIONS):
            result = self._try_bridge_casting_time_option(action)
            if result:
                return result

        # For actions with a GRE ref, match by identity fields
        if gre_ref is not None:
            action_type = gre_ref.action_type if hasattr(gre_ref, "action_type") else ""
            grp_id = gre_ref.grp_id if hasattr(gre_ref, "grp_id") else 0
            instance_id = gre_ref.instance_id if hasattr(gre_ref, "instance_id") else 0
            ability_grp_id = gre_ref.ability_grp_id if hasattr(gre_ref, "ability_grp_id") else 0

            if bridge.submit_action_by_match(
                action_type=action_type,
                grp_id=grp_id,
                instance_id=instance_id,
                ability_grp_id=ability_grp_id,
                auto_pass=self._config.auto_pass_priority,
            ):
                self._log_execution_path(
                    ExecutionPath.GRE_AWARE,
                    f"{action.action_type.value}: '{action.card_name}' submitted via GRE bridge",
                )
                return ClickResult(True, 0, 0, action.card_name or str(action), "GRE bridge")

            logger.info(
                f"GRE bridge match failed for {action.action_type.value}; surfacing manual-required to caller"
            )
            self._gre_bridge_failed_methods.add(method)
            return None

        # No GRE ref but bridge is connected — try matching by game action type
        from arenamcp.gre_action_matcher import ACTION_TYPE_MAP

        gre_type = ACTION_TYPE_MAP.get(action.action_type)
        if gre_type:
            # Use preloaded bridge actions if available (from bridge trigger detection),
            # otherwise query the bridge fresh
            bridge_actions = None
            if self._bridge_preloaded_actions:
                bridge_actions = self._bridge_preloaded_actions
            else:
                pending = bridge.get_pending_actions()
                if pending and pending.get("has_pending") and pending.get("actions"):
                    bridge_actions = pending["actions"]
            if bridge_actions:
                # Find matching action by GRE type AND card identity.
                # Without card name verification, the first type match wins —
                # which submits the wrong card when multiple casts are legal
                # (e.g. submitting Michelangelo instead of Emerald Medallion).
                best_idx = None
                # Strip any leading "Ability: " / "Cast: " etc. label the LLM
                # may have left on action.card_name (the legal_actions strings
                # use those labels and models occasionally copy them through).
                wanted_name = _normalize_planner_card_name(action.card_name or "")
                for idx, ba in enumerate(bridge_actions):
                    ba_type = ba.get("actionType", "")
                    # Normalize comparison
                    if not (
                        ba_type == gre_type
                        or f"ActionType_{ba_type}" == gre_type
                        or ba_type == gre_type.replace("ActionType_", "")
                    ):
                        continue
                    # Verify card identity via grpId → card name lookup
                    if wanted_name:
                        ba_grp_id = ba.get("grpId", 0)
                        if ba_grp_id:
                            try:
                                from arenamcp import server

                                card_info = server.get_card_info(ba_grp_id)
                                ba_name = card_info.get("name", "")
                            except Exception:
                                ba_name = ""
                            if ba_name:
                                w = wanted_name.lower()
                                c = ba_name.lower()
                                # Allow substring-in-either-direction so split
                                # cards / faces (e.g. "Lightning Bolt //
                                # Shock") and shorthand still match.
                                if not (w == c or w in c or c in w):
                                    continue  # Wrong card — skip
                    best_idx = idx
                    break

                # Sole-candidate fallback: the planner's card_name didn't
                # exact-match any bridge action (truncation, split-card face,
                # grpId→name lookup miss), but if exactly ONE bridge action has
                # the wanted GRE type it is unambiguous — submit it rather than
                # dropping the play, which would let _pause_for_manual auto-pass
                # away a castable creature/land (the Spellbook Vendor /
                # Veteran Survivor skip bug). Mirrors the PLAY/CAST sole-candidate
                # branches in gre_action_matcher.match_action_to_gre.
                if best_idx is None:

                    def _type_eq(t: str) -> bool:
                        return (
                            t == gre_type
                            or f"ActionType_{t}" == gre_type
                            or t == gre_type.replace("ActionType_", "")
                        )

                    type_matches = [
                        idx for idx, ba in enumerate(bridge_actions) if _type_eq(ba.get("actionType", ""))
                    ]
                    if len(type_matches) == 1:
                        best_idx = type_matches[0]
                        logger.info(
                            f"GRE bridge sole-candidate: '{action.card_name}' "
                            f"didn't name-match, submitting the only {gre_type} "
                            f"action (idx={best_idx})"
                        )

                if best_idx is not None:
                    if bridge.submit_action_by_index(
                        best_idx, auto_pass=self._config.auto_pass_priority, expected=bridge_actions[best_idx]
                    ):
                        self._log_execution_path(
                            ExecutionPath.GRE_AWARE,
                            f"{action.action_type.value}: '{action.card_name}' submitted via GRE bridge (type+name match)",
                        )
                        return ClickResult(True, 0, 0, action.card_name or str(action), "GRE bridge")
                    else:
                        logger.warning(
                            f"GRE bridge type+name match found idx={best_idx} for "
                            f"'{action.card_name}' but submit_action_by_index failed"
                        )
                elif action.card_name:
                    logger.warning(
                        f"GRE bridge type match: no action matched card name "
                        f"'{action.card_name}' among {len(bridge_actions)} bridge actions"
                    )

        return None

    def _try_bridge_casting_time_option(self, action: GameAction) -> ClickResult | None:
        """Submit a casting-time option (modal choice, done, kicker, etc.) via GRE bridge.

        Bridge actions for CastingTimeOptionRequest have actionType="CastingTimeOption"
        with a choiceKind field ("modal", "done", "choose_or_cost", etc.) and an
        optionIndex for modals. We match the LLM's modal_index to the bridge's
        optionIndex to pick the right entry.
        """
        bridge = _progress_bridge_for(self)
        bridge_actions = None
        if self._bridge_preloaded_actions:
            bridge_actions = self._bridge_preloaded_actions
        else:
            pending = bridge.get_pending_actions()
            if pending and pending.get("has_pending") and pending.get("actions"):
                bridge_actions = pending["actions"]

        if not bridge_actions:
            return None

        # Filter to CastingTimeOption entries
        casting_entries = [
            (idx, ba) for idx, ba in enumerate(bridge_actions) if ba.get("actionType") == "CastingTimeOption"
        ]

        if not casting_entries:
            return None

        # For modal_choice: match by optionIndex (from LLM's modal_index field)
        modal_index = getattr(action, "modal_index", 0) or 0

        # For casting_options (the "done/confirm" step), just pick the first
        # non-modal entry (usually "done")
        if action.action_type == ActionType.CASTING_OPTIONS:
            # Prefer "done" entries, then fall back to first entry
            for idx, ba in casting_entries:
                if ba.get("choiceKind") == "done" and bridge.submit_action_by_index(
                    idx, auto_pass=self._config.auto_pass_priority, expected=ba
                ):
                    self._log_execution_path(
                        ExecutionPath.GRE_AWARE,
                        f"casting_options: '{action.card_name}' done via GRE bridge",
                    )
                    return ClickResult(True, 0, 0, action.card_name or "casting_option", "GRE bridge")
            # No "done" entry — fall through to mouse
            return None

        # modal_choice: find the entry with matching optionIndex
        for idx, ba in casting_entries:
            if ba.get("choiceKind") == "modal" and ba.get("optionIndex", -1) == modal_index:
                if bridge.submit_action_by_index(idx, auto_pass=self._config.auto_pass_priority, expected=ba):
                    self._log_execution_path(
                        ExecutionPath.GRE_AWARE,
                        f"modal_choice: '{action.card_name}' option {modal_index} via GRE bridge",
                    )
                    return ClickResult(True, 0, 0, action.card_name or "modal", "GRE bridge")
                else:
                    logger.warning(
                        f"GRE bridge modal submit failed for '{action.card_name}' option {modal_index}"
                    )
                    return None

        # optionIndex not found — log and fall through to mouse
        available = [(ba.get("choiceKind"), ba.get("optionIndex")) for _, ba in casting_entries]
        logger.warning(
            f"GRE bridge modal: no entry with optionIndex={modal_index} "
            f"among {len(casting_entries)} entries: {available}"
        )
        return None

    def _solver_attack_action(self, game_state: dict[str, Any]) -> GameAction | None:
        from arenamcp.combat_strategy import combat_choice
        from arenamcp.combat_targets import recipient_label

        choice = combat_choice(game_state)
        if choice is not None:
            battlefield = game_state.get("battlefield") or []
            targets = {}
            for identity, recipient in choice.assignments.items():
                card = next(card for card in battlefield if card.get("instance_id") == identity)
                name = card["name"]
                twins = sorted(
                    entry["instance_id"]
                    for entry in battlefield
                    if entry.get("name") == name and entry.get("owner_seat_id") == card.get("owner_seat_id")
                )
                label = f"{name} #{twins.index(identity) + 1}" if len(twins) > 1 else name
                targets[label] = recipient_label(recipient, game_state)
            return GameAction(
                action_type=ActionType.DECLARE_ATTACKERS,
                attacker_names=list(targets),
                attacker_targets=targets,
                reasoning=choice.explanation,
                line_push=bool(getattr(choice, "line_push", False)),
            )
        names = self._solver_attack_names(game_state)
        return (
            GameAction(
                action_type=ActionType.DECLARE_ATTACKERS, attacker_names=names, target_names=["Opponent"]
            )
            if names
            else None
        )

    def _explicit_no_attack(self, action: GameAction) -> bool:
        """The model chose not to attack: its own Done / empty declaration, no attack step pending.

        An auto-confirm, AFK default or fallback is not a choice (issues #398-#402:
        an empty submit cleared attackers MTGA had selected), nor is a Done while
        this turn's plan still has an attack step to run.

        A combat guard's hold is a choice (#75, 2026-10-19 T16 match abde2a07,
        11:33:57): the crackback guard emptied the declaration ("PLAN: not
        attacking"), but as a fallback it was no model choice, and the turn
        plan's attack step was the very step being executed, so the solver put
        Emberheart Challenger back 70 ms later. The authoritative overrides still
        beat it, exactly as they beat the model's own hold (both guards stand
        aside on a lethal board themselves).
        """
        if action.attacker_names:
            return False
        if getattr(action, "guard_hold", False):
            return True
        if not getattr(action, "model_choice", False):
            return False
        planner = getattr(self, "_planner", None)
        pending = getattr(planner, "has_pending_attack_intent", None)
        try:
            return not (callable(pending) and pending())
        except Exception:
            return True

    def _authoritative_attack_action(self, game_state: dict[str, Any]) -> GameAction | None:
        """The overrides that beat a decision not to attack: all in, or lethal on board."""
        all_in = self._all_in_attack_action(game_state, [])
        if all_in is not None:
            all_in.override_note = all_in.reasoning
            return all_in
        try:
            from arenamcp.board_assessment import assess

            assessment = assess(game_state)
        except Exception:
            return None
        if assessment is None or not getattr(assessment, "lethal_now", False):
            return None
        lethal = self._solver_attack_action(game_state)
        if lethal is not None:
            lethal.override_note = "lethal on board, so the solver's attack goes ahead"
        return lethal

    def _all_in_attack_action(self, game_state: dict[str, Any], planned: list[str]) -> GameAction | None:
        """Every legal attacker at the opponent when no defensive line survives.

        bug_20261006_180436: at 3 life facing a 3/3 flyer and 12 damage through
        our best blocks, the planner held every blocker back and attacked with
        nothing. The board assessment's all-in verdict overrides that.
        """
        try:
            from arenamcp.board_assessment import assess

            assessment = assess(game_state)
        except Exception:
            return None
        sneak = None
        if assessment is None or not getattr(assessment, "all_in", False):
            # Ledger #189 (2026-10-19 16:22-16:23, Brawl Leonardo): the Sneak guard held {4}{W}
            # for "attack with everything, then Sneak Leonardo after blocks: 39 against their
            # 21", but on the big board the combat solver declared no attackers, twice; the
            # held mana went unused. A lethal Sneak line attacks with everything.
            try:
                from arenamcp.sneak import sneak_main_hold

                sneak = sneak_main_hold(game_state, declare_step=True, force_declaration=True)
            except Exception:
                sneak = None
            if sneak is None:
                return None
        ctx = game_state.get("decision_context") or {}
        legal = {int(i) for i in ctx.get("legal_attacker_ids") or [] if i}
        if sneak is None:
            from arenamcp.combat_targets import all_out_declaration_allowed

            if not all_out_declaration_allowed(game_state, len(legal)):
                return None
        # Ledger #208 (2026-10-20 18:14:25, Brawl Leonardo): '#N' labels numbered copies by
        # sorted instance ID while combat_identity numbers them in board order, so "Hare
        # Apparent #1" named a copy the menu did not offer, the whole 21-creature declaration
        # was rejected and the safe default attacked with nothing. Name each attacker by ID.
        names = [
            f"{card.get('name') or 'Creature'} [id:{card.get('instance_id')}]"
            for card in game_state.get("battlefield") or []
            if card.get("instance_id") in legal
        ]
        if len(names) <= len(planned):
            return None
        if sneak is not None:
            why = (
                f"the Sneak line is lethal: attack with everything, then Sneak {sneak.cast.name} "
                f"after blocks ({sneak.total} against their {sneak.life})"
            )
            logger.warning("All-in attack: %s instead of %s — %s", names, planned or "no attack", why)
            return GameAction(
                action_type=ActionType.DECLARE_ATTACKERS,
                attacker_names=names,
                target_names=["Opponent"],
                reasoning=f"All in: {why}.",
            )
        logger.warning(
            "All-in attack: %s instead of %s — %s", names, planned or "no attack", assessment.role_reason
        )
        return GameAction(
            action_type=ActionType.DECLARE_ATTACKERS,
            attacker_names=names,
            target_names=["Opponent"],
            reasoning="All in: no defensive line survives their next attack, so every creature attacks.",
        )

    def _solver_attack_names(self, game_state: dict[str, Any]) -> list[str]:
        """Deterministic attack pick for auto-confirmed DeclareAttackers.

        Used when a DeclareAttackers window is about to be auto-confirmed
        with no planner attack intent. Returns attacker names only when the
        combat solver's best plan is strictly better than not attacking
        (the solver scores the empty plan too); otherwise [] keeps the
        empty-confirm behavior.
        """
        try:
            from arenamcp.combat_solver import optimal_attacks
        except Exception:
            return []

        ctx = game_state.get("decision_context") or {}
        legal_names = {str(n) for n in (ctx.get("legal_attackers") or []) if n}
        if not legal_names:
            return []

        local_seat = next(
            (p.get("seat_id") for p in game_state.get("players", []) if p.get("is_local")),
            None,
        )
        if local_seat is None:
            return []

        def _is_creature(c: dict) -> bool:
            tl = (c.get("type_line") or "").lower()
            return "creature" in tl or "CardType_Creature" in (c.get("card_types") or [])

        yours: list[dict] = []
        theirs: list[dict] = []
        for c in game_state.get("battlefield", []) or []:
            if not _is_creature(c):
                continue
            if c.get("controller_seat_id") == local_seat:
                yours.append(c)
            elif c.get("controller_seat_id") is not None:
                theirs.append(c)

        legal_ids = set(ctx.get("legal_attacker_ids") or [])
        candidates = [
            card
            for card in yours
            if (card.get("name") or "") in legal_names
            and (not legal_ids or card.get("instance_id") in legal_ids)
        ]
        if not candidates:
            return []

        your_life, opp_life = 20, 20
        for p in game_state.get("players", []) or []:
            if p.get("is_local"):
                your_life = p.get("life_total", 20)
            else:
                opp_life = p.get("life_total", 20)

        opp_blockers = [c for c in theirs if not c.get("is_tapped")]
        remaining_blockers = [c for c in yours if c not in candidates and not c.get("is_tapped")]
        try:
            from arenamcp.attack_tax import AttackBudget
            from arenamcp.combat_strategy import loyalty

            walkers = tuple(
                value
                for card in game_state.get("battlefield", []) or []
                if card.get("controller_seat_id") == local_seat
                and "planeswalker" in str(card.get("type_line") or "").lower()
                and (value := loyalty(card) or 0) > 0
            )
            plan = optimal_attacks(
                candidates,
                opp_blockers,
                opp_life,
                your_life,
                theirs,
                remaining_blockers,
                our_walker_loyalties=walkers,
                caller="bridge solver attack",
                attack_budget=AttackBudget(game_state),
            )
        except Exception as e:
            logger.debug(f"combat solver attack fallback failed: {e}")
            return []
        if plan is None or not plan.attacker_names:
            return []
        # Conservative gate: only override the empty confirm when the swing
        # actually accomplishes something (damage through or a favorable
        # material trade). A zero-value attack isn't worth the crackback
        # risk the solver might have underestimated.
        if plan.damage_through <= 0 and plan.blockers_killed_material <= plan.attackers_lost_material:
            return []
        logger.info(f"Combat solver attack fallback: {plan.explanation} (score={plan.score:.1f})")
        return [n for n in plan.attacker_names if n in legal_names]

    # Solver score gap at which the planner's attack is replaced.
    _ATTACK_OVERRIDE_MARGIN = 3.0

    def _attack_override(self, names: list[str], game_state: dict[str, Any]) -> list[str] | None:
        """Solver attackers to declare instead of the planner's, or None to keep them.

        2026-09-24, two real matches: the planner swung three 1/1 Hobbits into
        three untapped blockers "for lethal pressure" (all died), and swung a
        lone 11/10 Spider when all three attackers would also have killed both
        blockers and dealt 2. Under the solver's worst-case model an attack is
        replaced when it only feeds creatures to blockers (0 through, more
        material lost than killed) or scores clearly below the solver's best.
        """
        try:
            from arenamcp.combat_solver import evaluate_attack, optimal_attacks
        except Exception:
            return None
        local_seat = next(
            (p.get("seat_id") for p in game_state.get("players", []) or [] if p.get("is_local")),
            None,
        )
        if local_seat is None:
            return None

        def _is_creature(c: dict) -> bool:
            return "creature" in str(c.get("type_line") or "").lower() or "CardType_Creature" in (
                c.get("card_types") or []
            )

        battlefield = [c for c in game_state.get("battlefield", []) or [] if isinstance(c, dict)]
        yours = [c for c in battlefield if c.get("controller_seat_id") == local_seat and _is_creature(c)]
        theirs = [
            c
            for c in battlefield
            if c.get("controller_seat_id") not in (None, local_seat) and _is_creature(c)
        ]
        ctx = game_state.get("decision_context") or {}
        legal_ids = {int(i) for i in ctx.get("legal_attacker_ids") or [] if i}
        legal_names = {str(n) for n in ctx.get("legal_attackers") or [] if n}
        candidates = [
            c
            for c in yours
            if (
                int(c.get("instance_id") or 0) in legal_ids
                if legal_ids
                else str(c.get("name") or "") in legal_names
            )
        ]
        by_iid = {int(c.get("instance_id") or 0): c for c in candidates}
        chosen: list[dict] = []
        for name in names:
            card = by_iid.get(int(self._find_instance_id(name, battlefield, local_seat) or 0))
            if card is None or card in chosen:
                return None  # can't model the planned attack; don't second-guess it
            chosen.append(card)
        if not candidates:
            return None

        your_life, opp_life = 20, 20
        for p in game_state.get("players", []) or []:
            if p.get("is_local"):
                your_life = int(p.get("life_total") or 0)
            else:
                opp_life = int(p.get("life_total") or 0)
        opp_blockers = [c for c in theirs if not c.get("is_tapped")]
        spare = [c for c in yours if c not in candidates and not c.get("is_tapped")]
        try:
            planned = evaluate_attack(
                chosen,
                [c for c in candidates if c not in chosen] + spare,
                opp_blockers,
                opp_life,
                your_life,
                theirs,
            )
            from arenamcp.attack_tax import AttackBudget

            best = optimal_attacks(
                candidates,
                opp_blockers,
                opp_life,
                your_life,
                theirs,
                spare,
                caller="bridge attack override",
                attack_budget=AttackBudget(game_state),
            )
        except Exception as e:
            logger.debug(f"attack override solver failed: {e}")
            return None
        if best is None or set(best.attacker_ids) == {int(c.get("instance_id") or 0) for c in chosen}:
            return None
        feeds_blockers = (
            bool(chosen)
            and planned.damage_through == 0
            and planned.attackers_lost_material > planned.blockers_killed_material
        )
        if not feeds_blockers and best.score - planned.score < self._ATTACK_OVERRIDE_MARGIN:
            return None

        # Name each pick the way _find_instance_id resolves it ("Name #2").
        def _label(card: dict) -> str:
            name = str(card.get("name") or "")
            twins = sorted(
                int(c.get("instance_id") or 0)
                for c in battlefield
                if c.get("owner_seat_id") == local_seat
                and str(c.get("name") or "").strip().lower() == name.lower()
            )
            iid = int(card.get("instance_id") or 0)
            return f"{name} #{twins.index(iid) + 1}" if len(twins) > 1 and iid in twins else name

        replacement = [_label(by_iid[i]) for i in best.attacker_ids if i in by_iid]
        logger.warning(
            f"Attack override: planned {names or 'no attack'} scores {planned.score:.1f} "
            f"({planned.explanation}); solver best {best.score:.1f} ({best.explanation}) — "
            f"attacking with {replacement or 'nobody'}"
        )
        return replacement

    def _attack_entries(self, action: GameAction, names: list[str], state: dict, pending: dict) -> list[dict]:
        from arenamcp.combat_targets import attack_candidates, choose_recipient

        local = next(
            (player.get("seat_id") for player in state.get("players", []) if player.get("is_local")), None
        )
        opponent = next(
            (player.get("seat_id") for player in state.get("players", []) if not player.get("is_local")), None
        )
        battlefield = state.get("battlefield", [])
        raw = attack_candidates(state, pending)
        candidates = {int(entry["attackerInstanceId"]): entry for entry in raw or []}
        entries = []
        seen = set()
        from arenamcp.combat_identity import resolve_combatants

        locked_ids = action.attacker_instance_ids
        if locked_ids and len(locked_ids) != len(names):
            raise ValueError("Attacker identities no longer match the planned declaration")
        resolved = (
            resolve_combatants(names, state, list(candidates), local_side=True)
            if not locked_ids and raw is not None
            else None
        )
        for index, name in enumerate(names):
            identity = (
                locked_ids[index]
                if locked_ids
                else (
                    resolved[index] if raw is not None else self._find_instance_id(name, battlefield, local)
                )
            )
            if not identity or identity in seen or (raw is not None and identity not in candidates):
                raise ValueError(f"Attacker {name!r} is unavailable or duplicated")
            seen.add(identity)
            target = action.attacker_targets.get(name, "")
            if not target and action.target_names:
                if len(action.target_names) != 1:
                    raise ValueError("Use attacker_targets to assign different combat recipients")
                target = action.target_names[0]
            candidate = candidates.get(identity, {})
            legal = candidate.get("legalDamageRecipients")
            if legal is None:
                if not opponent or any(
                    "planeswalker" in str(card.get("type_line", "")).lower() for card in battlefield
                ):
                    raise ValueError("Combat recipients are missing; do not guess the attack target")
                legal = [{"type": "DamageRecType_Player", "playerSystemSeatId": opponent}]
            attacker_card = next(
                (card for card in battlefield if int(card.get("instance_id") or 0) == identity), None
            )
            recipient = choose_recipient(target, legal, state, attacker_card)
            if not target and len(legal) > 1:
                from arenamcp.combat_targets import recipient_label

                logger.info(
                    "Attack recipient for %s not named by the plan; defaulting to %s",
                    name,
                    recipient_label(recipient, state),
                )
            entries.append({"attackerInstanceId": identity, "damageRecipient": recipient})
        return entries

    def _prepare_attack_submission(
        self, action: GameAction, names: list[str], entries: list[dict], state: dict, pending: dict
    ) -> tuple[GameAction, list[dict]]:
        """Remove known dead-weight attackers and retain exactly what will be sent.

        Every bridge attack passes here: planner plans, the auto-confirm
        "declare every legal attacker" path, solver attacks and planeswalker
        recipients. ``_attack_override`` only reviews player-only attacks
        without explicit recipients, so losing attackers are filtered here too
        (bug_20261006_135027: a 1/1 sent at a Jace past an untapped 3/2).
        """
        from arenamcp.combat_strategy import losing_attackers, unproductive_attackers
        from arenamcp.combat_targets import attack_candidates, choose_recipient, recipient_label

        unproductive = unproductive_attackers(state, pending)
        held: list[tuple[str, str]] = []
        pairs = []
        for name, entry in zip(names, entries, strict=True):
            if entry["attackerInstanceId"] in unproductive:
                held.append((name, "zero power with no visible attack payoff"))
            else:
                pairs.append((name, entry))
        if held:
            logger.info("Omitting zero-power attackers with no visible attack payoff")
        # Ledger #178: the line search's pushed attack already judged every block over its turns;
        # thinning it here would send the declaration the push replaced.
        losing = (
            {}
            if getattr(action, "line_push", False)
            else losing_attackers(
                state,
                [entry["attackerInstanceId"] for _, entry in pairs],
                pending,
                # #127: an attack at a planeswalker that dies whatever they block is kept.
                attacker_targets={
                    entry["attackerInstanceId"]: entry["damageRecipient"] for _, entry in pairs
                },
            )
        )
        for name, entry in pairs:
            if entry["attackerInstanceId"] in losing:
                held.append((name, losing[entry["attackerInstanceId"]]))
                logger.warning(
                    "Losing-attack guard (bridge): not attacking with %s [%d] -> %s: %s",
                    name,
                    entry["attackerInstanceId"],
                    recipient_label(entry["damageRecipient"], state),
                    losing[entry["attackerInstanceId"]],
                )
        pairs = [(name, entry) for name, entry in pairs if entry["attackerInstanceId"] not in losing]
        present_ids = {int(entry["attackerInstanceId"]) for _, entry in pairs}
        mandatory_added: list[str] = []
        cards = {
            int(c.get("instance_id") or 0): c for c in state.get("battlefield") or [] if isinstance(c, dict)
        }
        for candidate in attack_candidates(state, pending) or []:
            if not isinstance(candidate, dict) or not candidate.get("mustAttack"):
                continue
            iid = int(candidate.get("attackerInstanceId") or 0)
            if not iid or iid in present_ids:
                continue
            legal = [r for r in candidate.get("legalDamageRecipients") or [] if isinstance(r, dict)]
            if not legal:
                continue
            try:
                card = cards.get(iid)
                recipient = choose_recipient("", legal, state, card)
            except (TypeError, ValueError):
                continue
            card_name = str((card or {}).get("name") or f"Creature {iid}")
            label = f"{card_name} [id:{iid}]"
            pairs.append((label, {"attackerInstanceId": iid, "damageRecipient": recipient}))
            mandatory_added.append(label)
            present_ids.add(iid)
            logger.info("Bridge declare_attackers: adding mandatory (mustAttack) attacker %s", label)
        from arenamcp.attack_tax import affordable_entries

        payable = affordable_entries(state, [entry for _, entry in pairs], pending)
        payable_by_id = {entry["attackerInstanceId"]: entry for entry in payable}
        tax_note = ""
        if payable != [entry for _, entry in pairs]:
            logger.info("Attack-tax budget: retaining payable subset %s", sorted(payable_by_id))
            pairs = [
                (name, payable_by_id[entry["attackerInstanceId"]])
                for name, entry in pairs
                if entry["attackerInstanceId"] in payable_by_id
            ]
            tax_note = "Attack-tax budget: selected a payable subset of the proposed attack"
        submitted = replace(
            action,
            action_type=ActionType.DECLARE_ATTACKERS,
            card_name="",
            attacker_names=[name for name, _ in pairs],
            attacker_instance_ids=[entry["attackerInstanceId"] for _, entry in pairs],
            attacker_targets={
                name: recipient_label(entry["damageRecipient"], state) for name, entry in pairs
            },
            target_names=[],
        )
        if held or tax_note or mandatory_added:
            submitted = replace(
                submitted,
                reasoning=_attack_declaration_reasoning(
                    [name for name, _ in pairs], held, tax_note, mandatory_added
                ),
                model_reasoning=action.model_reasoning or action.reasoning,
            )
        return submitted, [entry for _, entry in pairs]

    def _await_attack_selection(
        self, bridge: Any, request_key: tuple, entries: list[dict], native: bool, *, require_submit: bool
    ) -> tuple[str, tuple]:
        """Wait for Arena to acknowledge an UpdateAttacker: acknowledged, advanced or timeout.

        One early poll is not proof of rejection, and a successful method return
        alone is not proof that Arena accepted the chosen recipients.
        """
        from arenamcp.combat_targets import recipient_key

        expected = {
            int(entry["attackerInstanceId"]): recipient_key(entry["damageRecipient"]) for entry in entries
        }
        # Poll every 30 ms instead of sleeping 0.4 s first (the GRE answers an
        # UpdateAttacker in ~24 ms). Only positive evidence - a re-issued
        # request carrying our selection - ends the wait early; the verdicts
        # read from absence ("advanced": no attacker request, or a non-native
        # client's "acknowledged") still need the old 0.4 s, because the
        # request is briefly gone between the GRE's messages. 1.4 s total, as
        # before (0.4 + 5 x 0.2).
        started = time.monotonic()
        deadline = started + _ATTACK_ACK_MAX_WAIT_S
        while time.monotonic() < deadline:
            abort = getattr(self, "_abort_event", None)
            if abort is not None and abort.is_set():
                return "aborted", request_key
            time.sleep(_COMBAT_ACK_POLL_S)
            settled = time.monotonic() - started >= _COMBAT_ACK_SETTLE_S
            try:
                refreshed = bridge.get_pending_actions()
            except Exception:
                logger.warning("Bridge declare_attackers: cannot read selection acknowledgment")
                return "unreadable", request_key
            if not refreshed or refreshed.get("ok") is False:
                continue
            if not (
                refreshed.get("has_pending") and "DeclareAttacker" in str(refreshed.get("request_class", ""))
            ):
                if settled:
                    return "advanced", request_key
                continue
            if not native:
                if settled:
                    return "acknowledged", request_key
                continue
            refreshed_key = (refreshed.get("game_state_id"), refreshed.get("msg_id"))
            try:
                selected = {
                    int(entry["attackerInstanceId"]): recipient_key(entry["selectedDamageRecipient"])
                    for entry in refreshed.get("attackers") or []
                    if entry.get("selectedDamageRecipient")
                }
            except (ValueError, TypeError, KeyError):
                logger.warning("Bridge declare_attackers: accepted selection is unreadable")
                return "unreadable", request_key
            if refreshed_key == request_key or selected != expected:
                continue
            if require_submit and not refreshed.get("can_submit"):
                continue
            return "acknowledged", refreshed_key
        return "timeout", request_key

    def _try_bridge_declare_attackers(self, action: GameAction) -> ClickResult | None:
        """Submit attackers via the bridge and record the declaration for bug reports."""
        with record_native_combat() as recording:
            result = self._try_bridge_declare_attackers_inner(action)
        if result is not None and result.success:
            self._record_combat_decision("DeclareAttackers", action, result, recording=recording)
        return result

    def _try_bridge_declare_attackers_inner(self, action: GameAction) -> ClickResult | None:
        """Submit attacker declarations via GRE bridge (two-step NPE handler pattern).

        Step 1: UpdateAttacker — sets SelectedDamageRecipient on each attacker
        Step 2: SubmitAttackers — finalizes the declaration

        Returns ClickResult if bridge handled it, None to fall through to clicks.
        """
        bridge = _progress_bridge_for(self)
        if not bridge.connect():
            return None

        # Verify the bridge has a DeclareAttackers request pending
        pending = bridge.get_pending_actions()
        if not pending or not pending.get("has_pending"):
            return None
        req_class = pending.get("request_class", "")
        if "DeclareAttacker" not in req_class:
            logger.info(f"Bridge declare_attackers: pending is {req_class}, not DeclareAttacker")
            return None

        game_state = self._get_game_state()
        bind_combat_state(game_state, pending)
        # #210 (match cd673437): an unpayable attack tax (Archangel of Tithes,
        # Ghostly Prison) was cancelled this turn and Arena re-offered
        # DeclareAttackers with our selections still held. Re-declaring them
        # loops forever against the clock; answer with a deliberate,
        # withdrawn no-attack instead.
        tax_pending = getattr(self, "_attack_tax_pending", None)
        if callable(tax_pending) and tax_pending(game_state):
            # Withdraw regardless of mustAttack: re-declaring a mustAttack
            # creature into an unpayable tax still hits the PayCosts prompt
            # and loops, and CR 508.1d never requires paying an optional or
            # unpayable attack cost to satisfy mustAttack.
            return self._withdraw_taxed_attack(bridge, game_state)
        attacker_names = list(action.attacker_names)
        try:
            all_in = self._all_in_attack_action(game_state, attacker_names)
            if all_in is not None:
                action = all_in
                attacker_names = list(action.attacker_names)
            elif not attacker_names and not self._explicit_no_attack(action):
                from arenamcp.combat_strategy import combat_choice

                if combat_choice(game_state) is not None:
                    action = self._solver_attack_action(game_state) or action
                    attacker_names = list(action.attacker_names)
            attacker_entries = self._attack_entries(action, attacker_names, game_state, pending)
            from arenamcp.combat_targets import recipient_key

            if (
                all_in is None
                and attacker_entries
                and not action.attacker_targets
                and all(recipient_key(entry["damageRecipient"])[0] == "player" for entry in attacker_entries)
            ):
                override = self._attack_override(attacker_names, game_state)
                if override is not None:
                    attacker_names = override
                    replacement = GameAction(
                        action_type=ActionType.DECLARE_ATTACKERS, target_names=["Opponent"]
                    )
                    attacker_entries = self._attack_entries(replacement, attacker_names, game_state, pending)
            submitted_action, attacker_entries = self._prepare_attack_submission(
                action, attacker_names, attacker_entries, game_state, pending
            )
            attacker_names = submitted_action.attacker_names
        except (ValueError, TypeError, KeyError) as error:
            logger.warning("Bridge declare_attackers: %s; manual choice required", error)
            return None

        # A refreshed request may already hold an older, now-unpayable selection.
        # UpdateAttacker only adds/changes recipients; an empty submit confirms
        # the old set. Use the existing acknowledged withdrawal in that case.
        from arenamcp.attack_tax import taxes
        from arenamcp.combat_targets import attack_candidates

        held_ids = {
            c.get("attackerInstanceId")
            for c in attack_candidates(game_state, pending) or []
            if c.get("selectedDamageRecipient")
        }
        if taxes(game_state) and held_ids - {e["attackerInstanceId"] for e in attacker_entries}:
            if not attacker_entries:
                return self._withdraw_taxed_attack(bridge, game_state)
            # Stale over-declared attackers are held on this request, but we
            # have a smaller payable subset to declare. Withdraw the stale
            # selection first, wait for the refreshed empty DeclareAttackers
            # request, and submit `attacker_entries` on that fresh request.
            refreshed = self._clear_held_attackers_for_redeclare(bridge, pending)
            if refreshed is None:
                return None
            pending = refreshed

        if not attacker_entries:
            # Empty attacker list = "attack with nobody / Done (confirm attackers)".
            # The plugin treats an empty list as a direct SubmitAttackers() finalize.
            # This is correct when the user has no legal attackers (summoning-sick
            # or no creatures) or when auto-confirm fires after the LLM didn't
            # pick any attackers (action.attacker_names was [] from auto-confirm).
            if attacker_names:
                logger.warning(
                    "Bridge declare_attackers: requested attackers "
                    f"{attacker_names} could not be resolved, surfacing "
                    "manual-required to caller"
                )
                return None
            logger.info("Bridge declare_attackers: confirming with no attackers (Done)")
            resp = bridge.submit_attackers_raw([])
            if not resp or not resp.get("ok"):
                logger.warning(f"Bridge declare_attackers (no-attackers confirm) failed: {resp}")
                return None
            self._log_execution_path(
                ExecutionPath.GRE_AWARE,
                "declare_attackers: confirmed no attackers via GRE bridge",
            )
            return ClickResult(True, 0, 0, "attackers", "GRE bridge", submitted_action=submitted_action)

        # Step 1: UpdateAttacker (declare attackers with damage recipients).
        # Arena's own UI sends one UpdateAttacker per clicked recipient (every
        # pending attacker -> that player/planeswalker). One update mixing
        # recipients was rejected with FailureReason_InvalidDamageRecipient
        # (2026-10-04 22:53:01: Hobbit -> player, Surrak -> Liliana), so the
        # native bridge declares one recipient group per acknowledged update.
        from arenamcp.combat_targets import recipient_key

        native = pending.get("bridge_runtime") in ("il2cpp-macos", "il2cpp-android")
        # The BepInEx plugin sends one UpdateAttacker per call too, so it needs the
        # same recipient groups (2026-10-18 22:30/22:31: Gallia -> Jace with Ghoul
        # -> player in one update, rejected, then an empty finalize passed). From
        # 0.7.2 it also honours each recipient and reports the selection, so the
        # native acknowledgement check applies before any finalize.
        from arenamcp.gre_bridge import _version_tuple

        bepinex = pending.get("bridge_runtime") in (None, "", "bepinex")
        verified = native or (
            bepinex and _version_tuple(getattr(bridge, "plugin_version", None)) >= _version_tuple("0.7.2")
        )
        steps = [attacker_entries]
        if native or bepinex:
            groups: dict[tuple, list[dict]] = {}
            for entry in attacker_entries:
                groups.setdefault(recipient_key(entry["damageRecipient"]), []).append(entry)
            cumulative: list[dict] = []
            steps = []
            for group in groups.values():
                cumulative = cumulative + group
                steps.append(cumulative)

        request_key = (pending.get("game_state_id"), pending.get("msg_id"))
        needs_finalize = False
        for index, step_entries in enumerate(steps):
            resp = bridge.submit_attackers_raw(step_entries)
            if not resp or not resp.get("ok"):
                logger.warning(f"Bridge declare_attackers step 1 failed: {resp}")
                return None
            needs_finalize = bool(resp.get("needs_finalize"))
            if not needs_finalize:
                break
            outcome, request_key = self._await_attack_selection(
                bridge, request_key, step_entries, verified, require_submit=index == len(steps) - 1
            )
            if outcome == "advanced":
                # Arena advanced; never send an empty declaration into a
                # different request. The caller verifies the transition.
                self._note_declared_attack(game_state, step_entries, pending)
                return ClickResult(True, 0, 0, "attackers", "GRE bridge", submitted_action=submitted_action)
            if outcome != "acknowledged":
                logger.warning("Bridge declare_attackers: selection was not acknowledged; refusing finalize")
                return None

        if needs_finalize:
            # Bind native confirmation to the acknowledged request and exact
            # selection, so a newer request cannot receive an empty "Done".
            bind_combat_confirmation(request_key)
            resp2 = (
                bridge.submit_attackers_raw(
                    attacker_entries, expected_request_id=request_key, finalize_only=True
                )
                if native
                else bridge.submit_attackers_raw([])
            )
            if not resp2 or not resp2.get("ok"):
                logger.warning(f"Bridge declare_attackers step 2 (finalize) failed: {resp2}")
                return None
            else:
                logger.info("Bridge declare_attackers: finalized successfully")

        from arenamcp.combat_targets import recipient_label

        names_str = ", ".join(
            f"{name} -> {recipient_label(entry['damageRecipient'], game_state)}"
            for name, entry in zip(attacker_names, attacker_entries, strict=True)
        )
        self._log_execution_path(ExecutionPath.GRE_AWARE, f"declare_attackers: [{names_str}] via GRE bridge")
        self._note_declared_attack(game_state, attacker_entries, pending)
        return ClickResult(True, 0, 0, "attackers", "GRE bridge", submitted_action=submitted_action)

    def _note_declared_attack(
        self, game_state: dict[str, Any], entries: list[dict], pending: dict | None
    ) -> None:
        """Hand the declared attackers and their board to the Oops attack check."""
        note = getattr(self, "_note_attack_declared", None)
        if callable(note):
            note(game_state, [entry.get("attackerInstanceId") for entry in entries or []], pending)

    def _clear_held_attackers_for_redeclare(
        self, bridge: Any, pending: dict[str, Any]
    ) -> dict[str, Any] | None:
        """Withdraw stale held attackers and return the refreshed empty DeclareAttackers pending."""
        resp = bridge.submit_attackers_raw([], withdraw=True)
        if not resp or not resp.get("ok"):
            logger.warning(
                "Bridge declare_attackers: withdraw before thinned re-declare failed (%s); refusing submit",
                resp,
            )
            return None
        if resp.get("needs_finalize"):
            native = pending.get("bridge_runtime") in ("il2cpp-macos", "il2cpp-android")
            bepinex = pending.get("bridge_runtime") in (None, "", "bepinex")
            from arenamcp.gre_bridge import _version_tuple

            verified = native or (
                bepinex and _version_tuple(getattr(bridge, "plugin_version", None)) >= _version_tuple("0.7.2")
            )
            request_key = (pending.get("game_state_id"), pending.get("msg_id"))
            outcome, _ = self._await_attack_selection(bridge, request_key, [], verified, require_submit=True)
            if outcome != "acknowledged":
                logger.warning(
                    "Bridge declare_attackers: refreshed empty request after withdraw was not "
                    "acknowledged (%s); refusing thinned re-declare",
                    outcome,
                )
                return None
        try:
            refreshed = bridge.get_pending_actions() or {}
        except Exception:
            refreshed = {}
        if not refreshed.get("has_pending") or "DeclareAttacker" not in refreshed.get("request_class", ""):
            logger.warning(
                "Bridge declare_attackers: pending after withdraw is %s, not DeclareAttacker",
                refreshed.get("request_class"),
            )
            return None
        return refreshed

    def _withdraw_taxed_attack(self, bridge: Any, game_state: dict[str, Any]) -> ClickResult | None:
        """Answer a taxed attack request with a withdrawn no-attack (#210).

        Arena keeps the cancelled selections, so an empty attacker list alone
        would only call SubmitAttackers and re-submit them. Like Arena's own
        cancel button, the withdraw command clears every held recipient and
        re-sends the emptied declaration via UpdateAttacker — and just like
        Arena's own flow, that is only half the story: the GRE round-trips a
        FRESH DeclareAttackerRequest (new msg_id) with 0 selected attackers,
        and SubmitAttackers must be called on THAT refreshed request.
        Submitting twice on the original instance is a no-op
        (BaseUserRequest.Submit nulls OnSubmit after the first call).

        The tax flag stays set until withdraw AND finalize complete, so the
        planner cannot re-propose a taxed attack while the refreshed request
        round-trips (~24 ms later).

        If the adapter's UpdateAttacker-based deselect is rejected, this
        falls back to the plain empty-list submit — the pre-#210 behaviour —
        rather than refusing.
        """
        try:
            pending = bridge.get_pending_actions() or {}
        except Exception:
            pending = {}
        resp = bridge.submit_attackers_raw([], withdraw=True)
        if not resp or not resp.get("ok"):
            logger.warning("Bridge declare_attackers: tax withdraw failed (%s); plain no-attack", resp)
            resp = bridge.submit_attackers_raw([])
            if not resp or not resp.get("ok"):
                logger.warning("Bridge declare_attackers: no-attack confirm failed: %s", resp)
                return None
        elif resp.get("needs_finalize"):
            # Second step: finalize on the refreshed no-attack request.
            native = pending.get("bridge_runtime") in ("il2cpp-macos", "il2cpp-android")
            bepinex = pending.get("bridge_runtime") in (None, "", "bepinex")
            from arenamcp.gre_bridge import _version_tuple

            verified = native or (
                bepinex and _version_tuple(getattr(bridge, "plugin_version", None)) >= _version_tuple("0.7.2")
            )
            request_key = (pending.get("game_state_id"), pending.get("msg_id"))
            outcome, request_key = self._await_attack_selection(
                bridge, request_key, [], verified, require_submit=True
            )
            if outcome != "acknowledged":
                logger.warning(
                    "Bridge declare_attackers: refreshed no-attack request was not "
                    "acknowledged (%s); refusing finalize",
                    outcome,
                )
                return None
            resp2 = bridge.submit_attackers_raw([], expected_request_id=request_key, finalize_only=True)
            if not resp2 or not resp2.get("ok"):
                logger.warning("Bridge declare_attackers: no-attack finalize failed: %s", resp2)
                return None
            logger.info("Bridge declare_attackers: no-attack finalized on the refreshed request")
        # Withdraw + finalize are done: the taxed turn's request is answered.
        clear = getattr(self, "_clear_attack_tax", None)
        if callable(clear):
            clear()
        self._log_execution_path(
            ExecutionPath.GRE_AWARE,
            "declare_attackers: withdrew to no attackers (unpaid attack tax)",
        )
        return ClickResult(
            True,
            0,
            0,
            "attackers",
            "GRE bridge",
            submitted_action=GameAction(
                action_type=ActionType.DECLARE_ATTACKERS,
                reasoning="No attackers: the attack tax could not be paid (#210)",
            ),
        )

    def _try_gre_bridge_blockers(self, action: GameAction) -> ClickResult | None:
        """Submit blockers via the bridge and record the declaration for bug reports."""
        # Unbound call: tests drive these handlers on plain fake objects.
        with record_native_combat() as recording:
            result = _BridgeSubmitMixin._try_gre_bridge_blockers_inner(self, action)
        if result is not None and result.success:
            _BridgeSubmitMixin._record_combat_decision(
                self, "DeclareBlockers", action, result, recording=recording
            )
        return result

    def _record_combat_decision(
        self, kind: str, action: GameAction, result: ClickResult, *, recording=None
    ) -> None:
        """The declaration, its reasoning, the legal choices and the plan's origin, into the match packet."""
        try:
            from arenamcp.match_packets import get_current_packet

            packet = get_current_packet()
            if packet is None:
                return
            receipt = (
                recording.receipt
                if recording and recording.packet is packet and isinstance(recording.state, dict)
                else None
            )
            game_state = (recording.state if receipt else self._get_game_state()) or {}
            submitted = getattr(result, "submitted_action", None) or action
            if kind == "DeclareAttackers":
                names = list(getattr(submitted, "attacker_names", None) or [])
                targets = getattr(submitted, "attacker_targets", None) or {}
                chosen = [f"{name} -> {targets.get(name, 'Opponent')}" for name in names] or ["No attacks"]
                prefix = "attack with:"
            else:
                assignments = getattr(submitted, "blocker_assignments", None) or {}
                chosen = [f"{blocker} blocks {attacker}" for blocker, attacker in assignments.items()] or [
                    "No blocks"
                ]
                prefix = "block with:"
            options = [
                str(item)
                for item in game_state.get("legal_actions") or []
                if str(item).lower().startswith(prefix)
            ]
            plan = getattr(self, "_current_plan", None)
            reasoning = (
                str(getattr(submitted, "reasoning", "") or "")
                or str(getattr(action, "reasoning", "") or "")
                or str(getattr(submitted, "model_reasoning", "") or "")
                or str(getattr(action, "model_reasoning", "") or "")
            )  # not the plan's overall strategy: a reasonless hold would show a stale plan's line
            model_reasoning = str(
                getattr(submitted, "model_reasoning", "") or getattr(action, "model_reasoning", "") or ""
            )
            trace = {
                "reasoning": reasoning,
                "fallback_reason": str(getattr(plan, "fallback_reason", "") or ""),
                "strategy": str(getattr(plan, "overall_strategy", "") or ""),
                "via": str(getattr(result, "method", "") or "GRE bridge"),
            }
            if model_reasoning:
                trace["model_reasoning"] = model_reasoning
            packet.add_combat_decision(
                kind,
                chosen=chosen,
                options=options,
                receipt=receipt,
                explanation=trace["reasoning"],
                trace={k: v for k, v in trace.items() if v},
                game_state=game_state,
            )
        except Exception as error:  # recording never blocks a declaration
            logger.debug("combat decision not recorded: %s", error)

    def _try_gre_bridge_blockers_inner(self, action: GameAction) -> ClickResult | None:
        """Submit blocker assignments via the GRE bridge.

        Resolves blocker/attacker instance IDs from the bridge's own
        DeclareBlockersRequest payload (`blockers` array with
        `blockerInstanceId` and `attackerInstanceIds`). MTGA renumbers
        instances on zone transitions (e.g. token/clone re-IDs), so the
        gamestate snapshot can hold stale IDs by the time we submit —
        which made the plugin's match against `AllBlockers` silently
        fall through to a no-op `SubmitBlockersReq` and stuck the
        autopilot in a Declare-Blockers loop.
        """
        # Verify the bridge actually has a DeclareBlockers request pending
        bridge = _progress_bridge_for(self)
        pending = bridge.get_pending_actions()
        if not pending or not pending.get("has_pending"):
            logger.info("GRE bridge blockers: no pending interaction, falling back")
            return None
        req_class = pending.get("request_class", "")
        if "DeclareBlockers" not in req_class:
            logger.info(f"GRE bridge blockers: pending is {req_class}, not DeclareBlockers, falling back")
            return None

        bridge_blockers = pending.get("blockers") or []
        from arenamcp.combat_solver import blocker_allowed_attackers_map, blocker_options, selected_blocks

        # The plan is the whole declaration: a selection the request already
        # shows and the plan does not make is withdrawn or moved. 2026-10-19:
        # Arena rejected a declaration but kept Rabbit 484 on 468; the safe
        # default's six blocks were accepted next to it, the finalize refused
        # the "extra" block (MANUAL REQUIRED), and at 07:35:15 the watchdog
        # logged "[No Blocks]" while its confirm committed all seven.
        shown = selected_blocks(bridge_blockers)
        if not getattr(action, "blocker_assignments", None) and not shown:
            try:
                bind_combat_state(self._get_game_state(), pending)
            except Exception:
                # The optional packet snapshot must never prevent Done.
                pass
            logger.info("GRE bridge blockers: submitting empty blockers (no blockers to assign)")
            if bridge.submit_blockers([]):
                self._log_execution_path(
                    ExecutionPath.GRE_AWARE,
                    "declare_blockers: [No Blocks] submitted via GRE bridge",
                )
                return ClickResult(True, 0, 0, "declare_blockers", "GRE bridge")
            return None

        game_state = self._get_game_state() or {}
        bind_combat_state(game_state, pending)
        from arenamcp.combat_identity import blocker_id_assignments

        planned_labels = dict(getattr(action, "blocker_assignments", None) or {})
        try:
            identities = (
                action.blocker_instance_assignments
                or blocker_id_assignments(planned_labels, game_state, bridge_blockers)
                if planned_labels
                else {}
            )
            if len(identities) != len(planned_labels):
                raise ValueError("Missing or duplicate blocker identities")
            options = blocker_options(
                bridge_blockers, (game_state.get("decision_context") or {}).get("blocker_options")
            )
            for blocker_id, attacker_id in identities.items():
                if attacker_id not in options.get(blocker_id, ()):
                    raise ValueError(f"Block {blocker_id}->{attacker_id} is no longer legal")
        except (ValueError, TypeError, KeyError) as error:
            logger.warning("GRE bridge blockers: %s; manual choice required", error)
            return None

        # Last checks before the declaration leaves. Drop chump blocks that
        # buy little (2026-10-06: a 2/1 chumped a trampling 4/4 at 20 life to
        # save one damage); blocks that prevent lethal or near-lethal stay.
        # Then make it legal against menace (2026-10-19 07:34:34: one Rabbit
        # on menace Biting-Palm Ninja; Arena rejected the whole declaration
        # with CombatRestrictionViolated).
        from arenamcp.combat_strategy import repair_menace_blocks, wasteful_chump_blocks

        chumps = wasteful_chump_blocks(game_state, dict(identities), pending)
        for blocker_id, reason in chumps.items():
            logger.warning("Chump-block guard: not blocking with [%d]: %s", blocker_id, reason)
        final, menace_notes = repair_menace_blocks(
            game_state, {b: a for b, a in identities.items() if b not in chumps}, pending
        )
        for note in menace_notes:
            logger.warning("Menace guard: %s", note)

        submitted_action = None
        added = [blocker for blocker in final if blocker not in identities]
        if chumps or menace_notes or added:
            names = {
                card.get("instance_id"): card.get("name") for card in game_state.get("battlefield") or []
            }

            def label(identity: int) -> str:
                return f"{names.get(identity) or 'Creature'} [id:{identity}]"

            kept = [
                (labels, ids)
                for labels, ids in zip(planned_labels.items(), identities.items(), strict=True)
                if final.get(ids[0]) == ids[1]
            ]
            kept += [((label(b), label(final[b])), (b, final[b])) for b in added]
            action = submitted_action = replace(
                action,
                blocker_assignments=dict(labels for labels, _ in kept),
                blocker_instance_assignments=dict(ids for _, ids in kept),
                reasoning="; ".join([*dict.fromkeys(chumps.values()), *menace_notes]),
                override_note="; ".join([*dict.fromkeys(chumps.values()), *menace_notes]),
                model_reasoning=action.model_reasoning or action.reasoning,
            )
        desc = ", ".join(f"{b}->{a}" for b, a in action.blocker_assignments.items()) or "[No Blocks]"

        # The update: new selections, plus an empty selection for every shown
        # one the plan withdraws (Arena's own "cancel block"). A blocker moved
        # off its shown attacker lists no attackers until that selection is
        # withdrawn, so on the Mac bridge it is selected in a second update
        # once Arena lists them again; BepInEx sets it directly.
        listed = blocker_allowed_attackers_map(bridge_blockers)
        staged = pending.get("bridge_runtime") in ("il2cpp-macos", "il2cpp-android")
        update, later = [], []
        for blocker_id, attacker_id in final.items():
            if shown.get(blocker_id) == {attacker_id}:
                continue  # already selected
            entry = {"blockerInstanceId": blocker_id, "attackerInstanceIds": [attacker_id]}
            if attacker_id in listed.get(blocker_id, ()) or not staged:
                update.append(entry)
            else:
                update.append({"blockerInstanceId": blocker_id, "attackerInstanceIds": []})
                later.append(entry)
        withdrawn = [blocker_id for blocker_id in shown if blocker_id not in final]
        update += [{"blockerInstanceId": blocker_id, "attackerInstanceIds": []} for blocker_id in withdrawn]
        if withdrawn:
            logger.info(
                "Bridge declare_blockers: withdrawing selected blocks not in the plan: %s",
                ", ".join(f"[{b}]->{sorted(shown[b])}" for b in withdrawn),
            )
        expected = {blocker_id: {attacker_id} for blocker_id, attacker_id in final.items()}
        moved = {entry["blockerInstanceId"] for entry in later}
        phases = [(update, {b: a for b, a in expected.items() if b not in moved})]
        if later:
            phases.append((later, expected))
        if not update:
            # Arena already shows exactly this declaration: confirm it.
            if bridge.submit_blockers([]):
                self._log_execution_path(
                    ExecutionPath.GRE_AWARE,
                    f"declare_blockers: {desc} submitted via GRE bridge"
                    + (" (chump blocks dropped)" if chumps else ""),
                )
                return ClickResult(
                    True, 0, 0, "declare_blockers", "GRE bridge", submitted_action=submitted_action
                )
            return None

        # Blockers are a two-step server round-trip, like attackers: the
        # DeclareBlockersResp update makes the GRE re-issue a fresh
        # DeclareBlockersRequest carrying the selection, and the
        # SubmitBlockersReq confirm must go against THAT request. The plugin
        # fires its confirm immediately against the stale request, which the
        # GRE ignores (live 2026-06-11: blocker shown selected in-game, "1
        # Blocker" confirm never fired, autopilot escaped to manual-required).
        # Finalize here against the refreshed request — empty assignments make
        # the plugin call SubmitBlockers() on it, confirming the selection.
        request = pending
        for index, (assignments, want) in enumerate(phases):
            if not bridge.submit_blockers(assignments):
                logger.info("GRE bridge submit_blockers failed, surfacing manual-required to caller")
                self._gre_bridge_failed_methods.add("declare_blockers")
                return None
            try:
                still = _await_blockers_refresh(bridge, request)
                if not (
                    still
                    and still.get("has_pending")
                    and "DeclareBlockers" in str(still.get("request_class", ""))
                ):
                    if index + 1 < len(phases):
                        logger.warning("Bridge declare_blockers: request closed before the second update")
                        return None
                    break
                refreshed_blockers = still.get("blockers") or []
                if still.get("bridge_runtime") in ("il2cpp-macos", "il2cpp-android") or any(
                    "selectedAttackerInstanceIds" in blocker for blocker in refreshed_blockers
                ):
                    original_request = (request.get("game_state_id"), request.get("msg_id"))
                    refreshed_request = (still.get("game_state_id"), still.get("msg_id"))
                    if any(value is not None for value in original_request) and (
                        refreshed_request == original_request
                    ):
                        logger.warning("Bridge declare_blockers: still awaiting server acknowledgment")
                        return None
                    selected = selected_blocks(refreshed_blockers)
                    if selected != want:
                        logger.warning(
                            "Bridge declare_blockers: selection not accepted; refusing to finalize "
                            "(expected=%s, selected=%s)",
                            want,
                            selected,
                        )
                        return _BridgeSubmitMixin._blocks_after_rejection(self, game_state, still, want)
                request = still
            except Exception as e:
                logger.debug(f"Bridge declare_blockers finalize check failed: {e}")
                return None
        else:
            try:
                bind_combat_confirmation((request.get("game_state_id"), request.get("msg_id")))
                finalized = bridge.submit_blockers([])
            except Exception as e:
                logger.debug(f"Bridge declare_blockers finalize failed: {e}")
                return None
            if not finalized:
                logger.warning("Bridge declare_blockers: finalize step failed")
                return None
            logger.info("Bridge declare_blockers: finalized on refreshed request")
        self._log_execution_path(
            ExecutionPath.GRE_AWARE,
            f"declare_blockers: {desc} submitted via GRE bridge (bridge-authoritative ids)",
        )
        return ClickResult(True, 0, 0, "declare_blockers", "GRE bridge", submitted_action=submitted_action)

    def _blocks_after_rejection(
        self, game_state: dict[str, Any], pending: dict[str, Any], want: dict[int, set[int]]
    ) -> ClickResult | None:
        """Arena re-issued the request without our declaration: declare something legal instead.

        2026-10-21 22:09 (match 7b898598): nine Rabbits on a 9/9 under
        Flopsie's "can't be blocked by more than one creature" came back
        IllegalRequest InvalidBlocker; the refusal above stood the autopilot
        down (MANUAL REQUIRED) and the attack went unblocked. A restriction we
        have not modelled is not a reason to stop blocking: try the solver's
        safe default, then the refused declaration cut to one blocker per
        attacker, each through the normal path (the guards apply). One retry
        per declaration; a second rejection still hands over.
        """
        if getattr(self, "_block_rejection_retry", False):
            return None
        from arenamcp.combat_solver import _material
        from arenamcp.combat_strategy import safe_default_blocks

        refused = {blocker: next(iter(attackers)) for blocker, attackers in want.items() if attackers}
        cards = {card.get("instance_id"): card for card in game_state.get("battlefield") or []}

        def label(identity: int) -> str:
            card = cards.get(identity) or {}
            token = card.get("is_token") or "token" in str(card.get("object_kind", "")).lower()
            return f"{'*' if token else ''}{card.get('name') or 'Creature'} [id:{identity}]"

        candidates: list[tuple[dict[int, int], str]] = []
        choice = safe_default_blocks(game_state, pending)
        if choice is not None:
            candidates.append((choice[0], f"after Arena rejected the declaration, safe default: {choice[1]}"))
        cheapest: dict[int, int] = {}
        for blocker, attacker in refused.items():
            held = cheapest.get(attacker)
            if held is None or _material(cards.get(blocker) or {}) < _material(cards.get(held) or {}):
                cheapest[attacker] = blocker
        reduced = {blocker: attacker for attacker, blocker in cheapest.items()}
        candidates.append((reduced, "after Arena rejected the declaration, one blocker per attacker"))
        tried: list[dict[int, int]] = [refused]
        for mapping, reason in candidates:
            if mapping in tried:
                continue
            tried.append(mapping)
            fallback = GameAction(
                action_type=ActionType.DECLARE_BLOCKERS,
                blocker_assignments={label(b): label(a) for b, a in mapping.items()},
                blocker_instance_assignments=dict(mapping),
                reasoning=reason,
            )
            self._block_rejection_retry = True
            try:
                result = _BridgeSubmitMixin._try_gre_bridge_blockers_inner(self, fallback)
            finally:
                self._block_rejection_retry = False
            if result is not None and result.success:
                logger.warning("Bridge declare_blockers: %s -> %s", reason, mapping or "[No Blocks]")
                if getattr(result, "submitted_action", None) is None:
                    result = replace(result, submitted_action=fallback)
                return result
        return None

    def _try_gre_bridge_select_target(self, action: GameAction) -> ClickResult | None:
        """Submit target selection via bridge.

        Uses submit_targets (SelectTargetsRequest) or submit_selection
        (SelectNRequest) depending on the pending request type.
        """
        bridge = _progress_bridge_for(self)
        pending = bridge.get_pending_actions()
        if not pending or not pending.get("has_pending"):
            return None

        req_class = pending.get("request_class", "")
        game_state = self._get_game_state()
        battlefield = game_state.get("battlefield", [])

        # Restrict resolution to the bridge's legal-target set when present,
        # so a fuzzy match can't accidentally pick a creature that isn't a
        # valid choice for this particular spell/ability.
        bridge_candidate_ids: set[int] = set()
        for cand in pending.get("target_candidates") or []:
            try:
                iid = int(cand.get("targetInstanceId") or 0)
            except (TypeError, ValueError):
                continue
            if iid:
                bridge_candidate_ids.add(iid)

        def _eligible(card: dict[str, Any]) -> bool:
            if not bridge_candidate_ids:
                return True
            try:
                return int(card.get("instance_id") or 0) in bridge_candidate_ids
            except (TypeError, ValueError):
                return False

        # Resolve target name to instance ID — exact first, then fuzzy.
        target_names = action.target_names or ([action.card_name] if action.card_name else [])
        target_id = None
        matched_name = None
        target_id, matched_name = _match_target_in_battlefield(target_names, battlefield, _eligible)

        # Bridge-only fallback: opponent permanents may not appear in the local
        # battlefield zone, but the bridge ships their grpId in target_candidates.
        # Build synthetic candidate cards from the bridge list and re-match.
        if target_id is None and pending.get("target_candidates"):
            try:
                from arenamcp import server as _server
            except ImportError:
                _server = None
            synthetic: list[dict[str, Any]] = []
            seen_iids: set[int] = set()
            for cand in pending.get("target_candidates") or []:
                try:
                    iid = int(cand.get("targetInstanceId") or 0)
                    grp = int(cand.get("grpId") or 0)
                except (TypeError, ValueError):
                    continue
                if not iid or iid in seen_iids:
                    continue
                seen_iids.add(iid)
                name = ""
                if grp and _server is not None:
                    try:
                        info = _server.enrich_with_oracle_text(grp)
                        name = str(info.get("name") or "")
                    except Exception:
                        name = ""
                synthetic.append({"instance_id": iid, "name": name, "grp_id": grp})
            if synthetic:
                target_id, matched_name = _match_target_in_battlefield(
                    target_names, synthetic, lambda _c: True
                )

        # Last resort: if the bridge reports exactly one legal candidate,
        # use it even when the name lookup failed. Catches common cases
        # like "Target creature you control" with only one creature.
        if target_id is None and len(bridge_candidate_ids) == 1:
            target_id = next(iter(bridge_candidate_ids))
            matched_name = f"<single-candidate id={target_id}>"
            logger.info(
                f"GRE bridge select_target: name lookup failed for {target_names}; "
                f"using sole bridge candidate {target_id}"
            )

        if target_id is None:
            # Log candidate list so bug reports show what was available.
            cand_summary = []
            seen_log_iids: set[int] = set()
            for card in battlefield:
                if _eligible(card):
                    try:
                        iid_log = int(card.get("instance_id") or 0)
                    except (TypeError, ValueError):
                        iid_log = 0
                    if iid_log:
                        seen_log_iids.add(iid_log)
                    cand_summary.append(f"{card.get('name')!r}#{card.get('instance_id')}")
            # Also surface bridge-only candidates so bug reports show opponent
            # permanents that aren't in the local battlefield zone.
            try:
                from arenamcp import server as _server_log
            except ImportError:
                _server_log = None
            for cand in pending.get("target_candidates") or []:
                try:
                    iid_b = int(cand.get("targetInstanceId") or 0)
                    grp_b = int(cand.get("grpId") or 0)
                except (TypeError, ValueError):
                    continue
                if not iid_b or iid_b in seen_log_iids:
                    continue
                name_b = ""
                if grp_b and _server_log is not None:
                    try:
                        name_b = str(_server_log.enrich_with_oracle_text(grp_b).get("name") or "")
                    except Exception:
                        name_b = ""
                cand_summary.append(f"{name_b!r}#{iid_b}(bridge)")
            logger.info(
                f"GRE bridge select_target: can't resolve ID for {target_names} "
                f"(candidates: [{', '.join(cand_summary) or 'none'}]), falling back"
            )
            return None

        # Use the right bridge method based on request type
        success = False
        if "SelectTargets" in req_class:
            # Multi-slot coverage: an Aura may need a second target (e.g.
            # exile an opponent's permanent) the name lookup didn't resolve.
            # Build the per-slot decision and cover every required slot so
            # we don't submit one id and wedge on the unfilled slot.
            target_ids = [target_id]
            try:
                from arenamcp.decisions import (
                    build_pending_decision,
                    expand_target_selection,
                )

                decision = build_pending_decision(pending)
                if decision is not None and len(decision.slots) > 1:
                    covered = expand_target_selection(decision, [f"tgt:{target_id}"])
                    if covered:
                        target_ids = covered
            except Exception as e:
                logger.debug(f"select_target multi-slot expand failed: {e}")
            success = bridge.submit_targets(target_ids)
        else:
            success = bridge.submit_selection([target_id])

        if success:
            display = matched_name or ", ".join(target_names)
            self._log_execution_path(
                ExecutionPath.GRE_AWARE, f"select_target: {display} (id={target_id}) via GRE bridge"
            )
            return ClickResult(True, 0, 0, "select_target", "GRE bridge")

        logger.info("GRE bridge select_target failed, surfacing manual-required to caller")
        self._gre_bridge_failed_methods.add("select_target")
        return None

    def _try_gre_bridge_assign_damage(
        self, action: GameAction, game_state: dict[str, Any]
    ) -> ClickResult | None:
        """Submit combat damage assignments via the GRE bridge (damage_assignment).

        The model's ``distribution`` (receiver -> damage) is used only for a
        single attacker and only when Arena would accept it. Otherwise each
        blocker gets lethal damage in Arena's order and the rest tramples over
        (or stays on the last blocker). 2026-10-19 12:22:20 (#102): the plan was
        a "Done" click, submit_pass is refused on AssignDamage, and the user
        had to finish the assignment by hand. 2026-10-18 18:41: 5 damage put on a
        lethal-3 blocker with the player's entry left out came back
        FailureReason_InvalidDamageAssignment seven times.
        """
        from arenamcp.damage_assignment import plan_assigners, submitted_distribution

        bridge = _progress_bridge_for(self, game_state)
        pending = bridge.get_pending_actions()
        if not pending or not pending.get("has_pending"):
            return None
        req_class = pending.get("request_class") or pending.get("request_type") or ""
        if "AssignDamage" not in str(req_class):
            return None

        bridge_assigners = pending.get("assigners") or []
        if not bridge_assigners:
            # Without bridge-side assigner shape we can't safely synthesize a
            # full AssignDamage submission. Surface manual-required.
            logger.info(
                "GRE bridge assign_damage: bridge did not surface assigners; surfacing manual-required"
            )
            return None

        assigners, source = plan_assigners(bridge_assigners, game_state, action.distribution)
        if not assigners:
            logger.info("GRE bridge assign_damage: no assignments built; surfacing manual-required")
            return None

        if bridge.submit_assign_damage(assigners):
            self._log_execution_path(
                ExecutionPath.GRE_AWARE,
                f"assign_damage: {len(assigners)} assigners via GRE bridge ({source}): {assigners}",
            )
            submitted = GameAction(
                action_type=ActionType.ASSIGN_DAMAGE,
                card_name=action.card_name,
                distribution=submitted_distribution(assigners, game_state, bridge_assigners),
                reasoning=action.reasoning,
                model_choice=action.model_choice,
                override_note=action.override_note
                or (
                    "the model's split was not legal, so each blocker got lethal damage first"
                    if action.distribution and "model" not in source
                    else ""
                ),
            )
            return ClickResult(True, 0, 0, "assign_damage", "GRE bridge", submitted_action=submitted)
        self._gre_bridge_failed_methods.add("assign_damage")
        return None

    def _try_gre_bridge_distribute(
        self, action: GameAction, game_state: dict[str, Any]
    ) -> ClickResult | None:
        """Submit a Distribution decision via GRE bridge."""
        bridge = _progress_bridge_for(self, game_state)
        pending = bridge.get_pending_actions()
        if not pending or not pending.get("has_pending"):
            return None
        req_class = pending.get("request_class") or pending.get("request_type") or ""
        if "Distribution" not in str(req_class):
            return None

        from arenamcp.gre_bridge import distribution_offer

        offer = distribution_offer(pending)
        if offer is None:
            return None
        offered = set(offer["ids"])
        battlefield = game_state.get("battlefield") or (game_state.get("zones") or {}).get("battlefield", [])
        candidates = [card for card in battlefield if card.get("instance_id") in offered]
        distributions: dict[int, int] = {}
        if not isinstance(action.distribution, dict):
            return None
        for name, amount in action.distribution.items():
            if isinstance(amount, str) and amount.isascii() and amount.isdecimal() and len(amount) <= 10:
                amount = int(amount)
            if type(amount) is not int or not 0 <= amount <= 0xFFFFFFFF or not isinstance(name, str):
                return None
            key = name.strip()
            if not key:
                return None
            if key.isascii() and key.isdecimal() and len(key) <= 10:
                iid = int(key)
            else:
                # Prefer an exact name; retain abbreviated names only when they
                # identify one offered object. Two selected tokens may share a name.
                matches = [
                    c for c in candidates if str(c.get("name") or "").strip().casefold() == key.casefold()
                ]
                if not matches:
                    matches = [
                        c for c in candidates if _match_target_in_battlefield([key], [c], lambda _: True)[0]
                    ]
                if len(matches) != 1:
                    return None
                iid = matches[0]["instance_id"]
            if iid not in offered or iid in distributions:
                return None
            distributions[iid] = amount

        if not offer["min"] <= sum(distributions.values()) <= offer["max"] or any(
            amount > 0 and not offer["min_per"] <= amount <= offer["max_per"]
            for amount in distributions.values()
        ):
            return None

        if bridge.submit_distribution(distributions):
            self._log_execution_path(
                ExecutionPath.GRE_AWARE, f"distribute: {len(distributions)} targets via GRE bridge"
            )
            return ClickResult(True, 0, 0, "distribute", "GRE bridge")
        self._gre_bridge_failed_methods.add("distribute")
        return None

    def _try_gre_bridge_order(self, action: GameAction, game_state: dict[str, Any]) -> ClickResult | None:
        """Submit ordering (triggers / blockers / combat damage) via GRE bridge.

        Bridge mapping:
          OrderRequest         → submit_order
          SelectFromGroups     → submit_select_from_groups
          GroupRequest         → submit_group (existing)
        """
        bridge = _progress_bridge_for(self, game_state)
        pending = bridge.get_pending_actions()
        if not pending or not pending.get("has_pending"):
            return None
        req_class = pending.get("request_class") or pending.get("request_type") or ""
        req_class_str = str(req_class)

        # OrderRequest: submit current order (or LLM-provided ordering if
        # ever reified). Most stack-trigger ordering is "default order is
        # fine"; sending the bridge's current Ids list confirms it.
        if "Order" in req_class_str and "Group" not in req_class_str:
            if bridge.submit_order():
                self._log_execution_path(ExecutionPath.GRE_AWARE, "order: default ordering via GRE bridge")
                return ClickResult(True, 0, 0, "order", "GRE bridge")
            self._gre_bridge_failed_methods.add("order")
            return None

        # SelectFromGroupsRequest (bug #203): an empty submit is only legal
        # when EVERY group's minSelect is 0. Otherwise keep the most valuable
        # permanent per group through the typed path. Match 5834a68d T13 sent
        # {} for a minSelect-1 edict and Arena answered IllegalRequest x4.
        if "SelectFromGroups" in req_class_str:
            from arenamcp.decisions import (
                build_pending_decision,
                select_from_groups_safe_default,
                submit_option,
            )

            decision = build_pending_decision(
                pending,
                resolve_instance=lambda iid: self._card_name_by_instance_id(game_state, iid),
            )
            if decision is not None and decision.request_type == "SelectFromGroups":
                choice = select_from_groups_safe_default(decision, game_state)
                if choice is not None and decision.selection_is_valid(choice):
                    if submit_option(bridge, decision, choice):
                        self._log_execution_path(
                            ExecutionPath.GRE_AWARE,
                            "order: select_from_groups safe default via GRE bridge",
                        )
                        return ClickResult(True, 0, 0, "order", "GRE bridge")
                self._gre_bridge_failed_methods.add("order")
                return None
            # No typed structure (older bridge): the legacy empty submit stands,
            # but only as the "confirm the default" gamble it always was.
            if bridge.submit_select_from_groups([]):
                self._log_execution_path(
                    ExecutionPath.GRE_AWARE, "order: select_from_groups default via GRE bridge"
                )
                return ClickResult(True, 0, 0, "order", "GRE bridge")
            self._gre_bridge_failed_methods.add("order")
            return None

        return None

    def _try_gre_bridge_select_replacement(
        self, action: GameAction, game_state: dict[str, Any]
    ) -> ClickResult | None:
        """Submit a SelectReplacement choice via GRE bridge.

        Uses action.modal_index as the replacement index when set,
        otherwise picks index 0. Honors a 'decline' card_name / no-op
        modal as a decline when the request is optional.
        """
        bridge = _progress_bridge_for(self, game_state)
        pending = bridge.get_pending_actions()
        if not pending or not pending.get("has_pending"):
            return None
        req_class = pending.get("request_class") or pending.get("request_type") or ""
        if "SelectReplacement" not in str(req_class):
            return None

        button_name = (action.card_name or "").lower().strip()
        if button_name in ("decline", "cancel", "no", "skip"):
            if bridge.submit_select_replacement(decline=True):
                self._log_execution_path(
                    ExecutionPath.GRE_AWARE, "select_replacement: declined via GRE bridge"
                )
                return ClickResult(True, 0, 0, "select_replacement", "GRE bridge")
            self._gre_bridge_failed_methods.add("select_replacement")
            return None

        idx = int(getattr(action, "modal_index", 0) or 0)
        if bridge.submit_select_replacement(index=idx):
            self._log_execution_path(
                ExecutionPath.GRE_AWARE, f"select_replacement: index {idx} via GRE bridge"
            )
            return ClickResult(True, 0, 0, "select_replacement", "GRE bridge")
        self._gre_bridge_failed_methods.add("select_replacement")
        return None

    def _try_gre_bridge_select_n(self, action: GameAction, game_state: dict[str, Any]) -> ClickResult | None:
        """Submit SelectN / Search / SelectCounters via the GRE bridge.

        The LLM gives us `select_card_names`; we resolve those names to
        grp_ids by scanning the game state's known zones (library peek,
        hand, battlefield, graveyard, exile, stack). If we can't find a
        specific grp_id match, we submit an empty list which triggers
        `SubmitArbitrary()` on the plugin side — the game will pick
        automatically rather than leave the selection hanging.

        This path exists specifically to avoid the mouse-click fallback
        (`_exec_select_n`) which clicks by list index and often misses
        the actual option positions, causing the autopilot to loop.
        """
        bridge = _progress_bridge_for(self, game_state)
        pending = bridge.get_pending_actions()
        if not pending or not pending.get("has_pending"):
            return None

        req_type = str(pending.get("request_type") or "")
        req_class = str(pending.get("request_class") or "")

        # Only handle SelectN and Search variants; other request types
        # need dedicated paths.
        is_select_n = "SelectN" in req_class or "Search" in req_class or req_type in ("SelectN", "Search")
        if not is_select_n:
            return None

        desired_names = [
            (n or "").lower().strip() for n in (action.select_card_names or []) if n and (n or "").strip()
        ]
        if not desired_names and action.card_name:
            desired_names = [action.card_name.lower().strip()]

        from arenamcp.card_name_choice import is_card_name_request
        from arenamcp.decisions import is_zone_selection_request

        if is_zone_selection_request(pending):
            from arenamcp.decisions import build_pending_decision, submit_option

            decision = build_pending_decision(pending)
            if decision is None or not desired_names:
                return None
            chosen = []
            for name in desired_names:
                matches = [
                    option.option_id
                    for option in decision.options
                    if option.meta.get("choice") == "zone"
                    and (
                        option.label.casefold() == name.casefold()
                        or name.casefold() in option.label.casefold()
                    )
                ]
                if len(matches) != 1:
                    return None
                chosen.extend(matches)
            if not decision.selection_is_valid(chosen):
                return None
            if submit_option(bridge, decision, chosen):
                return ClickResult(True, 0, 0, "select_n", "GRE bridge")
            self._gre_bridge_failed_methods.add("select_n")
            return None

        if is_card_name_request(pending):
            from arenamcp.decisions import build_pending_decision, submit_option

            decision = build_pending_decision(pending)
            if decision is None or not desired_names:
                return None
            chosen = []
            for name in desired_names:
                matches = [
                    option.option_id
                    for option in decision.options
                    if option.label.casefold() == name.casefold()
                ]
                if len(matches) != 1:
                    return None
                chosen.extend(matches)
            if not decision.selection_is_valid(chosen):
                return None
            if submit_option(bridge, decision, chosen):
                return ClickResult(True, 0, 0, "select_n", "GRE bridge")
            self._gre_bridge_failed_methods.add("select_n")
            return None

        decision_context = game_state.get("decision_context") or {}
        offered_colors = [option.get("id") for option in pending.get("select_n_color_options") or []]
        from arenamcp.basic_land_choice import basic_land_ids, basic_land_ids_for_names

        land_ids = basic_land_ids(pending)
        if land_ids is not None:
            # BasicLandType is not a card id (Plains=1, never grp 75556).
            from arenamcp.decisions import build_pending_decision, submit_option

            decision = build_pending_decision(pending)
            chosen = [f"sel:{value}" for value in basic_land_ids_for_names(desired_names, land_ids)]
            if decision is None or not decision.selection_is_valid(chosen):
                return None
            if submit_option(bridge, decision, chosen):
                return ClickResult(True, 0, 0, "select_n", "GRE bridge")
            self._gre_bridge_failed_methods.add("select_n")
            return None
        if not offered_colors and decision_context.get("type") == "choose_color":
            offered_colors = list(decision_context.get("option_ids") or decision_context.get("ids") or [])
        if offered_colors:
            # "Choose a color" (color_choice.py): names map to CardColor ids,
            # never to cards — a card-name scan would submit an empty pick.
            from arenamcp.color_choice import color_ids_for_names

            color_ids = color_ids_for_names(desired_names, offered_colors)
            if not color_ids:
                logger.info(f"GRE bridge select_n: {desired_names} is not an offered colour {offered_colors}")
                return None
            if bridge.submit_selection(color_ids):
                self._log_execution_path(
                    ExecutionPath.GRE_AWARE,
                    f"select_n: colour {color_ids} (req={req_class or req_type}) via GRE bridge",
                )
                return ClickResult(True, 0, 0, "select_n", "GRE bridge")
            logger.info("GRE bridge select_n (colour) failed, surfacing manual-required to caller")
            self._gre_bridge_failed_methods.add("select_n")
            return None

        # Decide whether the request takes instance IDs or grp IDs. For
        # most library-reveal style selections (Lluwen, Scry, Surveil,
        # mill-then-pick) the IdType is InstanceId — two copies of the
        # same card have different instance IDs. Submitting grp_ids in
        # that case silently no-ops and the game keeps asking.
        #
        # Prefer the explicit fields from the bridge response when they
        # exist (newer plugin builds — see HandleGetPendingActions for
        # SelectNRequest). Fall back to decision_context for older
        # bridges that only emitted the reflected request_payload.
        decision_context = game_state.get("decision_context") or {}
        explicit_ids = pending.get("select_n_ids")
        if isinstance(explicit_ids, list):
            try:
                option_ids = [int(x) for x in explicit_ids]
            except (TypeError, ValueError):
                option_ids = []
        else:
            option_ids = decision_context.get("option_ids") or []
            try:
                option_ids = [int(x) for x in option_ids]
            except (TypeError, ValueError):
                option_ids = []

        # Explicit flag wins; fall back to id_type string parsing + the
        # battlefield-membership heuristic when the bridge didn't tag it.
        explicit_is_instance = pending.get("select_n_is_instance_id")
        if isinstance(explicit_is_instance, bool):
            wants_instance_ids = explicit_is_instance
        else:
            id_type = str(pending.get("select_n_id_type") or decision_context.get("id_type") or "").strip()
            wants_instance_ids = (
                "InstanceId" in id_type
                or "instance" in id_type.lower()
                or (
                    len(option_ids) > 0
                    and len(option_ids) <= 20
                    and all(
                        any(
                            int(c.get("instance_id") or 0) == oid
                            for c in (
                                game_state.get("battlefield", [])
                                + game_state.get("library_top_revealed", [])
                                + game_state.get("hand", [])
                                + game_state.get("graveyard", [])
                                + game_state.get("stack", [])
                                + game_state.get("exile", [])
                            )
                            if isinstance(c, dict)
                        )
                        for oid in option_ids[:5]
                    )
                )
            )

        # Selection size: prefer explicit min/max from the bridge so the
        # match loop doesn't over- or under-collect when decision_context
        # is empty (e.g. fresh CastingTime sub-decision).
        try:
            select_min = int(pending.get("select_n_min") or 0)
        except (TypeError, ValueError):
            select_min = 0
        try:
            select_max = int(pending.get("select_n_max") or 0)
        except (TypeError, ValueError):
            select_max = 0
        if select_max > 0:
            target_count = select_max
        else:
            try:
                target_count = max(1, int(decision_context.get("count") or 1))
            except (TypeError, ValueError):
                target_count = 1

        matched_ids: list[int] = []
        zone_keys = (
            "library",
            "library_top_revealed",
            "hand",
            "battlefield",
            "battlefield_player",
            "battlefield_opponent",
            "graveyard",
            "graveyard_player",
            "graveyard_opponent",
            "exile",
            "stack",
        )

        if wants_instance_ids:
            # Resolve desired_names against visible cards and submit their
            # instance_ids — restricted to option_ids when available.
            option_id_set = set(option_ids)
            for zone_key in zone_keys:
                zone = game_state.get(zone_key)
                if not isinstance(zone, list):
                    continue
                for card in zone:
                    if not isinstance(card, dict):
                        continue
                    name = str(card.get("name") or "").lower().strip()
                    iid = int(card.get("instance_id") or 0)
                    if not (name and iid):
                        continue
                    if option_id_set and iid not in option_id_set:
                        continue
                    for want in desired_names:
                        if want and (want == name or want in name or name in want):
                            if iid not in matched_ids:
                                matched_ids.append(iid)
                            break
                    if len(matched_ids) >= target_count:
                        break
                if len(matched_ids) >= target_count:
                    break

        if not matched_ids:
            # Collect candidate cards by grp_id from every visible zone
            # (falls back to this path when IdType is grp-based or we
            # couldn't resolve by instance).
            for zone_key in zone_keys:
                zone = game_state.get(zone_key)
                if not isinstance(zone, list):
                    continue
                for card in zone:
                    if not isinstance(card, dict):
                        continue
                    name = str(card.get("name") or "").lower().strip()
                    grp = card.get("grp_id") or 0
                    if not (name and grp):
                        continue
                    for want in desired_names:
                        if want and (want == name or want in name or name in want):
                            if int(grp) not in matched_ids:
                                matched_ids.append(int(grp))
                            break

            # Fallback: some SelectN targets are library-top reveals (Lluwen ETB,
            # Cultivate, etc.) that don't appear in hand/battlefield/graveyard.
            # Resolve by card name lookup against the card DB so we can still
            # submit the right grp_id.
            if not matched_ids and desired_names:
                try:
                    from arenamcp.card_db import get_card_database

                    card_db = get_card_database()
                    for want in desired_names:
                        card = card_db.get_card_by_name(want)
                        if card and getattr(card, "arena_id", 0):
                            grp = int(card.arena_id)
                            if grp not in matched_ids:
                                matched_ids.append(grp)
                    if matched_ids:
                        logger.info(f"select_n: resolved {desired_names} via card DB -> {matched_ids}")
                except Exception as e:
                    logger.debug(f"select_n card DB lookup failed: {e}")

        # Mandatory-selection fallback: if we couldn't resolve specific cards
        # but the request REQUIRES at least select_min picks (e.g. end-of-turn
        # discard down to 7), an empty/arbitrary submit is rejected and loops
        # forever. Pick select_min candidate ids so the decision completes.
        if not matched_ids and select_min > 0 and option_ids:
            matched_ids = [int(x) for x in list(option_ids)[:select_min]]
            logger.info(
                f"select_n: mandatory min={select_min}, no pick resolved — "
                f"defaulting to first {len(matched_ids)} candidate(s) {matched_ids}"
            )

        # Submit — empty list → SubmitArbitrary (safe fallback when we can't
        # resolve a specific option)
        success = bridge.submit_selection(matched_ids)
        if success:
            id_kind = "instance_ids" if wants_instance_ids else "grp_ids"
            method = f"{len(matched_ids)} {id_kind}" if matched_ids else "arbitrary"
            self._log_execution_path(
                ExecutionPath.GRE_AWARE, f"select_n: {method} (req={req_class or req_type}) via GRE bridge"
            )
            return ClickResult(True, 0, 0, "select_n", "GRE bridge")

        logger.info("GRE bridge select_n failed, surfacing manual-required to caller")
        self._gre_bridge_failed_methods.add("select_n")
        return None

    def _try_gre_bridge_scry(self, action: GameAction, game_state: dict[str, Any]) -> ClickResult | None:
        """Submit a scry / surveil-style GroupRequest via the bridge.

        The client represents scry as a `GroupRequest` over the cards being
        scryed, expecting two Groups in the response (top and bottom of the
        library). The LLM gives us:
          - `select_card_names`: the card(s) to keep on top
          - `scry_position`: "top" or "bottom" — applied to all revealed
             cards when no specific names are given

        Cards not named in `select_card_names` go to the other group.
        """
        bridge = _progress_bridge_for(self, game_state)
        pending = bridge.get_pending_actions()
        if not pending or not pending.get("has_pending"):
            return None

        req_class = str(pending.get("request_class") or "")
        if "GroupRequest" not in req_class and "Group" not in str(pending.get("request_type") or ""):
            return None

        # Extract the revealed instance IDs the request is asking us to order.
        request_payload = pending.get("request_payload") or {}
        instance_ids_raw = (
            pending.get("group_instance_ids")
            or request_payload.get("instanceIds")
            or (pending.get("decision_context") or {}).get("instanceIds")
            or []
        )
        instance_ids: list[int] = []
        for v in instance_ids_raw:
            try:
                instance_ids.append(int(v))
            except (TypeError, ValueError):
                continue
        if not instance_ids:
            logger.info("scry: GroupRequest has no instanceIds; cannot split top/bottom")
            return None

        # Map the LLM's chosen names to instance IDs via the stack / library
        # peek in game state.
        desired_names = [
            (n or "").lower().strip() for n in (action.select_card_names or []) if n and (n or "").strip()
        ]
        name_to_iid: dict[str, list[int]] = {}
        for zone_key in ("library_top_revealed", "stack", "scry_cards", "revealed"):
            zone = game_state.get(zone_key)
            if not isinstance(zone, list):
                continue
            for card in zone:
                if not isinstance(card, dict):
                    continue
                name = str(card.get("name") or "").lower().strip()
                iid = card.get("instance_id") or card.get("instanceId") or 0
                if name and iid:
                    name_to_iid.setdefault(name, []).append(int(iid))

        top_ids: list[int] = []
        if desired_names:
            for want in desired_names:
                matched = []
                for name, iids in name_to_iid.items():
                    if want == name:
                        for iid in iids:
                            if iid in instance_ids:
                                matched.append(iid)
                if not matched:
                    return None  # An expired SelectN label is not a scry instruction.
                top_ids.extend(iid for iid in dict.fromkeys(matched) if iid not in top_ids)

        # With no named cards, require explicit top/bottom intent.
        pos = (action.scry_position or "").lower()
        if not desired_names and pos not in {"top", "bottom"}:
            return None
        if not top_ids and not desired_names and pos == "top":
            top_ids = list(instance_ids)
            # pos == "bottom": leave top empty (all go bottom)

        bottom_ids = [iid for iid in instance_ids if iid not in top_ids]

        # Use the live specs, including their order and bounds. A surveil or
        # London Group is not a scry merely because a stale plan says so.
        from arenamcp.decisions import build_pending_decision, submit_option

        decision = build_pending_decision(pending)
        chosen = [f"grp:{iid}:top" for iid in top_ids] + [f"grp:{iid}:bottom" for iid in bottom_ids]
        if decision is None or not decision.selection_is_valid(chosen):
            return None
        success = submit_option(bridge, decision, chosen)
        if success:
            self._log_execution_path(
                ExecutionPath.GRE_AWARE, f"scry: top={len(top_ids)} bottom={len(bottom_ids)} via GRE bridge"
            )
            return ClickResult(True, 0, 0, "scry", "GRE bridge")

        logger.info("GRE bridge scry failed, surfacing manual-required to caller")
        self._gre_bridge_failed_methods.add("scry")
        return None

    # ------------------------------------------------------------------
    # Safe-default net for non-passable interactive GRE requests
    # ------------------------------------------------------------------
    #
    # Many interactive requests (Group bottoming, SelectN, Search,
    # NumericInput, SelectTargets, ...) do NOT accept a pass. When the
    # planner/fallback can only produce pass/resolve for one of these, the
    # plugin rejects the pass, the "blocked action repeated" guard fires, and
    # the autopilot dead-loops on the opening interaction (observed live with
    # the London-mulligan bottoming GroupRequest). These helpers submit a
    # *legal* typed default via the bridge so the GRE always advances.

    @staticmethod
    def _plan_cannot_legally_submit(plan: ActionPlan | None) -> bool:
        """True when the plan can't produce a real (non-pass) submission."""
        if not plan or not plan.actions:
            return True
        passive = {ActionType.PASS_PRIORITY, ActionType.RESOLVE}
        return all(a.action_type in passive for a in plan.actions)

    def _is_non_passable_interactive(self, game_state: dict[str, Any]) -> bool:
        """True when the pending bridge request is interactive and rejects pass.

        Excludes the ActionsAvailable priority window (the normal
        play-land/cast/attack/pass path) and the dedicated Mulligan keep/mull
        request, both of which have their own correct handling.
        """
        btype = str(game_state.get("_bridge_request_type") or "")
        bclass = str(game_state.get("_bridge_request_class") or "")
        if not btype and not bclass:
            return False
        if "ActionsAvailable" in btype or "ActionsAvailable" in bclass:
            return False
        # The Mulligan keep/mull decision (request type "Mulligan") is its own
        # critical path. Note the post-keep London bottoming step is a separate
        # GroupRequest (type "Group", context "LondonMulligan"), which IS
        # handled by the net below.
        if btype in ("Mulligan", "MulliganReq", "MulliganRequest") or bclass == "MulliganRequest":
            return False
        return not game_state.get("_bridge_can_pass")

    def _try_interactive_safe_default(self, game_state: dict[str, Any], trigger: str) -> bool | None:
        """Submit a typed safe default for a non-passable interactive request.

        Returns True if a legal default was submitted, False if every attempt
        (including MTGA's own AutoRespond) failed, or None if the request
        isn't actionable here (dry-run, bridge offline, or nothing pending).
        """
        bridge = _progress_bridge_for(self, game_state)
        if self._config.dry_run:
            return None
        if not (bridge.connected or bridge.connect()):
            return None
        pending = bridge.get_pending_actions()
        if not pending or not pending.get("has_pending"):
            return None

        if is_sideboarding(pending):
            return False  # A deck needs explicit review/submission, never a gameplay default.

        from arenamcp.card_name_choice import is_card_name_request
        from arenamcp.decisions import is_zone_selection_request

        if is_zone_selection_request(pending):
            return False  # Arena rejects SubmitArbitrary/AutoResp on zone selections.

        if is_card_name_request(pending):
            return False  # A card name needs an explicit choice, never arbitrary/AutoRespond.

        dec_type = self._decision_type(game_state)
        btype = str(game_state.get("_bridge_request_type") or pending.get("request_type") or "")
        bclass = str(game_state.get("_bridge_request_class") or pending.get("request_class") or "")
        label = btype or bclass or dec_type or "interactive"
        from arenamcp.play_safety import pending_x_source, useful_tutor_x, x_choice_reason

        def _ok(detail: str) -> bool:
            self._log_execution_path(ExecutionPath.GRE_AWARE, f"{label}: safe-default submission ({detail})")
            self._record_autopilot_decision(
                game_state,
                trigger,
                action_type="safe_default",
                summary=f"{label}: {detail}",
            )
            return True

        # These families reject ClientMessageType_AutoResp. A successful
        # bridge invocation only means the message was sent, not accepted
        # (bug_20261025_132718: six rejected Charm replies exhausted the rope).
        if "Distribution" in btype + bclass or dec_type == "distribution":
            # Forgotten Ancient, bug_20261104_200450: AutoResp was sent
            # successfully but Arena rejected it as UnexpectedMessage.
            # A split needs an explicit plan; do not claim an automatic answer.
            return False

        if "CastingTimeOption" in btype + bclass or dec_type == "casting_time_options":
            from arenamcp.casting_options import casting_fallback_choice
            from arenamcp.decisions import build_pending_decision, submit_option
            from arenamcp.play_safety import filter_play_options

            decision = build_pending_decision(pending, game_state=game_state)
            if decision is not None:
                decision = filter_play_options(decision, game_state)
                selected, reason = casting_fallback_choice(decision, game_state)
                if selected and decision.selection_is_valid(selected):
                    if submit_option(bridge, decision, selected):
                        return _ok(reason)
                    return False
            if pending.get("can_cancel") and bridge.cancel_action():
                self._note_cast_rollback("CastingTimeOptions cancelled (no safe default)")
                return _ok("cancelled: no safe casting choice")
            return False

        if "PayCosts" in btype + bclass or dec_type == "pay_costs":
            from arenamcp.mana_payment import choose_payment_source, payment_shortfall

            if self._should_decline_optional_cost(game_state):
                return bool(pending.get("can_cancel") and bridge.cancel_action())
            if bridge.submit_auto_tap():
                return _ok("auto-pay")
            context = game_state.get("decision_context") or {}
            shortfall = payment_shortfall(context)
            if shortfall or context.get("no_payment_route"):
                return self._cancel_unpayable_costs(
                    game_state, trigger, f"PayCosts cancelled ({shortfall or 'no payment route'})"
                )
            step = choose_payment_source(context)
            if step and bridge.submit_payment_action(
                step["instance_id"], step["ability_grp_id"], step["color"]
            ):
                return _ok("manual mana payment")
            return False

        # Combat declarations: never MTGA's AutoRespond (unvalidated), but a
        # declaration we can check against the board.
        if dec_type == "declare_blockers" or "DeclareBlock" in btype + bclass:
            return self._safe_default_blocks(game_state, pending, _ok)
        if dec_type == "declare_attackers" or "DeclareAttack" in btype + bclass:
            return self._safe_default_attacks(game_state, pending, _ok)

        # SelectFromGroups (bug #203): edict-style "keep one of each type".
        # Must be checked BEFORE the generic Group branch — "SelectFromGroups"
        # contains "Group", which routed it to submit_group/submit_order (both
        # wrong request classes) and then to an illegal empty submit.
        if (
            dec_type in ("select_from_groups", "search_from_groups")
            or "SelectFromGroups" in btype + bclass
            or "SearchFromGroups" in btype + bclass
        ):
            return self._safe_default_select_from_groups(game_state, pending, _ok)

        # Group: London-mulligan bottoming / scry-surveil / ordering default.
        if (
            "Group" in btype or "Group" in bclass or dec_type == "group_selection"
        ) and "SelectFromGroups" not in btype + bclass:
            res = self._try_gre_bridge_group_default(game_state, pending)
            if res is not None and res.success:
                return _ok("group default")

        # SelectN / Search: submit the resolvable selection, else SubmitArbitrary.
        if (
            dec_type in ("select_n", "selection_generic", "search")
            or "SelectN" in btype
            or "SelectN" in bclass
            or "Search" in btype
            or "Search" in bclass
        ):
            res = self._try_gre_bridge_select_n(GameAction(action_type=ActionType.SELECT_N), game_state)
            if res is not None and res.success:
                return _ok("select_n/search min-or-arbitrary")
            from arenamcp.basic_land_choice import basic_land_ids
            from arenamcp.decisions import is_zone_selection_request

            if basic_land_ids(pending) is not None:
                return False  # Never turn a missing basic-land choice into SubmitArbitrary.
            if is_zone_selection_request(pending):
                return False  # Arena rejects SubmitArbitrary/AutoResp on zone selections.
            if bridge.submit_selection([]):
                return _ok("empty selection (SubmitArbitrary)")

        # NumericInput: min (or first suggested) legal value.
        if dec_type == "numeric_input" or "Numeric" in btype or "Numeric" in bclass:
            value = self._safe_default_numeric(pending)
            source = pending_x_source(game_state)
            if not useful_tutor_x(game_state, source, value) or (
                source and x_choice_reason(game_state, source, value)
            ):
                if pending.get("can_cancel") and bridge.cancel_action():
                    return _ok("cancelled: no useful X value")
                return False
            if bridge.submit_numeric(value):
                return _ok(f"numeric={value}")

        if dec_type == "target_selection" or "SelectTargets" in btype or "SelectTargets" in bclass:
            from arenamcp.action_planner import DECLINE_DECISION, NO_TARGETS_DECISION, ActionPlanner
            from arenamcp.decisions import build_pending_decision, submit_option

            decision = build_pending_decision(pending)
            if decision is None:
                # No legal target at all (bug_20261013_202204: Tam's Resistance,
                # "up to one target creature", cast with no creature on the
                # battlefield went MANUAL REQUIRED). An "up to N" spell resolves
                # with none: commit the targets as they are. A required target
                # with none legal cannot resolve: back out if Arena allows it.
                if _targets_optional(pending) and bridge.submit_targets([]):
                    return _ok("no legal targets; committed with none")
                if pending.get("can_cancel") and bridge.cancel_action():
                    return _ok("cancelled: no legal target")
                return False
            target_planner = ActionPlanner.__new__(ActionPlanner)
            # Aimed so removal kills (or kept), and away from unpayable ward.
            selected = target_planner.targeting_fallback_choice(decision, game_state)
            if selected == [DECLINE_DECISION]:
                if decision.can_cancel and bridge.cancel_action():
                    return _ok("cancelled unsafe targeting")
                if trigger != "watchdog":
                    return False
            elif selected == [NO_TARGETS_DECISION]:
                if decision.selection_is_valid([]) and submit_option(bridge, decision, []):
                    return _ok("up to N targets: none chosen")
            elif selected and submit_option(bridge, decision, selected):
                return _ok("controller-aware target selection")
            elif not selected and decision.selection_is_valid([]) and submit_option(bridge, decision, []):
                return _ok("up to N targets: none chosen")
            if trigger != "watchdog":
                return False
            # Arena's clock is nearly out and nothing above is confirmed safe.
            # A timeout can lose the game (2026-10-18 18:38, ResultReason_Timeout),
            # so: back out when Arena allows it, else the model's own pick for
            # this request (refused only as ambiguous), else Arena's default.
            if decision.can_cancel and bridge.cancel_action():
                return _ok("cancelled: no confirmed-safe target")
            handed_off = getattr(self, "_handed_off_model_pick", None)
            model_pick = handed_off(decision, game_state) if callable(handed_off) else []
            if model_pick and submit_option(bridge, decision, model_pick):
                return _ok(f"the model's own pick {model_pick}")
            if bridge.auto_respond():
                return _ok("auto_respond (Arena's default target)")
            return False

        # AssignDamage: lethal damage to each blocker, the rest tramples over (#102).
        if dec_type == "assign_damage" or "AssignDamage" in btype + bclass:
            res = self._try_gre_bridge_assign_damage(
                GameAction(action_type=ActionType.ASSIGN_DAMAGE), game_state
            )
            if res is not None and res.success:
                return _ok("deterministic damage assignment")

        # SelectReplacement: first replacement.
        if dec_type == "select_replacement" or "SelectReplacement" in btype or "SelectReplacement" in bclass:
            if bridge.submit_select_replacement(index=0):
                return _ok("replacement index 0")

        # Ordering: accept the given default order. (SelectFromGroups is
        # handled above — an empty submit there is illegal unless every
        # group's minSelect is 0, bug #203.)
        if dec_type in ("order_triggers", "order_combat_damage"):
            if bridge.submit_order():
                return _ok("default order")

        # Universal fallback: MTGA's own "do the default" for this request.
        from arenamcp.decisions import is_zone_selection_request

        if is_zone_selection_request(pending):
            return False
        if bridge.auto_respond():
            return _ok("auto_respond")
        return False

    def _safe_default_select_from_groups(
        self, game_state: dict[str, Any], pending: dict[str, Any], ok: Any
    ) -> bool:
        """Answer a SelectFromGroups edict with a deterministic legal keep (bug #203).

        Match 5834a68d T13: the watchdog answered Liliana's "choose a permanent
        of each type" with submit_group/submit_order (wrong request classes)
        and finally an empty select_from_groups submit, which Arena rejected
        with IllegalRequest — yet the caller logged "safe default sent". This
        handler submits one kept permanent per group through the typed path
        and reports False when nothing legal could be submitted.
        """
        from arenamcp.decisions import (
            build_pending_decision,
            select_from_groups_safe_default,
            submit_option,
        )

        bridge = _progress_bridge_for(self, game_state)
        decision = build_pending_decision(
            pending,
            resolve_instance=lambda iid: self._card_name_by_instance_id(game_state, iid),
        )
        if decision is None or decision.request_type not in ("SelectFromGroups", "SearchFromGroups"):
            return False
        choice = select_from_groups_safe_default(decision, game_state)
        if choice is None or not decision.selection_is_valid(choice):
            logger.info(
                "Safe-default select_from_groups: no legal keep determinable for %s; reporting failure",
                decision.source_label or "the edict",
            )
            return False
        if not submit_option(bridge, decision, choice):
            return False
        names = []
        for option_id in choice:
            option = decision.find(option_id)
            if option is not None:
                names.append(option.label)
        return ok("select_from_groups keep: " + (", ".join(names) or "nothing required"))

    def _safe_default_blocks(self, game_state: dict[str, Any], pending: dict[str, Any], ok: Any) -> bool:
        """Declare solver-checked blocks (or none) when the planner produced no declaration.

        2026-10-06 15:23:16: the planner's blocks failed to parse, and this
        net refused every DeclareBlockers request, so a legal no-block and a
        legal block both ended in MANUAL REQUIRED until a backstop retry.
        Blocks come from ``combat_strategy.safe_default_blocks`` (survive
        lethal, then sensible exchanges, minus wasteful chumps). An unknown
        board still declines rather than guessing.
        """
        from arenamcp.combat_strategy import safe_default_blocks

        choice = safe_default_blocks(game_state, pending)
        if choice is None:
            logger.info("Safe-default blocks: board not verifiable; leaving the declaration to the user")
            return False
        assignments, reason = choice
        names = {card.get("instance_id"): card.get("name") for card in game_state.get("battlefield") or []}

        def label(identity: int) -> str:
            return f"{names.get(identity) or 'Creature'} [id:{identity}]"

        action = GameAction(
            action_type=ActionType.DECLARE_BLOCKERS,
            blocker_assignments={label(b): label(a) for b, a in assignments.items()},
            blocker_instance_assignments=dict(assignments),
            reasoning=f"Safe default: {reason}",
        )
        logger.info("Safe-default blocks: %s", reason)
        result = self._try_gre_bridge_blockers(action)
        if result is not None and result.success:
            return bool(ok(f"declare_blockers: {reason}"))
        return False

    def _safe_default_attacks(self, game_state: dict[str, Any], pending: dict[str, Any], ok: Any) -> bool:
        """Declare the combat solver's attack (or none) instead of AutoRespond.

        AutoResp on a DeclareAttackersRequest (2026-10-05 22:19:14) was followed
        by the same request again. Without forced attackers this declares what
        ``combat_strategy.combat_choice`` picks, through the same bridge path
        as planner attacks, so the all-in rule and the losing-attack guard
        apply (bug_20261006_185403: with the model down, a free attack on an
        empty board was skipped at 18:49:54). An empty declaration is the
        legal "Done" when the solver declines or cannot be submitted. When a
        creature must attack, only those attack, at the opponent when that is
        a legal recipient.
        """
        from arenamcp.combat_targets import attack_candidates, recipient_key, recipient_label

        candidates = attack_candidates(game_state, pending) or []
        forced = [entry for entry in candidates if isinstance(entry, dict) and entry.get("mustAttack")]
        # #210: this turn's attack tax was cancelled unpaid. The safe default
        # used to refuse here ("an attack selection is already pending") and
        # the turn burned down to MANUAL REQUIRED; withdraw to a deliberate
        # no-attack instead — unless a creature must attack, which the
        # forced-attackers path below still handles.
        tax_pending = getattr(self, "_attack_tax_pending", None)
        if callable(tax_pending) and tax_pending(game_state) and not forced:
            result = self._withdraw_taxed_attack(_progress_bridge_for(self, game_state), game_state)
            if result is not None and result.success:
                return bool(ok("declare_attackers: no attackers (unpaid attack tax)"))
            logger.warning("Safe-default attacks: attack-tax withdraw failed; leaving it to the user")
            return False
        if any(isinstance(entry, dict) and entry.get("selectedDamageRecipient") for entry in candidates):
            logger.info(
                "Safe-default attacks: an attack selection is already pending; not confirming it blindly"
            )
            return False
        if not forced:
            solver = self._try_bridge_declare_attackers(
                GameAction(
                    action_type=ActionType.DECLARE_ATTACKERS,
                    reasoning="Safe default: the combat solver's attack",
                )
            )
            if solver is not None and solver.success:
                declared = list(getattr(solver.submitted_action, "attacker_names", None) or [])
                logger.info("Safe-default attacks: %s", ", ".join(declared) or "no attackers")
                return bool(
                    ok(
                        "declare_attackers: "
                        + ("solver attack with " + ", ".join(declared) if declared else "no attackers")
                    )
                )
            bridge = _progress_bridge_for(self, game_state)
            # The solver path may have reached Arena before failing: confirm
            # "no attackers" only on an untouched attack request.
            fresh = bridge.get_pending_actions() or {}
            if not (
                fresh.get("has_pending")
                and "DeclareAttack" in str(fresh.get("request_class") or fresh.get("request_type") or "")
            ):
                logger.info("Safe-default attacks: the attack request is no longer pending")
                return False
            if any(
                isinstance(entry, dict) and entry.get("selectedDamageRecipient")
                for entry in attack_candidates(game_state, fresh) or []
            ):
                logger.info(
                    "Safe-default attacks: a partial attack selection is pending; leaving it to the user"
                )
                return False
            response = bridge.submit_attackers_raw([])
            if response and response.get("ok"):
                return bool(ok("declare_attackers: no attackers"))
            logger.warning("Safe-default attacks: no-attack confirm failed: %s", response)
            return False
        names = {card.get("instance_id"): card.get("name") for card in game_state.get("battlefield") or []}
        attacker_names, identities, targets = [], [], {}
        for entry in forced:
            identity = int(entry.get("attackerInstanceId") or 0)
            legal = [r for r in entry.get("legalDamageRecipients") or [] if isinstance(r, dict)]
            if not identity or not legal:
                return False
            try:
                recipient = next((r for r in legal if recipient_key(r)[0] == "player"), legal[0])
                target = recipient_label(recipient, game_state)
            except (TypeError, ValueError):
                return False
            name = f"{names.get(identity) or 'Creature'} [id:{identity}]"
            attacker_names.append(name)
            identities.append(identity)
            targets[name] = target
        action = GameAction(
            action_type=ActionType.DECLARE_ATTACKERS,
            attacker_names=attacker_names,
            attacker_instance_ids=identities,
            attacker_targets=targets,
            reasoning="Safe default: only the creatures that must attack",
        )
        result = self._try_bridge_declare_attackers(action)
        if result is not None and result.success:
            return bool(ok("declare_attackers: required attackers only"))
        return False

    @staticmethod
    def _safe_default_numeric(pending: dict[str, Any]) -> int:
        """Pick a safe legal value for a NumericInputRequest (suggested|min)."""
        disallowed = set()
        for v in pending.get("numeric_disallowed") or []:
            try:
                disallowed.add(int(v))
            except (TypeError, ValueError):
                continue
        for v in pending.get("numeric_suggested") or []:
            try:
                iv = int(v)
            except (TypeError, ValueError):
                continue
            if iv not in disallowed:
                return iv
        try:
            lo = int(pending.get("numeric_min") or 0)
        except (TypeError, ValueError):
            lo = 0
        try:
            hi = int(pending.get("numeric_max") or lo)
        except (TypeError, ValueError):
            hi = lo
        v = lo
        while v in disallowed and v < hi:
            v += 1
        return v

    @staticmethod
    def _first_target_candidate(pending: dict[str, Any]) -> int | None:
        """Return the first legal target instance_id, if any."""
        for c in pending.get("target_candidates") or []:
            if not isinstance(c, dict):
                continue
            try:
                iid = int(c.get("targetInstanceId") or c.get("instance_id") or 0)
            except (TypeError, ValueError):
                continue
            if iid:
                return iid
        return None

    def _try_gre_bridge_group_default(
        self,
        game_state: dict[str, Any],
        pending: dict[str, Any] | None = None,
    ) -> ClickResult | None:
        """Submit a safe-default GroupRequest response via the bridge.

        Two cases, matching MTGA's own LondonWorkflow / ScryWorkflow shapes:
          - London mulligan bottoming: put the worst N cards on the bottom of
            the library, keep the rest in hand. N = GroupSpecs[bottom].LowerBound
            (the slot the client requires us to fill).
          - Scry / surveil / other multi-spec splits: decisions.default_group_choice
            (needed lands and castable spells stay on top), answered per spec.
          - Single-spec ordering: accept the cards in the order/zones presented.

        Returns a ClickResult (success flag set), or None if not a GroupRequest.
        """
        bridge = _progress_bridge_for(self, game_state)
        pending = pending or bridge.get_pending_actions()
        if not pending or not pending.get("has_pending"):
            return None
        btype = str(pending.get("request_type") or "")
        bclass = str(pending.get("request_class") or "")
        if "Group" not in btype and "Group" not in bclass:
            return None

        payload = pending.get("request_payload") or {}
        raw_ids = (
            pending.get("group_instance_ids")
            or payload.get("instanceIds")
            or (game_state.get("decision_context") or {}).get("instanceIds")
            or []
        )
        instance_ids: list[int] = []
        for v in raw_ids:
            try:
                instance_ids.append(int(v))
            except (TypeError, ValueError):
                continue

        specs = pending.get("group_specs") or payload.get("groupSpecs") or []
        context = str(pending.get("group_context") or payload.get("context") or "")

        def _spec_bound(spec: dict[str, Any]) -> int:
            for key in ("lowerBound", "upperBound", "lower_bound", "upper_bound"):
                try:
                    b = int(spec.get(key) or 0)
                except (TypeError, ValueError):
                    b = 0
                if b > 0:
                    return b
            return 0

        def _is_bottom_spec(spec: dict[str, Any]) -> bool:
            zone = str(spec.get("zoneType") or spec.get("zone") or "")
            sub = str(spec.get("subZoneType") or spec.get("subZone") or "")
            return "Bottom" in sub or "Library" in zone

        from arenamcp.decisions import (
            build_pending_decision,
            default_group_choice,
            is_london_group,
            submit_option,
        )

        london = is_london_group(specs, context)
        if not london and instance_ids:
            # Scry / surveil / split windows: answer each GroupSpec with its own
            # zone, in spec order. Counting any Library spec as the "bottom"
            # slot put 7 of 7 surveilled cards into the graveyard (2026-10-06).
            decision = build_pending_decision(pending)
            choice = default_group_choice(decision, game_state)
            if decision is not None and choice:
                if submit_option(bridge, decision, choice):
                    self._log_execution_path(
                        ExecutionPath.GRE_AWARE,
                        f"group: {'; '.join(decision.find(o).label for o in choice)} "
                        f"(ctx={context or '?'}) via GRE bridge",
                    )
                    return ClickResult(True, 0, 0, "group", "GRE bridge")
                self._gre_bridge_failed_methods.add("group")
                return ClickResult(False, 0, 0, "group", "GRE bridge")

        # Determine how many cards must go to the bottom. Prefer the bottom
        # spec's bound (LondonWorkflow reads GroupSpecs[1].LowerBound); fall
        # back to hand_size - 7 for a London mulligan when specs are opaque.
        bottom_count = 0
        for spec in specs if london else []:
            if isinstance(spec, dict) and _is_bottom_spec(spec):
                bottom_count += _spec_bound(spec)
        if bottom_count <= 0 and "LondonMulligan" in context:
            bottom_count = max(0, len(instance_ids) - 7)
        bottom_count = max(0, min(bottom_count, len(instance_ids)))

        if not instance_ids or bottom_count <= 0:
            # Nothing to bottom: accept the default order. Put every card in the
            # first (top/keep) group, mirroring the request's first spec zone.
            top_zone, top_sub = "Hand", "Top"
            if specs and isinstance(specs[0], dict):
                top_zone = str(specs[0].get("zoneType") or specs[0].get("zone") or top_zone)
                top_sub = str(specs[0].get("subZoneType") or specs[0].get("subZone") or top_sub)
            groups = [{"ids": list(instance_ids), "zone": top_zone, "sub_zone": top_sub}]
            for spec in specs[1:]:
                z = str(spec.get("zoneType") or spec.get("zone") or "") if isinstance(spec, dict) else ""
                s = (
                    str(spec.get("subZoneType") or spec.get("subZone") or "")
                    if isinstance(spec, dict)
                    else ""
                )
                groups.append({"ids": [], "zone": z or None, "sub_zone": s or None})
            ok = bridge.submit_group(groups)
            if ok:
                self._log_execution_path(
                    ExecutionPath.GRE_AWARE,
                    f"group: default order ({len(instance_ids)} cards, ctx={context or '?'}) via GRE bridge",
                )
                return ClickResult(True, 0, 0, "group", "GRE bridge")
            self._gre_bridge_failed_methods.add("group")
            return ClickResult(False, 0, 0, "group", "GRE bridge")

        # Bottom the worst N cards; keep the rest in hand. Response shape mirrors
        # MTGA's LondonWorkflow: [Hand/Top keep group, Library/Bottom group].
        from arenamcp.mulligan_policy import laelia_bottom_choice

        bottom_ids = laelia_bottom_choice(game_state, instance_ids, bottom_count)
        if not bottom_ids:
            bottom_ids = self._rank_cards_for_bottoming(instance_ids, game_state)[:bottom_count]
        keep_ids = [iid for iid in instance_ids if iid not in bottom_ids]
        groups = [
            {"ids": keep_ids, "zone": "Hand", "sub_zone": "Top"},
            {"ids": bottom_ids, "zone": "Library", "sub_zone": "Bottom"},
        ]
        ok = bridge.submit_group(groups)
        if ok:
            self._log_execution_path(
                ExecutionPath.GRE_AWARE,
                f"group: bottom {len(bottom_ids)} keep {len(keep_ids)} (ctx={context or '?'}) via GRE bridge",
            )
            return ClickResult(True, 0, 0, "group", "GRE bridge")
        self._gre_bridge_failed_methods.add("group")
        return ClickResult(False, 0, 0, "group", "GRE bridge")

    def _rank_cards_for_bottoming(self, instance_ids: list[int], game_state: dict[str, Any]) -> list[int]:
        """Order instance_ids worst-keep first (best candidates to bottom).

        Heuristic: bottom excess lands first (keep ~4), then highest-cmc
        spells, keeping a low land+cheap-spell base. Cards with no resolvable
        info fall to the end of their bucket — at minimum we still return a
        valid permutation so a default selection is always available.
        """
        info = {iid: self._lookup_card_for_bottoming(iid, game_state) for iid in instance_ids}
        lands = [iid for iid in instance_ids if info[iid] and info[iid]["is_land"]]
        nonlands = [iid for iid in instance_ids if iid not in lands]
        keep_lands = min(len(lands), 4)
        excess_lands = lands[keep_lands:]
        kept_lands = lands[:keep_lands]
        nonlands_sorted = sorted(
            nonlands,
            key=lambda i: -(info[i]["cmc"] if info[i] else 0),
        )
        # Worst first: extra lands, then most expensive spells, then the cheap
        # spells + the lands we'd rather keep (least likely to be bottomed).
        return excess_lands + nonlands_sorted + kept_lands

    def _card_name_by_instance_id(self, game_state: dict[str, Any], instance_id: int) -> str:
        """Best-effort instance_id -> card name from the visible zones.

        Feeds build_pending_decision's resolve_instance so SelectFromGroups
        options (bug #203) carry real card names in labels, logs and the
        identity_known flag instead of synthesized "Permanent <id>" strings.
        """
        for zone_key in (
            "battlefield",
            "command",
            "hand",
            "library_top_revealed",
            "library_visible",
            "pending_selection_objects",
            "revealed_cards",
            "stack",
        ):
            for c in game_state.get(zone_key) or []:
                if not isinstance(c, dict):
                    continue
                try:
                    iid = int(c.get("instance_id") or 0)
                except (TypeError, ValueError):
                    continue
                if iid == instance_id:
                    return str(c.get("name") or "")
        return ""

    def _lookup_card_for_bottoming(
        self, instance_id: int, game_state: dict[str, Any]
    ) -> dict[str, Any] | None:
        """Resolve an instance_id to {name, is_land, cmc} from visible zones."""
        for zone_key in ("hand", "library_top_revealed", "stack"):
            for c in game_state.get(zone_key) or []:
                if not isinstance(c, dict):
                    continue
                try:
                    iid = int(c.get("instance_id") or 0)
                except (TypeError, ValueError):
                    continue
                if iid != instance_id:
                    continue
                type_line = str(c.get("type_line") or "")
                mana_cost = str(c.get("mana_cost") or "")
                return {
                    "name": str(c.get("name") or ""),
                    "is_land": "land" in type_line.lower(),
                    "cmc": self._parse_mana_value(mana_cost),
                }
        return None

    @staticmethod
    def _parse_mana_value(mana_cost: str) -> int:
        """Convert a mana-cost string like '{2}{G}{G}' to a CMC integer."""
        return mana_cost_to_cmc(mana_cost)


def _solver_damage_split(
    assignments: list[dict], battlefield: list[dict], total: int
) -> list[dict[str, int]]:
    """Split ``total`` damage over Arena's receivers to kill the most (and biggest) blockers.

    2026-10-18 pro game, match 2 turn 13: Ruric Thar (7/7 trample) into Tetsuko
    (lethal 5), Voxmancer (2) and Heckler (3): 5 + 2 kills two. Now
    damage_assignment.deterministic_split, which also keeps trample damage
    off the player until every blocker has lethal damage (#102).
    """
    from arenamcp.damage_assignment import deterministic_split

    return deterministic_split(assignments, battlefield, total)
