"""GRE decision-message handlers for arenamcp.

Extracted from arenamcp.gamestate (2026-07-23) — module-level handlers that
translate GRE request messages (mulligan, targets, combat declaration,
pay costs, actions available, etc.) into GameState pending-decision state.
Re-exported from arenamcp.gamestate for backwards compatibility.
"""

import copy
import logging
from typing import TYPE_CHECKING, Any

from arenamcp.basic_land_choice import basic_land_ids, basic_land_options
from arenamcp.card_db import is_unknown_card_name
from arenamcp.color_choice import color_options, color_selection_ids
from arenamcp.gamestate_persistence import mark_match_ended
from arenamcp.gamestate_transforms import (
    _coerce_int,
    _coerce_str_list,
    _ensure_dict_list,
    _ensure_int_list,
    _ensure_list,
)
from arenamcp.mana import LAND_PLAY_ACTION_TYPES

if TYPE_CHECKING:
    from arenamcp.gamestate import GameState

logger = logging.getLogger(__name__)


def _auto_clear_stale_decision(game_state: "GameState") -> bool:
    """Auto-clear stale decisions whose source is no longer on the stack.

    Returns True if the decision was cleared (snapshot_dirty should be set).
    """
    MIN_DECISION_HOLD_S = 5
    _decision_type = (game_state.decision_context or {}).get("type", "")
    _skip_auto_clear = _decision_type in ("actions_available", "pay_costs")
    if not (
        game_state.pending_decision
        and game_state.pending_decision != "Mulligan"
        and game_state.decision_context
        and not _skip_auto_clear
    ):
        return False

    import time as _time

    decision_age = _time.time() - game_state.decision_timestamp if game_state.decision_timestamp else 999
    source_id = game_state.decision_context.get("source_id")
    should_clear = False
    if source_id is not None:
        still_on_stack = any(obj.instance_id == source_id for obj in game_state.stack)
        if not still_on_stack:
            if decision_age >= MIN_DECISION_HOLD_S:
                should_clear = True
                logger.info(
                    f"Auto-clearing stale decision '{game_state.pending_decision}' "
                    f"(source {source_id} no longer on stack, age={decision_age:.1f}s)"
                )
            else:
                logger.debug(
                    f"Decision '{game_state.pending_decision}' source left stack "
                    f"but holding ({decision_age:.1f}s < {MIN_DECISION_HOLD_S}s)"
                )
    elif game_state.decision_timestamp:
        is_busy = "Combat" in game_state.turn_info.phase or len(game_state.stack) > 0
        no_source_timeout = 25 if is_busy else 15
        if decision_age > no_source_timeout:
            should_clear = True
            logger.info(
                f"Auto-clearing stale decision '{game_state.pending_decision}' "
                f"(no source_id, age={decision_age:.0f}s, "
                f"timeout={no_source_timeout}s)"
            )
    if should_clear:
        game_state.pending_decision = None
        game_state.decision_seat_id = None
        game_state.decision_context = None
        game_state.decision_timestamp = 0
        return True
    return False


def prompt_card_ids(prompt: Any) -> list[int]:
    """Instance ids a GRE prompt names in its CardId parameters (zeros dropped).

    Accepts the log's camelCase shape and the bridge's reflected PascalCase one.
    """
    if not isinstance(prompt, dict):
        return []
    ids: list[int] = []
    for param in prompt.get("parameters") or prompt.get("Parameters") or []:
        if not isinstance(param, dict):
            continue
        name = str(param.get("parameterName") or param.get("ParameterName") or "")
        if name != "CardId":
            continue
        value = _coerce_int(
            param.get("numberValue", param.get("NumberValue", param.get("value", param.get("Value")))),
            0,
        )
        if value > 0 and value not in ids:
            ids.append(value)
    return ids


def _optional_prompt_cards(game_state: "GameState", prompt: Any, source_id: int = 0) -> list[dict[str, Any]]:
    """The cards an optional prompt names, with their rules text, for the decision prompt."""
    cards: list[dict[str, Any]] = []
    for instance_id in prompt_card_ids(prompt):
        obj = game_state.game_objects.get(instance_id)
        if obj is None or not obj.grp_id:
            continue
        entry: dict[str, Any] = {
            "instance_id": instance_id,
            "grp_id": obj.grp_id,
            "name": game_state._resolve_card_name(obj.grp_id),
            "controller_seat_id": obj.controller_seat_id or obj.owner_seat_id,
            "oracle_text": "",
        }
        try:
            from arenamcp import card_lookup

            entry["oracle_text"] = str(
                card_lookup.enrich_with_oracle_text(obj.grp_id).get("oracle_text") or ""
            )
        except Exception as error:
            logger.debug(f"optional prompt oracle lookup failed for {obj.grp_id}: {error}")
        cards.append(entry)
    if source_id > 0 and all(c.get("instance_id") != source_id for c in cards):
        source_obj = game_state.game_objects.get(source_id)
        source_ctx = _resolve_request_source_context(game_state, source_id)
        name = str(
            source_ctx.get("source_card")
            or (_decision_source_name(game_state, source_id) if source_obj else "")
            or ""
        )
        oracle = str(source_ctx.get("source_oracle_text") or source_ctx.get("source_card_oracle_text") or "")
        if name or oracle:
            cards.append(
                {
                    "instance_id": source_id,
                    "grp_id": getattr(source_obj, "grp_id", 0) if source_obj else 0,
                    "name": name,
                    "controller_seat_id": (
                        (source_obj.controller_seat_id or source_obj.owner_seat_id)
                        if source_obj is not None
                        else None
                    ),
                    "oracle_text": oracle,
                }
            )
    return cards


def _set_simple_decision(game_state: "GameState", label: str, dec_type: str, raw: dict | None = None) -> None:
    """Set a simple pending decision with optional raw data."""
    import time as _time

    logger.info(f"Captured Decision: {label}")
    game_state.pending_decision = label
    game_state.decision_seat_id = game_state.local_seat_id
    game_state.decision_timestamp = _time.time()
    ctx: dict[str, Any] = {"type": dec_type}
    if raw is not None:
        ctx["raw"] = raw
    game_state.decision_context = ctx


def _decision_source_name(game_state: "GameState", source_id: int) -> str:
    """Name a request's source object, following an ability to its card.

    2026-10-18 20:23:55: the Distribute and Numeric Input handlers fell back to
    ``c.get(...)`` over the zone lists, which hold GameObjects, not dicts, so an
    unnamed source (The Grand Evolution's ability) raised and the whole
    GreToClientEvent was dropped.
    """
    source_obj = game_state.game_objects.get(source_id)
    if source_obj is None:
        return "Unknown"
    return game_state._resolve_object_display_name(source_obj) or "Unknown"


def _resolve_request_source_context(game_state: "GameState", source_id: int) -> dict[str, Any]:
    """Resolve source-card and oracle context for a pending GRE request."""
    if not source_id:
        return {}

    stack_obj = next(
        (obj for obj in game_state.stack if obj.instance_id == source_id),
        None,
    )
    if stack_obj is None:
        stack_obj = game_state.game_objects.get(source_id)
    if stack_obj is None:
        return {}

    resolved: dict[str, Any] = {}
    if stack_obj.parent_instance_id is not None:
        resolved["source_parent_instance_id"] = stack_obj.parent_instance_id
        parent_obj = game_state.game_objects.get(stack_obj.parent_instance_id)
        if parent_obj is not None:
            resolved["source_card"] = game_state._resolve_card_name(parent_obj.grp_id)
            try:
                from arenamcp import card_lookup

                parent_info = card_lookup.enrich_with_oracle_text(parent_obj.grp_id)
                parent_oracle = str(parent_info.get("oracle_text", "") or "")
                if parent_oracle:
                    resolved["source_card_oracle_text"] = parent_oracle
            except Exception:
                pass

    try:
        from arenamcp import card_lookup

        is_ability = stack_obj.object_kind.name == "ABILITY"
        # An ability's id is looked up in the ability table to avoid colliding with card ids.
        lookup = card_lookup.enrich_ability if is_ability else card_lookup.enrich_with_oracle_text
        source_info = lookup(stack_obj.grp_id)
        source_name = str(source_info.get("name", "") or "")
        source_type = str(source_info.get("type_line", "") or "")
        source_oracle = str(source_info.get("oracle_text", "") or "")
        if is_ability and not source_oracle:
            source_oracle = resolved.get("source_card_oracle_text", "")

        if source_oracle:
            resolved["source_oracle_text"] = source_oracle

        if (
            not resolved.get("source_card")
            and source_name
            and not is_unknown_card_name(source_name)
            and source_type.lower() != "ability"
        ):
            resolved["source_card"] = source_name
    except Exception:
        pass

    # (Not an ability's id: the card table names an unrelated card, ledger #88.)
    if not resolved.get("source_card") and getattr(stack_obj.object_kind, "name", "") != "ABILITY":
        resolved_name = game_state._resolve_card_name(stack_obj.grp_id)
        if resolved_name and not resolved_name.startswith("Card#"):
            resolved["source_card"] = resolved_name

    return resolved


def _handle_decision_message(game_state: "GameState", msg_type: str, msg: dict) -> bool:
    """Handle a GRE decision message. Returns True if snapshot_dirty should be set."""
    import time as _time

    if msg_type == "GREMessageType_SubmitDeckReq":
        # BO3 deck submission is a between-games choice, not an opening-hand
        # mulligan. Preserve previous-game evidence until a real game reset.
        submit_req = msg.get("submitDeckReq") or {}
        deck_data = submit_req.get("deck") or {}
        sideboard = deck_data.get("sideboardCards", deck_data.get("sideboard", []))
        game_state.sideboard_cards = list(sideboard or [])
        game_state.pending_decision = "Sideboard"
        game_state.decision_seat_id = game_state.local_seat_id
        game_state.decision_timestamp = _time.time()
        game_state.decision_context = {"type": "sideboard"}
        logger.info("Captured deck submission request: %s sideboard cards", len(game_state.sideboard_cards))
        return True

    elif msg_type == "GREMessageType_MulliganReq":
        logger.info(f"Captured Decision: Mulligan Check ({msg_type})")
        if game_state.turn_info.turn_number > 1:
            logger.info(
                f"Mulligan Request detected at Turn {game_state.turn_info.turn_number} -> Resetting Ghost State."
            )
            game_state.reset()
        game_state.pending_decision = "Mulligan"
        game_state.decision_seat_id = game_state.local_seat_id
        game_state.decision_timestamp = _time.time()
        game_state.decision_context = {"type": "mulligan"}
        if msg_type == "GREMessageType_MulliganReq":
            # Mulligans already taken this game. The GRE omits the field on
            # the first look (0). The log is the only source after a restart
            # without the macOS bridge's player MulliganCount, and the
            # deterministic mulligan policy needs it to know the keep size.
            mulligan_req = msg.get("mulliganReq") or {}
            count = max(0, _coerce_int(mulligan_req.get("mulliganCount", 0), 0))
            game_state.decision_context["mulligan_count"] = count
            if game_state.local_seat_id is not None:
                local_player = game_state.players.get(game_state.local_seat_id)
                if local_player is not None:
                    local_player.mulligan_count = count
            free_count = _coerce_int(mulligan_req.get("freeMulliganCount", 0), 0)
            if free_count > 0:
                game_state.decision_context["free_mulligan_count"] = free_count
        return False

    elif msg_type == "GREMessageType_IntermissionReq":
        logger.info(
            f"IntermissionReq received (turn {game_state.turn_info.turn_number}) - game over/transition"
        )
        intermission_result = msg.get("intermissionReq", {}).get("result")
        if intermission_result:
            game_state.set_result_from_payload(intermission_result, "IntermissionReq")
        game_state.prepare_for_game_end()
        # Only mark the saved match ended for actual match-end intermissions.
        # In BO3, IntermissionReq also fires between games (scope=MatchScope_Game)
        # and we want resume to keep working through sideboard. Match-end is
        # authoritatively confirmed in server.py's finalMatchResult handler;
        # gate here on scope when present, otherwise treat as match-end (BO1).
        intermission_scope = (intermission_result or {}).get("scope")
        if intermission_scope in (None, "", "MatchScope_Match"):
            mark_match_ended()
        game_state.reset()
        game_state.pending_decision = None
        game_state.decision_seat_id = None
        game_state.decision_context = None
        game_state.decision_timestamp = 0
        return False

    elif msg_type == "GREMessageType_PromptReq":
        prompt_text = msg.get("promptReq", {}).get("prompt", {}).get("text", "Action Required")
        logger.info(f"Captured Decision: Prompt ({prompt_text})")
        if game_state.pending_decision == "Mulligan":
            logger.info("Skipping PromptReq — Mulligan decision already active")
        else:
            game_state.pending_decision = prompt_text
            game_state.decision_timestamp = _time.time()
            game_state.decision_context = {"type": "prompt", "text": prompt_text}
        return False

    elif msg_type == "GREMessageType_SelectTargetsReq":
        req = msg.get("selectTargetsReq", {})
        source_id = _coerce_int(req.get("sourceId", 0), 0)
        source_ctx = _resolve_request_source_context(game_state, source_id)
        source_card = source_ctx.get("source_card") or (f"Ability #{source_id}" if source_id else "spell")
        # The GRE re-sends SelectTargetsReq on every re-present (a rejected
        # submit loop produced 850+ identical messages/min live 2026-06-09).
        # Log repeats at DEBUG so a runaway elsewhere can't flood the log.
        _st_sig = ("SelectTargets", source_id)
        if getattr(game_state, "_last_select_targets_log_sig", None) == _st_sig:
            logger.debug(f"Captured Decision: Select Targets (source: {source_card}) [repeat]")
        else:
            game_state._last_select_targets_log_sig = _st_sig
            logger.info(f"Captured Decision: Select Targets (source: {source_card})")
        game_state.pending_decision = "Select Targets"
        game_state.decision_timestamp = _time.time()
        game_state.decision_context = {
            "type": "target_selection",
            "source_card": source_card,
            "source_id": source_id,
            "targets": req.get("targets", []),
            "raw": dict(req),
            **source_ctx,
        }
        return False

    elif msg_type == "GREMessageType_SelectNReq":
        return _handle_select_n_req(game_state, msg)

    elif msg_type == "GREMessageType_GroupReq":
        req = msg.get("groupReq", {})
        if game_state.turn_info.turn_number < 1:
            logger.info(f"Captured Decision: Mulligan Bottom Cards ({msg_type})")
            game_state.pending_decision = "Mulligan Bottom"
            game_state.decision_seat_id = game_state.local_seat_id
            game_state.decision_timestamp = _time.time()
            game_state.decision_context = {"type": "mulligan_bottom", "raw": dict(req)}
        else:
            _set_simple_decision(game_state, "Group Selection", "group_selection", dict(req))
        return False

    elif msg_type == "GREMessageType_GroupOptionReq":
        req = msg.get("groupOptionReq", {})
        options = _ensure_list(req.get("options", []))
        logger.info(f"Captured Decision: Choose Mode ({len(options)} options)")
        game_state.pending_decision = "Choose Mode"
        game_state.decision_timestamp = _time.time()
        game_state.decision_context = {
            "type": "modal_choice",
            "num_options": len(options),
            "options": options,
        }
        return False

    elif msg_type == "GREMessageType_ActionsAvailableReq":
        return _handle_actions_available(game_state, msg)

    elif msg_type == "GREMessageType_ConnectResp":
        connect_resp = msg.get("connectResp", {})
        deck_msg = connect_resp.get("deckMessage", {})
        deck_cards = _ensure_int_list(deck_msg.get("deckCards", []))
        sideboard_cards = _ensure_int_list(deck_msg.get("sideboardCards", []))
        commander_cards = _ensure_int_list(deck_msg.get("commanderGrpIds", []))
        if deck_cards:
            game_state.deck_cards = deck_cards
            game_state.format_profile = None
            logger.info(f"Captured deck list from ConnectResp: {len(deck_cards)} cards")
        if deck_cards or "sideboardCards" in deck_msg:
            game_state.sideboard_cards = sideboard_cards
        if deck_cards or "commanderGrpIds" in deck_msg:
            game_state.commander_grp_ids = commander_cards
        if commander_cards:
            logger.info(f"Captured commander from ConnectResp: {commander_cards}")

        # Update format profile on game_state
        try:
            from arenamcp.format_profile import detect_format_profile

            game_state.format_profile = detect_format_profile(
                {},
                event_name=getattr(game_state, "event_name", ""),
                deck_cards=deck_cards,
                commander_grp_ids=commander_cards,
            )
            logger.info(f"Format classified: {game_state.format_profile.format_summary()}")
        except Exception as e:
            logger.debug(f"Failed to detect format profile in ConnectResp: {e}")

        all_match_cards = list(set(deck_cards + sideboard_cards + commander_cards))
        if all_match_cards:
            prewarmed_count = game_state.prewarm_card_cache(all_match_cards)
            logger.info(f"Pre-warmed {prewarmed_count} grp_id card lookups from ConnectResp")
        if deck_cards:
            game_state.capture_connection_deck()
        return False

    elif msg_type == "GREMessageType_DeclareAttackersReq":
        from arenamcp.combat_targets import attack_request_needs_validation, merge_declare_attackers

        req = msg.get("declareAttackersReq", {})
        legal_attackers = merge_declare_attackers(req) if isinstance(req, dict) else []
        if not legal_attackers:
            legal_attackers = _ensure_list(req.get("attackers", req.get("qualifiedAttackers", [])))
        attacker_names, attacker_ids = [], []
        for atk in legal_attackers:
            obj_id = (
                atk
                if isinstance(atk, int)
                else _coerce_int(
                    atk.get("instanceId", atk.get("attackerInstanceId", 0)),
                    0,
                )
            )
            obj = game_state.game_objects.get(obj_id)
            if obj_id > 0 and obj_id not in attacker_ids:
                attacker_names.append(
                    game_state._resolve_object_display_name(obj) if obj else f"Creature {obj_id}"
                )
                attacker_ids.append(obj_id)
        logger.info(f"Captured Decision: Declare Attackers ({len(attacker_names)} legal)")
        game_state.pending_decision = "Declare Attackers"
        game_state.decision_timestamp = _time.time()
        game_state.legal_actions = [f"Attack with: {name}" for name in attacker_names] + [
            "Done (confirm attackers)"
        ]
        game_state.legal_actions_raw = legal_attackers
        game_state.decision_context = {
            "type": "declare_attackers",
            "legal_attackers": attacker_names,
            "legal_attacker_ids": attacker_ids,
            "raw_attackers": legal_attackers,
        }
        if attack_request_needs_validation(req):
            game_state.decision_context["attack_declaration_needs_validation"] = True
            # Arena can serialize the cost as a single empty message. Preserve
            # its provenance separately from the conservative declaration flag.
            request_id = [msg.get("gameStateId"), msg.get("msgId")]
            if (
                isinstance(req, dict)
                and req.get("manaCost") == [{}]
                and req.get("canSubmitAttackers") is True
                and req.get("qualifiedAttackers")
                and req["qualifiedAttackers"] == req.get("attackers")
                and all(type(i) is int and i > 0 for i in request_id)
                and not attack_request_needs_validation({**req, "manaCost": []})
            ):
                game_state.decision_context["empty_attack_cost_request"] = {
                    "id": request_id,
                    "attackers": legal_attackers,
                }
        return False

    elif msg_type == "GREMessageType_DeclareBlockersReq":
        req = msg.get("declareBlockersReq", {})
        legal_blockers = _ensure_list(req.get("blockers", req.get("qualifiedBlockers", [])))
        blocker_names, blocker_ids = [], []
        attacker_id_set: set[int] = set()
        for blk in legal_blockers:
            obj_id = (
                blk
                if isinstance(blk, int)
                else _coerce_int(
                    blk.get("instanceId", blk.get("blockerInstanceId", 0)),
                    0,
                )
            )
            obj = game_state.game_objects.get(obj_id)
            if obj_id > 0 and obj_id not in blocker_ids:
                blocker_names.append(
                    game_state._resolve_object_display_name(obj) if obj else f"Creature {obj_id}"
                )
                blocker_ids.append(obj_id)
            # Each Blocker entry names the attackers it may legally block
            # (GreProtobuf Blocker.attackerInstanceIds). Their union is every
            # BLOCKABLE attacker, even if attackState was missed (issue #420).
            if isinstance(blk, dict):
                attacker_id_set.update(_ensure_int_list(blk.get("attackerInstanceIds", [])))
                attacker_id_set.update(_ensure_int_list(blk.get("selectedAttackerInstanceIds", [])))

        # A selected blocker at maxAttackers lists no attackerInstanceIds
        # (2026-10-19 gsid 224: Rabbit 484 kept on 468 after a rejected
        # declaration), so remember what this combat's requests listed for
        # each blocker: the declaration may move or withdraw that block.
        memory = getattr(game_state, "_blocker_options", None)
        if not isinstance(memory, dict):
            memory = game_state._blocker_options = {}
        if memory.get("turn") != game_state.turn_info.turn_number:
            memory.clear()
            memory["turn"] = game_state.turn_info.turn_number
        remembered = memory.setdefault("options", {})
        selected_blockers = []
        for blk in legal_blockers:
            if not isinstance(blk, dict):
                continue
            blocker_id = _coerce_int(blk.get("blockerInstanceId", blk.get("instanceId", 0)), 0)
            listed = _ensure_int_list(blk.get("attackerInstanceIds", []))
            if listed:
                remembered[blocker_id] = listed
            if blk.get("selectedAttackerInstanceIds"):
                selected_blockers.append(blocker_id)

        # blockers[].attackerInstanceIds lists only attackers some blocker CAN
        # block. An unblockable attacker (a flyer vs. no reach) is absent, yet
        # still deals damage: 2026-10-04 23:32 this handler cleared Mechtitan's
        # log attackState, the solver saw 9 of 27 damage and "not blocking"
        # lost at 25 life. Keep the attacking player's log-flagged attackers
        # (flags reset each turn); only the defender's creatures are stale.
        attacking_seat = game_state.turn_info.active_player
        for obj in game_state.game_objects.values():
            if not obj.is_attacking or obj.instance_id in attacker_id_set:
                continue
            controller = obj.controller_seat_id or obj.owner_seat_id
            if attacking_seat and controller == attacking_seat:
                attacker_id_set.add(obj.instance_id)
            else:
                obj.is_attacking = False

        attacker_names, attacker_ids = [], []
        for atk_id in sorted(attacker_id_set):
            atk_obj = game_state.game_objects.get(atk_id)
            if atk_obj:
                attacker_names.append(game_state._resolve_card_name(atk_obj.grp_id))
                attacker_ids.append(atk_id)
                # Flag on the object so snapshots/combat analysis see the
                # attacker even if the attackState annotation was missed.
                atk_obj.is_attacking = True
        logger.info(
            f"Captured Decision: Declare Blockers ({len(blocker_names)} legal, {len(attacker_ids)} attackers)"
        )
        game_state.pending_decision = "Declare Blockers"
        game_state.decision_timestamp = _time.time()
        game_state.legal_actions = [f"Block with: {name}" for name in blocker_names] + [
            "Done (confirm blockers)"
        ]
        game_state.legal_actions_raw = legal_blockers
        game_state.decision_context = {
            "type": "declare_blockers",
            "legal_blockers": blocker_names,
            "legal_blocker_ids": blocker_ids,
            "raw_blockers": legal_blockers,
            "attacker_ids": attacker_ids,
            "attackers": attacker_names,
            # combat_solver.blocker_options: earlier options of selected blockers
            "blocker_options": {
                blocker_id: [i for i in remembered[blocker_id] if i in attacker_id_set]
                for blocker_id in selected_blockers
                if blocker_id in remembered
            },
        }
        return False

    elif msg_type == "GREMessageType_AssignDamageReq":
        _set_simple_decision(
            game_state, "Assign Damage", "assign_damage", dict(msg.get("assignDamageReq", {}))
        )
        return False

    elif msg_type == "GREMessageType_OrderCombatDamageReq":
        req = msg.get("orderCombatDamageReq", msg.get("orderDamageReq", {}))
        _set_simple_decision(game_state, "Order Combat Damage", "order_combat_damage", dict(req))
        return False

    elif msg_type == "GREMessageType_PayCostsReq":
        return _handle_pay_costs(game_state, msg)

    elif msg_type == "GREMessageType_SearchReq":
        req = msg.get("searchReq", {})
        logger.info(f"Captured Decision: Search (zone {req.get('zoneId', 0)})")
        game_state.pending_decision = "Search Library"
        game_state.decision_timestamp = _time.time()
        game_state.decision_context = {"type": "search", "zone_id": req.get("zoneId", 0), "raw": dict(req)}
        if msg.get("_summarized"):
            # Player.log summarized this event (LogParser._summary_line): the
            # search is pending, its choices are only in the bridge.
            game_state.decision_context["summarized"] = True
        return False

    elif msg_type == "GREMessageType_DistributionReq":
        req = msg.get("distributionReq", {})
        fixed = req.get("maxAmount") if req.get("maxAmount") == req.get("minAmount", 0) else None
        total = req.get("amount", req.get("total", req.get("max", fixed or 0)))
        source_id = req.get("sourceId", 0)
        source_name = _decision_source_name(game_state, source_id)
        logger.info(f"Captured Decision: Distribute {total} (source: {source_name})")
        game_state.pending_decision = "Distribute"
        game_state.decision_timestamp = _time.time()
        game_state.decision_context = {
            "type": "distribution",
            "source_card": source_name,
            "source_id": source_id,
            "total": total,
            "raw": dict(req),
        }
        return False

    elif msg_type == "GREMessageType_NumericInputReq":
        req = msg.get("numericInputReq", {})
        source_id = req.get("sourceId", 0)
        source_name = _decision_source_name(game_state, source_id)
        logger.info(
            f"Captured Decision: Numeric Input for {source_name} ({req.get('min', 0)}-{req.get('max', 0)})"
        )
        game_state.pending_decision = "Choose Number"
        game_state.decision_timestamp = _time.time()
        game_state.decision_context = {
            "type": "numeric_input",
            "source_card": source_name,
            "source_id": source_id,
            "min": req.get("min", 0),
            "max": req.get("max", 0),
        }
        return False

    elif msg_type == "GREMessageType_ChooseStartingPlayerReq":
        _set_simple_decision(game_state, "Choose Play/Draw", "choose_starting_player")
        return False

    elif msg_type == "GREMessageType_SelectReplacementReq":
        _set_simple_decision(
            game_state, "Select Replacement", "select_replacement", dict(msg.get("selectReplacementReq", {}))
        )
        return False

    elif msg_type == "GREMessageType_SelectNGroupReq":
        req = dict(msg.get("selectNGroupReq", {}))
        source_id = _coerce_int(req.get("sourceId", 0), 0)
        prompt = msg.get("prompt") if isinstance(msg.get("prompt"), dict) else None
        source_ctx = _resolve_request_source_context(game_state, source_id)
        if not source_ctx.get("source_card") and prompt:
            for param in prompt.get("parameters") or []:
                if isinstance(param, dict) and str(param.get("parameterName") or "") == "CardId":
                    card_id = _coerce_int(param.get("numberValue", 0), 0)
                    if card_id > 0:
                        fallback_ctx = _resolve_request_source_context(game_state, card_id)
                        if fallback_ctx:
                            source_ctx = {**fallback_ctx, **source_ctx}
                            if not source_ctx.get("source_card") and fallback_ctx.get("source_card"):
                                source_ctx["source_card"] = fallback_ctx["source_card"]
                            if not source_ctx.get("source_oracle_text") and fallback_ctx.get(
                                "source_oracle_text"
                            ):
                                source_ctx["source_oracle_text"] = fallback_ctx["source_oracle_text"]
                        break

        piles: list[dict[str, Any]] = []
        for idx, raw_group in enumerate(req.get("groups") or []):
            if not isinstance(raw_group, dict):
                continue
            gid = _coerce_int(raw_group.get("groupId", 0), 0)
            ids = [_coerce_int(i, 0) for i in (raw_group.get("ids") or []) if _coerce_int(i, 0) > 0]
            is_facedown = bool(raw_group.get("isFacedown"))
            names: list[str] = []
            for iid in ids:
                obj = game_state.game_objects.get(iid)
                name = game_state._resolve_object_display_name(obj) if obj is not None else ""
                if name and not name.startswith("Card #") and not name.startswith("Unknown"):
                    names.append(name)
            if not ids:
                pile_label = f"Pile {idx + 1} (empty — 0 cards)"
            elif is_facedown and not names:
                noun = "card" if len(ids) == 1 else "cards"
                pile_label = f"Pile {idx + 1} ({len(ids)} face-down {noun})"
            else:
                counts: dict[str, int] = {}
                for name in names:
                    counts[name] = counts.get(name, 0) + 1
                unknown_count = len(ids) - len(names)
                if unknown_count > 0:
                    key = "face-down card" if is_facedown else "unknown card"
                    counts[key] = counts.get(key, 0) + unknown_count
                summary = ", ".join(f"{n}x {k}" if n > 1 else k for k, n in counts.items())
                noun = "card" if len(ids) == 1 else "cards"
                pile_label = f"Pile {idx + 1} ({len(ids)} {noun}): {summary}"
            piles.append(
                {
                    "group_id": gid,
                    "ids": ids,
                    "is_facedown": is_facedown,
                    "names": names,
                    "label": pile_label,
                }
            )

        raw_min = req.get("minSel")
        raw_max = req.get("maxSel")
        if raw_min is None and raw_max is None:
            min_sel, max_sel = 1, 1
        elif raw_min is None:
            min_sel, max_sel = 0, max(_coerce_int(raw_max, 1), 1)
        elif raw_max is None:
            min_sel = max(_coerce_int(raw_min, 0), 0)
            max_sel = max(min_sel, 1)
        else:
            min_sel = max(_coerce_int(raw_min, 0), 0)
            max_sel = max(_coerce_int(raw_max, min_sel), min_sel)

        prompt_rendered = ""
        if prompt:
            try:
                from arenamcp import arena_prompts

                prompt_rendered = arena_prompts.prompt_text(
                    prompt,
                    lambda iid: _decision_source_name(game_state, iid),
                )
            except Exception:
                prompt_rendered = ""

        source_card = str(source_ctx.get("source_card") or "")
        label = f"Choose a Pile ({source_card})" if source_card else "Select from Group"
        logger.info(f"Captured Decision: {label}")
        game_state.pending_decision = label
        game_state.decision_seat_id = game_state.local_seat_id
        game_state.decision_timestamp = _time.time()
        ctx: dict[str, Any] = {
            "type": "select_n_group",
            "source_id": source_id,
            "source_card": source_card,
            "min_select": min_sel,
            "max_select": max_sel,
            "piles": piles,
            "raw": req,
            **source_ctx,
        }
        if prompt:
            ctx["prompt"] = prompt
        if prompt_rendered:
            ctx["prompt_text"] = prompt_rendered
        game_state.decision_context = ctx
        return False

    elif msg_type == "GREMessageType_SelectFromGroupsReq":
        _set_simple_decision(
            game_state, "Select from Groups", "select_from_groups", dict(msg.get("selectFromGroupsReq", {}))
        )
        return False

    elif msg_type == "GREMessageType_SearchFromGroupsReq":
        _set_simple_decision(
            game_state, "Search from Groups", "search_from_groups", dict(msg.get("searchFromGroupsReq", {}))
        )
        return False

    elif msg_type == "GREMessageType_CastingTimeOptionsReq":
        req = dict(msg.get("castingTimeOptionsReq", {}))
        source_id = _coerce_int(req.get("sourceId", 0), 0)
        if not source_id:
            # The request names the spell only per option (affectedId; it is
            # on the stack while being cast). Source 0 is never on the stack,
            # so the auto-clear dropped the modes after 5 s (2026-10-19
            # 11:14:30, Iroh's Demonstration) and the menu fell back to a
            # generic "alternative cost" choice (#73).
            source_id = next(
                (
                    _coerce_int(option.get("affectedId", 0), 0)
                    for option in req.get("castingTimeOptionReq") or []
                    if isinstance(option, dict) and option.get("affectedId")
                ),
                0,
            )
        source_ctx = _resolve_request_source_context(game_state, source_id)
        source_card = source_ctx.get("source_card") or ""
        label = f"Choose Casting Option ({source_card})" if source_card else "Choose Casting Option"
        game_state.pending_decision = label
        game_state.decision_seat_id = game_state.local_seat_id
        game_state.decision_timestamp = _time.time()
        game_state.decision_context = {
            "type": "casting_time_options",
            "source_id": source_id,
            "source_card": source_card,
            "raw": req,
            **source_ctx,
        }
        return False

    elif msg_type == "GREMessageType_SelectCountersReq":
        _set_simple_decision(
            game_state, "Select Counters", "select_counters", dict(msg.get("selectCountersReq", {}))
        )
        return False

    elif msg_type == "GREMessageType_RevealHandReq":
        req = msg.get("revealHandReq", {})
        logger.info(f"Hand reveal for seats: {req.get('systemSeatIds', [])}")
        return False

    elif msg_type == "GREMessageType_OrderReq":
        _set_simple_decision(game_state, "Order Triggers", "order_triggers", dict(msg.get("orderReq", {})))
        return False

    elif msg_type == "GREMessageType_GatherReq":
        _set_simple_decision(game_state, "Gather", "gather", dict(msg.get("gatherReq", {})))
        return False

    elif msg_type == "GREMessageType_OptionalActionMessage":
        opt = msg.get("optionalActionMessage") or {}
        prompt = msg.get("prompt") or opt.get("prompt") or {}
        prompt_text = str(prompt.get("text", "")) if isinstance(prompt, dict) else str(prompt)
        prompt_id = _coerce_int(prompt.get("promptId", 0), 0) if isinstance(prompt, dict) else 0
        source_id = _coerce_int(opt.get("sourceId", msg.get("sourceId", 0)), 0)
        source_ctx = _resolve_request_source_context(game_state, source_id)
        if not prompt_text and isinstance(prompt, dict):
            from arenamcp import arena_prompts

            prompt_text = arena_prompts.prompt_text(
                prompt,
                lambda iid: (
                    _decision_source_name(game_state, iid) if game_state.game_objects.get(iid) else ""
                ),
            )
        recipient_ids = _ensure_int_list(opt.get("recipientIds", []))
        action_types = _coerce_str_list(opt.get("optionalActionTypes", []))
        recipients = [game_state.game_objects.get(instance_id) for instance_id in recipient_ids]
        commander_return = bool(
            prompt_id == 144
            and "CardMechanicType_ZoneTransfer" in action_types
            and game_state.local_seat_id
            and recipients
            and all(
                card is not None
                and card.owner_seat_id == game_state.local_seat_id
                and card.object_kind.value != "GameObjectType_Token"
                for card in recipients
            )
        )
        recipient_names = [game_state._resolve_card_name(card.grp_id) for card in recipients if card]
        # The prompt's CardId parameters name the card asking (2026-10-11:
        # Witch-Blessed Meadow's "pay 3 life?" arrived with only a numeric
        # source id, and the tactical coach judged it as a free Shrine at 5 life).
        prompt_cards = _optional_prompt_cards(game_state, prompt, source_id=source_id)
        if commander_return:
            prompt_text = f"Return {', '.join(recipient_names)} to the command zone?"
        elif not prompt_text and prompt_cards:
            prompt_text = "Optional effect of " + ", ".join(
                card["name"] for card in prompt_cards if card.get("name")
            )
        logger.info(f"Captured Decision: Optional Action ({prompt_text[:60]})")
        game_state.pending_decision = "Optional Action"
        game_state.decision_seat_id = game_state.local_seat_id
        game_state.decision_timestamp = _time.time()
        game_state.decision_context = {
            "type": "optional_action",
            "prompt": prompt_text,
            "prompt_id": prompt_id,
            "prompt_source_id": source_id,
            "recipient_ids": recipient_ids,
            "recipient_names": recipient_names,
            "optional_action_types": action_types,
            "prompt_cards": prompt_cards,
            "commander_return": commander_return,
            **source_ctx,
            "raw": {k: v for k, v in msg.items() if k != "type"},
        }
        return False

    return False  # Unhandled message type


def _format_player_option_label(game_state: "GameState", seat_id: int) -> str:
    """Format a live player seat as a readable SelectN option label, or '' if unknown."""
    player = (game_state.players or {}).get(seat_id)
    if player is None:
        return ""
    details: list[str] = []
    life = getattr(player, "life_total", None)
    if isinstance(life, int):
        details.append(f"{life} life")
    counters = getattr(player, "counters", None) or {}
    for counter_type, count in sorted(counters.items()):
        if isinstance(count, int) and count > 0:
            suffix = "" if count == 1 else "s"
            details.append(f"{count} {counter_type} counter{suffix}")
    if seat_id == game_state.local_seat_id:
        return f"You (seat {seat_id}, {', '.join(details)})" if details else f"You (seat {seat_id})"
    opp_name = str(getattr(game_state, "opponent_name", "") or "").strip()
    if opp_name:
        return f"Opponent {opp_name} ({', '.join(details)})" if details else f"Opponent {opp_name}"
    return f"Opponent (seat {seat_id}, {', '.join(details)})" if details else f"Opponent (seat {seat_id})"


def _handle_select_n_req(game_state: "GameState", msg: dict) -> bool:
    """Handle SelectNReq messages (scry, discard, choose creature, etc.)."""
    import time as _time

    req = msg.get("selectNReq", {})
    context_data = req.get("context", {})
    if any(key in req for key in ("count", "minCount", "maxCount")):
        num_to_select = _coerce_int(req.get("count", 1), 1)
        min_select = _coerce_int(req.get("minCount", num_to_select), num_to_select)
        max_select = _coerce_int(req.get("maxCount", num_to_select), num_to_select)
    else:
        # Arena's SelectNReq names them minSel/maxSel and omits zeros (protobuf
        # JSON): Herald's Horn's look at a Plains (2026-10-20 13:52:02) had
        # neither and read as "pick 1 of 1", so the model picked the Plains.
        min_select = _coerce_int(req.get("minSel", 0), 0)
        max_select = _coerce_int(req.get("maxSel", 0), 0)
        num_to_select = max_select
    option_ids = _ensure_int_list(req.get("ids", []))

    context_str = str(context_data).lower()
    prior_prompt = ""
    if (
        game_state.pending_decision
        and game_state.decision_context
        and game_state.decision_context.get("type") == "prompt"
    ):
        prior_prompt = game_state.decision_context.get("text", "").lower()
        context_str = f"{context_str} {prior_prompt}"

    # Determine selection type
    _type_map = [
        ("discard", "discard", "Discard"),
        ("sacrifice", "sacrifice", "Sacrifice"),
        ("exile", "exile", "Exile"),
        ("destroy", "destroy", "Destroy"),
        ("return", "return", "Return"),
        ("scry", "scry", "Scry"),
        ("surveil", "surveil", "Surveil"),
        ("mill", "mill", "Mill"),
        ("explore", "explore", "Explore"),
        ("creature", "choose_creature", "Choose Creature"),
        ("land", "choose_land", "Choose Land"),
        ("enchantment", "choose_enchantment", "Choose Enchantment"),
        ("artifact", "choose_artifact", "Choose Artifact"),
        ("permanent", "choose_permanent", "Choose Permanent"),
        ("choose", "choose", "Choose"),
    ]
    selection_type = "select_n"
    decision_text = "Select Items"
    for keyword, sel_type, dec_text in _type_map:
        if keyword in context_str:
            selection_type = sel_type
            decision_text = dec_text
            break
    else:
        if prior_prompt:
            decision_text = game_state.decision_context.get("text", "Select Items")

    # Arena's words and the card asking (ledger #79, 2026-10-19 11:35:23:
    # Unscrupulous Agent's SelectNReq carried prompt 1117 "Exile a card." and
    # sourceId 353; both were dropped and the choice read as a cast).
    prompt_info = _select_n_prompt_info(game_state, msg, req, option_ids)
    if prompt_info.get("hand_loss") in ("discard", "exile"):
        selection_type = prompt_info["hand_loss"]
        decision_text = selection_type.capitalize()

    # A SelectNReq replaces the priority window: its Play/Cast/Pass menu is
    # gone until Arena sends the next ActionsAvailableReq. Keeping it let the
    # tactical coaching re-plan "Play Land: Swamp" three times against Room of
    # Refuge's colour choice (live 2026-10-07 18:39).
    if game_state.legal_actions or game_state.legal_actions_raw:
        logger.info(
            "Clearing stale legal actions for Select N (%d summarized, %d raw)",
            len(game_state.legal_actions),
            len(game_state.legal_actions_raw),
        )
        game_state.legal_actions = []
        game_state.legal_actions_raw = []

    # "As it enters, choose a color": a static colour list with no ids
    # (color_choice.py). The options are colour ids, never card ids.
    id_type = req.get("idType") or ""
    color_ids = color_selection_ids(
        list_type=req.get("listType"),
        static_list=req.get("staticList"),
        context=req.get("context"),
        ids=option_ids,
    )
    if color_ids is not None:
        selection_type = "choose_color"
        decision_text = "Choose a Color"
        option_ids = color_ids
        id_type = "Color"

    land_ids = basic_land_ids({"request_payload": req})
    if land_ids is not None:
        selection_type = "choose_basic_land_type"
        decision_text = "Choose a Basic Land Type"
        option_ids = land_ids
        id_type = "BasicLandType"

    # An effect's alternatives named by prompt id, not cards (Perforating
    # Artist: sacrifice / discard / lose 3 life) — decisions.prompt_choice_ids.
    prompt_choices: list[dict[str, Any]] = []
    prompt_source: dict[str, Any] = {}
    if color_ids is None and "promptparameterindex" in str(id_type).lower().replace("_", ""):
        from arenamcp.arena_prompts import prompt_choice_ids
        from arenamcp.arena_prompts import prompt_id_text as prompt_text

        pairing = prompt_choice_ids(req)
        for oid in option_ids:
            pid = pairing.get(oid, 0)
            prompt_choices.append({"id": oid, "prompt_id": pid, "text": prompt_text(pid) if pid else ""})
        prompt_source_id = _coerce_int(req.get("sourceId", 0), 0)
        if prompt_source_id:
            # Not "source_id": that key arms the stack-based auto-clear, and
            # the asking permanent is on the battlefield.
            prompt_source = {
                **_resolve_request_source_context(game_state, prompt_source_id),
                "prompt_source_id": prompt_source_id,
            }

    # Zone choices (e.g. Finale of Devastation: "Search your library and/or graveyard"):
    # option IDs are ZoneInfo zoneIds, never card instance/grp IDs.
    zone_choices: list[dict[str, Any]] = []
    if color_ids is None and land_ids is None and not prompt_choices:
        from arenamcp.arena_prompts import format_zone_label, is_zone_id_type

        if is_zone_id_type(id_type):
            selection_type = "choose_zone"
            decision_text = "Select Zones" if max_select > 1 else "Select Zone"
            for oid in option_ids:
                zone = game_state.zones.get(oid)
                zone_type_name = zone.zone_type.name if zone is not None else ""
                owner_seat = zone.owner_seat_id if zone is not None else None
                label = (
                    format_zone_label(zone.zone_type, owner_seat, game_state.local_seat_id)
                    if zone is not None
                    else ""
                )
                zone_choices.append(
                    {
                        "id": oid,
                        "zone_type": zone_type_name,
                        "owner_seat_id": owner_seat,
                        "label": label,
                    }
                )

    # "Choose a creature type" (Herald's Horn): SubType enum values, never cards (ledger #186).
    from arenamcp.creature_type_choice import subtype_names, subtype_selection_ids

    subtype_ids = subtype_selection_ids(
        list_type=req.get("listType"), static_list=req.get("staticList"), ids=option_ids
    )
    # Resolve option IDs to card names (handles both game objects and direct grp_ids from library searches)
    option_cards: list[str] = [option["name"] for option in color_options(color_ids or [])]
    option_cards += [option["name"] for option in basic_land_options(land_ids or [])]
    option_cards += [choice["text"] or f"Choice #{choice['id']}" for choice in prompt_choices]
    option_cards += [choice["label"] or f"Zone #{choice['id']}" for choice in zone_choices]
    if subtype_ids:
        names = subtype_names()
        option_cards += [names.get(subtype) or f"Creature type #{subtype}" for subtype in subtype_ids]
    is_instance_id = str(id_type).lower().replace("_", "") in {"instanceid", "idtypeinstanceid"}
    for oid in (
        option_ids[:20]
        if color_ids is None
        and land_ids is None
        and not prompt_choices
        and not zone_choices
        and not subtype_ids
        else []
    ):
        grp_id = 0
        obj = game_state.game_objects.get(oid)
        if obj and obj.grp_id:
            grp_id = obj.grp_id
        elif obj is None and is_instance_id:
            player_label = _format_player_option_label(game_state, oid)
            if player_label:
                option_cards.append(player_label)
                continue
            grp_id = oid
        else:
            grp_id = oid

        if grp_id:
            try:
                from arenamcp import card_lookup

                # Trigger instances carry ability grpIds, whose numeric
                # namespace can collide with unrelated printed cards.
                if obj and getattr(obj.object_kind, "name", "") == "ABILITY":
                    info = card_lookup.enrich_ability(grp_id)
                    option_cards.append((info or {}).get("name") or f"Ability (ID: {grp_id})")
                    continue
                info = card_lookup.get_card_info(grp_id)
                name = info.get("name") if info else None
                if name and not name.startswith("Card#"):
                    option_cards.append(name)
                else:
                    resolved_name = game_state._resolve_card_name(grp_id)
                    option_cards.append(resolved_name if resolved_name else f"Card#{grp_id}")
            except Exception:
                if obj and getattr(obj.object_kind, "name", "") == "ABILITY":
                    option_cards.append(f"Ability (ID: {grp_id})")
                else:
                    option_cards.append(f"Card#{grp_id}")

    logger.info(
        f"Captured Decision: {decision_text} ({num_to_select} items, type={selection_type}, options={option_cards[:20] or option_ids[:5]})"
    )
    game_state.pending_decision = decision_text
    game_state.decision_timestamp = _time.time()
    game_state.decision_context = {
        "type": selection_type,
        "count": num_to_select,
        "min": min_select,
        "max": max_select,
        "context_raw": context_data,
        "prior_prompt": prior_prompt or None,
        "option_cards": option_cards or None,
        # Preserve raw option IDs and the request's IdType so the
        # tactical coaching GRE bridge path knows whether to submit instance
        # IDs (e.g. milled-card pick from a library reveal) or grp IDs
        # (e.g. printing-based choice).
        "option_ids": option_ids,
        # Static CardNames has no ids; these are the revealed hand's game
        # objects, useful candidates whose names must be submitted as TitleId.
        "unfiltered_ids": _ensure_int_list(req.get("unfilteredIds", [])),
        "id_type": id_type,
        "list_type": req.get("listType") or "",
        "static_list": req.get("staticList") or "",
        "allow_cancel": msg.get("allowCancel") or "",
        **prompt_info,
    }
    if prompt_choices:
        game_state.decision_context["prompt_choices"] = prompt_choices
        game_state.decision_context.update(prompt_source)
    if zone_choices:
        game_state.decision_context["zone_choices"] = zone_choices
    return False


def _select_n_prompt_info(
    game_state: "GameState", msg: dict, req: dict, option_ids: list[int]
) -> dict[str, Any]:
    """Prompt id and text, request id, the card asking and whether the pick is a hand loss.

    ``hand_loss`` is "discard" / "exile" / "bottom" when every option is one of
    our hand cards and Arena's prompt says so ("Exile a card.", "Discard a
    card.", "... on the bottom of your library"). Never raises.
    """
    info: dict[str, Any] = {}
    try:
        from arenamcp.arena_prompts import prompt_id, prompt_text, request_prompt

        info["request_id"] = [_coerce_int(msg.get("gameStateId", 0), 0), _coerce_int(msg.get("msgId", 0), 0)]
        prompt = request_prompt(msg, req)
        if prompt is not None:

            def name_of(instance_id: int) -> str:
                obj = game_state.game_objects.get(instance_id)
                return game_state._resolve_card_name(obj.grp_id) if obj is not None and obj.grp_id else ""

            info["prompt_id"] = prompt_id(prompt)
            text = prompt_text(prompt, name_of)
            if text:
                info["prompt_text"] = text
            # The card asking (Herald's Horn's creature-type choice: CardId 561, ledger #186).
            card_ids = [
                _coerce_int(param.get("numberValue", 0), 0)
                for param in prompt.get("parameters") or []
                if isinstance(param, dict) and param.get("parameterName") == "CardId"
            ]
            if any(card_ids):
                info["prompt_card_ids"] = [card_id for card_id in card_ids if card_id]
        source_id = _coerce_int(req.get("sourceId", 0), 0)
        if source_id:
            # Not "source_id": that key arms the stack-based auto-clear, and the
            # asking card (the Agent) is on the battlefield, not the stack.
            info.update(_resolve_request_source_context(game_state, source_id))
            info["prompt_source_id"] = source_id
        text = info.get("prompt_text") or ""
        from arenamcp.arena_prompts import LOSS_PROMPT_PATTERNS as _LOSS_PROMPT
        from arenamcp.arena_prompts import is_zone_id_type

        hand_ids = {obj.instance_id for obj in game_state.hand}
        if (
            text
            and option_ids
            and not is_zone_id_type(req.get("idType"))
            and all(i in hand_ids for i in option_ids)
        ):
            info["hand_loss"] = next((kind for kind, pattern in _LOSS_PROMPT if pattern.search(text)), None)
    except Exception as error:  # enrichment only: the decision itself must still be captured
        logger.debug(f"SelectN prompt enrichment failed: {error}")
    return {key: value for key, value in info.items() if value not in (None, "")}


_MANA_COLOR_SYMBOL = {
    "ManaColor_White": "W",
    "ManaColor_Blue": "U",
    "ManaColor_Black": "B",
    "ManaColor_Red": "R",
    "ManaColor_Green": "G",
    "ManaColor_Colorless": "C",
}


def _braced_mana_cost(mana_cost_entries: list[dict]) -> str:
    """Render a GRE structured ``manaCost`` array as a Scryfall-style cost.

    ``[{color: [Green], count: 1}, {count: 4}]`` becomes ``"{4}{G}"`` so it
    can be fed to ``RulesEngine._can_afford``. Returns "" when the action
    carries no mana cost at all (tap/sacrifice-only abilities), which callers
    must treat as free rather than unaffordable.
    """
    generic = 0
    colored: list[str] = []
    for entry in mana_cost_entries:
        colors = _coerce_str_list(entry.get("color", []))
        count = _coerce_int(entry.get("count", 1), 1)
        if count <= 0:
            continue
        symbols = [_MANA_COLOR_SYMBOL[c] for c in colors if c in _MANA_COLOR_SYMBOL]
        if not symbols:
            # Generic, ManaColor_Any, or an unmapped colour — payable by
            # anything, so it only contributes to the generic portion.
            generic += count
            continue
        if len(symbols) == 1:
            colored.extend([f"{{{symbols[0]}}}"] * count)
        else:
            colored.extend([f"{{{'/'.join(symbols)}}}"] * count)
    parts = ([f"{{{generic}}}"] if generic else []) + colored
    return "".join(parts)


def _build_rules_engine_snapshot(game_state: "GameState") -> dict:
    """Build the minimal snapshot dict shape RulesEngine mana helpers expect."""
    from arenamcp import card_lookup

    battlefield = []
    for obj in game_state.battlefield:
        entry = {
            "owner_seat_id": obj.owner_seat_id,
            "is_tapped": obj.is_tapped,
            "turn_entered_battlefield": obj.turn_entered_battlefield,
            "name": "",
            "type_line": "",
            "oracle_text": "",
        }
        if obj.grp_id:
            try:
                info = card_lookup.get_card_info(obj.grp_id)
                entry["name"] = info.get("name", "") or ""
                entry["type_line"] = info.get("type_line", "") or ""
                entry["oracle_text"] = info.get("oracle_text", "") or ""
            except Exception:
                pass
        battlefield.append(entry)
    local_player = game_state.players.get(game_state.local_seat_id)
    floating = dict(local_player.mana_pool) if local_player and local_player.mana_pool else {}
    return {
        "battlefield": battlefield,
        "turn": {"turn_number": game_state.turn_info.turn_number},
        "floating_mana": floating,
    }


def _handle_actions_available(game_state: "GameState", msg: dict) -> bool:
    """Handle ActionsAvailableReq messages. Returns True if snapshot_dirty."""
    import time as _time

    req = msg.get("actionsAvailableReq", {})
    raw_actions = _ensure_dict_list(req.get("actions", []))

    # A land play is legal only in our main phase with an empty stack, so any
    # stack entry left at this point is a ghost (a spell that resolved in the
    # same log batch, 2026-10-06 13:52:06). Coaching and play-safety checks
    # must not answer it.
    if any(str(action.get("actionType", "")).startswith("ActionType_Play") for action in raw_actions):
        if game_state.stack:
            logger.info("Land play on offer: the stack is empty; dropping stale stack entries")
            game_state._clear_stale_stack(force=True)

    # ── Phase 1: Enrich raw actions with AutoTap + ability metadata ──
    enriched_actions = []
    for action in raw_actions:
        enriched = copy.deepcopy(action)
        # Extract AutoTap castability — the game engine's own mana solver
        autotap = action.get("autoTapSolution")
        if isinstance(autotap, dict):
            enriched["_castable"] = True
            # Parse tap actions if present
            tap_actions = _ensure_dict_list(autotap.get("autoTapActions", []))
            if tap_actions:
                enriched["_autotap_lands"] = [
                    {"instanceId": ta.get("instanceId"), "mana": ta.get("manaProduced", "")}
                    for ta in tap_actions
                ]
        elif action.get("actionType") in ("ActionType_Cast", "ActionType_Activate"):
            # No autotap solution but it's a spell/ability — may need manual mana
            enriched["_castable"] = action.get("assumeCanBePaidFor", False)

        # Extract ability metadata
        if action.get("abilityGrpId"):
            enriched["_ability_grp_id"] = action["abilityGrpId"]
        if action.get("sourceId"):
            enriched["_source_id"] = action["sourceId"]
        if action.get("alternativeGrpId"):
            enriched["_alternative_grp_id"] = action["alternativeGrpId"]

        # Mana cost structured extraction
        mana_cost = _ensure_dict_list(action.get("manaCost", []))
        if mana_cost:
            _MANA_ABBREV = {
                "ManaColor_White": "W",
                "ManaColor_Blue": "U",
                "ManaColor_Black": "B",
                "ManaColor_Red": "R",
                "ManaColor_Green": "G",
                "ManaColor_Colorless": "C",
                "ManaColor_Any": "X",
            }
            cost_parts = []
            for mc in mana_cost:
                colors = _coerce_str_list(mc.get("color", []))
                count = _coerce_int(mc.get("count", 1), 1)
                if colors:
                    symbols = [_MANA_ABBREV.get(c, c) for c in colors]
                    cost_parts.append(f"{count}{''.join(symbols)}")
                else:
                    cost_parts.append(str(count))
            enriched["_mana_cost_str"] = "".join(cost_parts)

        enriched_actions.append(enriched)

    game_state.legal_actions_raw = enriched_actions

    legal_list = []
    rules_mana_pool = None
    off_hand_pool = None  # with mana that "can't be spent to cast spells from your hand"
    hand_ids = None
    from arenamcp.mana import SPELL_CAST_TYPES, face_payment

    for action_idx, action in enumerate(raw_actions):
        atype = action.get("actionType", "")
        if atype == "ActionType_Pass":
            legal_list.append("Pass")
        elif atype == "ActionType_Play":
            name = "Land"
            if action.get("grpId"):
                try:
                    from arenamcp import card_lookup

                    info = card_lookup.get_card_info(action["grpId"])
                    name = info.get("name", "Land")
                except Exception:
                    pass
            legal_list.append(f"Play Land: {name}")
        elif atype.removeprefix("ActionType_") in SPELL_CAST_TYPES:
            name = "Spell"
            info = {}
            if action.get("grpId"):
                try:
                    from arenamcp import card_lookup

                    info = card_lookup.get_card_info(action["grpId"])
                    name = info.get("name", "Spell")
                except Exception:
                    pass
            # Include castability from AutoTap or manaPaymentOptions provided by the GRE
            has_autotap = bool(
                (isinstance(action.get("autoTapSolution"), dict) and action.get("autoTapSolution"))
                or (isinstance(action.get("manaPaymentOptions"), list) and action.get("manaPaymentOptions"))
                or action.get("manaPaymentOptionsCount", 0) > 0
            )
            from arenamcp.coaching_hooks import live_request_info

            castable = has_autotap if atype == "ActionType_Cast" else face_payment(action) is True
            if not castable and not live_request_info(game_state).get("connected") and info.get("mana_cost"):
                try:
                    from arenamcp.rules_engine import RulesEngine

                    if hand_ids is None:
                        hand_ids = {obj.instance_id for obj in game_state.hand}
                    if action.get("instanceId") in hand_ids or not action.get("instanceId"):
                        if rules_mana_pool is None:
                            rules_mana_pool = RulesEngine._get_mana_pool(
                                _build_rules_engine_snapshot(game_state),
                                game_state.local_seat_id,
                            )
                        pool = rules_mana_pool
                    else:  # cast from exile (a prepared copy), a graveyard or the command zone
                        if off_hand_pool is None:
                            off_hand_pool = RulesEngine._get_mana_pool(
                                _build_rules_engine_snapshot(game_state),
                                game_state.local_seat_id,
                                from_hand=False,
                            )
                        pool = off_hand_pool
                    if RulesEngine._can_afford(info.get("mana_cost", ""), pool):
                        castable = True
                except Exception:
                    logger.debug("RulesEngine affordability fallback failed", exc_info=True)

            suffix = " [OK]" if castable else ""
            via = ""
            if action.get("alternativeGrpId"):
                # Ledger #156 (match be1a945f): the Sneak cast in our declare-blockers step read
                # as a plain "Cast Leonardo, Big Brother"; its alternative cost is named.
                try:
                    from arenamcp.arena_prompts import alternative_cost_kind as _alternative_cost_kind

                    kind = _alternative_cost_kind(action)
                    # A [tag]: the "Cast X" name parsers strip it as decoration.
                    via = f" [{kind.upper()}]" if kind else ""
                    enriched_actions[action_idx]["_alternative"] = kind
                except Exception:
                    logger.debug("alternative cost lookup failed", exc_info=True)
            legal_list.append(f"Cast {name}{via}{suffix}")
        elif atype == "ActionType_Activate":
            name = ""
            if action.get("grpId"):
                try:
                    from arenamcp import card_lookup

                    info = card_lookup.get_card_info(action["grpId"])
                    name = info.get("name", "")
                except Exception:
                    pass
            payable = bool(
                (isinstance(action.get("autoTapSolution"), dict) and action.get("autoTapSolution"))
                or (isinstance(action.get("manaPaymentOptions"), list) and action.get("manaPaymentOptions"))
                or action.get("manaPaymentOptionsCount", 0) > 0
            )
            # The GRE offers an activation whenever the ability is legal to
            # announce — it does not promise the cost is payable, and aborting
            # a half-paid activation is a real tempo loss. When it hands us no
            # payment solution, verify the ability's own mana cost ourselves.
            # An ability with no mana cost (tap/sacrifice only, e.g. cracking a
            # fetch land) stays unflagged: it is free, not unaffordable.
            suffix = " [OK]" if payable else ""
            if not payable:
                ability_cost = _braced_mana_cost(_ensure_dict_list(action.get("manaCost", [])))
                if ability_cost:
                    try:
                        from arenamcp.rules_engine import RulesEngine

                        if rules_mana_pool is None:
                            rules_mana_pool = RulesEngine._get_mana_pool(
                                _build_rules_engine_snapshot(game_state),
                                game_state.local_seat_id,
                            )
                        if RulesEngine._can_afford(ability_cost, rules_mana_pool):
                            suffix = " [OK]"
                        else:
                            suffix = f" [NEED:{ability_cost}]"
                            enriched_actions[action_idx]["_unaffordable"] = True
                    except Exception:
                        logger.debug("Ability affordability check failed", exc_info=True)
            if name:
                legal_list.append(f"Activate Ability: {name}{suffix}")
            else:
                legal_list.append(f"Activate Ability{suffix}")
        else:
            legal_list.append(f"Action: {atype.replace('ActionType_', '')}")

    if legal_list:
        game_state.legal_actions = legal_list
        logger.info(f"Captured {len(legal_list)} legal actions from GRE: {legal_list}")

    if raw_actions:
        if game_state.local_seat_id is not None:
            game_state.decision_seat_id = game_state.local_seat_id
        action_types = {a.get("actionType", "") for a in raw_actions}
        if action_types == {"ActionType_Pass"}:
            decision_label = "Priority (Pass Only)"
        elif "ActionType_Cast" in action_types or bool(action_types & LAND_PLAY_ACTION_TYPES):
            decision_label = "Priority"
        elif "ActionType_AttackWithGroup" in action_types or "ActionType_Attack" in action_types:
            decision_label = "Declare Attackers"
        elif "ActionType_BlockWithGroup" in action_types or "ActionType_Block" in action_types:
            decision_label = "Declare Blockers"
        else:
            decision_label = "Choose Action"
        game_state.pending_decision = decision_label
        game_state.decision_timestamp = _time.time()
        game_state.decision_context = {
            "type": "actions_available",
            "num_actions": len(raw_actions),
            "action_types": sorted(action_types),
        }
        return True
    return False


def _mana_count(option: dict) -> int:
    """Mana one ManaPaymentOption makes."""
    return sum(_coerce_int(mana.get("count", 1), 1) for mana in _ensure_dict_list(option.get("mana", [])))


def _handle_pay_costs(game_state: "GameState", msg: dict) -> bool:
    """Handle PayCostsReq messages."""
    import time as _time

    req = msg.get("payCostsReq", {})
    mana_cost = _ensure_dict_list(req.get("manaCost", []))
    source_id = 0
    for mc in mana_cost:
        oid = _coerce_int(mc.get("objectId", 0), 0)
        if oid:
            source_id = oid
            break
    source_obj = game_state.game_objects.get(source_id) if source_id else None
    # PayCosts for an activated ability names the *ability* object, whose
    # grp_id is an ability id — resolve through it to the parent permanent
    # rather than emitting "Pay costs for Card#136588" (#407, #483).
    source_name = game_state._resolve_object_display_name(source_obj) if source_obj else "Unknown"

    _MANA_ABBREV = {
        "ManaColor_White": "W",
        "ManaColor_Blue": "U",
        "ManaColor_Black": "B",
        "ManaColor_Red": "R",
        "ManaColor_Green": "G",
        "ManaColor_Colorless": "C",
        "ManaColor_Any": "Any",
        "ManaColor_Generic": "Generic",
    }
    mana_requirements = {
        "generic": 0,
        "W": 0,
        "U": 0,
        "B": 0,
        "R": 0,
        "G": 0,
        "C": 0,
        "Any": 0,
    }
    mana_parts = []
    for mc in mana_cost:
        colors = _coerce_str_list(mc.get("color", []))
        count = _coerce_int(mc.get("count", 1), 1)
        if colors:
            symbols = [_MANA_ABBREV.get(c, c) for c in colors]
            if all(symbol == "Generic" for symbol in symbols):
                mana_requirements["generic"] += count
            elif len(symbols) == 1 and symbols[0] in mana_requirements:
                mana_requirements[symbols[0]] += count
            mana_parts.append(f"{count}x{''.join(symbols)}")
        else:
            mana_requirements["generic"] += count
            mana_parts.append(f"{count}")
    mana_str = ", ".join(mana_parts) if mana_parts else "unknown"

    # ── Phase 1: Extract full AutoTap solution ──
    autotap_req = req.get("autoTapActionsReq", {})
    if not isinstance(autotap_req, dict):
        autotap_req = {}
    autotap_solutions = _ensure_dict_list(autotap_req.get("autoTapSolutions", []))
    has_autotap = bool(autotap_solutions)
    autotap_info = None
    if has_autotap:
        first_solution = autotap_solutions[0]
        tap_actions = _ensure_dict_list(first_solution.get("autoTapActions", []))
        autotap_info = {
            "lands_to_tap": [
                {"instanceId": ta.get("instanceId"), "mana": ta.get("manaProduced", "")} for ta in tap_actions
            ],
            "num_lands": len(tap_actions),
        }
    # Every other way the client can answer a PayCostsReq (decompiled
    # PayCostsRequest): mana abilities to activate (paymentActions), mana
    # already floating to select (paymentSelection.ids) and a non-mana cost
    # step (effectCostReq). With none of them and no Auto Pay solution the
    # cost cannot be paid at all — only cancelling answers it (2026-10-07
    # 18:03:46: "paymentActions": {} for a {2}{G} channel, lands all tapped).
    payment_actions = req.get("paymentActions")
    payment_action_count = (
        len(_ensure_dict_list(payment_actions.get("actions", []))) if isinstance(payment_actions, dict) else 0
    )
    # Each mana ability Arena offers for a manual payment: what it can make and
    # whether it spends a treasure. Without Auto Pay (an X spell taking every
    # source, 2026-10-18 21:40) the tactical coach pays from these one at a time.
    payment_sources = []
    for action in _ensure_dict_list(
        payment_actions.get("actions", []) if isinstance(payment_actions, dict) else []
    ):
        options = _ensure_dict_list(action.get("manaPaymentOptions", []))
        mana = [m for option in options for m in _ensure_dict_list(option.get("mana", []))]
        specs = {str(s.get("type")) for m in mana for s in _ensure_dict_list(m.get("specs", []))}
        payment_source = {
            "instance_id": _coerce_int(action.get("instanceId", 0), 0),
            "ability_grp_id": _coerce_int(action.get("abilityGrpId", 0), 0),
            "colors": sorted({_MANA_ABBREV.get(str(m.get("color")), str(m.get("color"))) for m in mana}),
            "treasure": "ManaSpecType_FromTreasure" in specs,
        }
        # A source making more than one mana at once (Sol Ring's {C}{C}):
        # mana_payment.payment_shortfall must not count it as one.
        amount = max((_mana_count(option) for option in options), default=1)
        if amount > 1:
            payment_source["amount"] = amount
        payment_sources.append(payment_source)
    # Hybrid/Phyrexian requirements only reach mana_str; a payment plan built
    # from mana_requirements alone would not cover them.
    requirements_modeled = all(
        len(_coerce_str_list(mc.get("color", []))) <= 1
        or all(c == "ManaColor_Generic" for c in _coerce_str_list(mc.get("color", [])))
        for mc in mana_cost
    )
    payment_selection = req.get("paymentSelection")
    pool_mana_count = len(payment_selection.get("ids") or []) if isinstance(payment_selection, dict) else 0
    has_effect_cost = bool(req.get("effectCostReq"))
    no_payment_route = not (has_autotap or payment_action_count or pool_mana_count or has_effect_cost)

    # PayCostsReq replaces the previous priority window. Keeping the old
    # ActionsAvailable data around causes the planner to try to cast again.
    if game_state.legal_actions or game_state.legal_actions_raw:
        logger.info(
            "Clearing stale legal actions for Pay Costs (%d summarized, %d raw)",
            len(game_state.legal_actions),
            len(game_state.legal_actions_raw),
        )
        game_state.legal_actions = []
        game_state.legal_actions_raw = []

    logger.info(
        f"Captured Decision: Pay Costs (source: {source_name}, mana: {mana_str}, autotap={has_autotap}"
        + (", no payment route" if no_payment_route else "")
        + ")"
    )
    game_state.pending_decision = "Pay Costs"
    game_state.decision_seat_id = game_state.local_seat_id
    game_state.decision_timestamp = _time.time()
    game_state.decision_context = {
        "type": "pay_costs",
        "source_card": source_name,
        "source_id": source_id if source_id else None,
        "mana_cost": mana_str,
        "has_autotap": has_autotap,
        "mana_requirements": {k: v for k, v in mana_requirements.items() if v},
        "autotap_solution": autotap_info,
        "payment_action_count": payment_action_count,
        "payment_sources": payment_sources,
        "requirements_modeled": requirements_modeled,
        "pool_mana_count": pool_mana_count,
        "has_effect_cost": has_effect_cost,
        "no_payment_route": no_payment_route,
    }
    # An activated ability's cost names the ability object; its parent is the
    # card the tactical coach activated (self-cancel attribution needs it).
    parent_id = getattr(source_obj, "parent_instance_id", None) if source_obj else None
    if parent_id:
        game_state.decision_context["source_parent_instance_id"] = parent_id
    return False


# Known decision Req types handled by _handle_decision_message
_KNOWN_REQ_TYPES = frozenset(
    [
        "GREMessageType_MulliganReq",
        "GREMessageType_SubmitDeckReq",
        "GREMessageType_IntermissionReq",
        "GREMessageType_PromptReq",
        "GREMessageType_SelectTargetsReq",
        "GREMessageType_SelectNReq",
        "GREMessageType_GroupReq",
        "GREMessageType_GroupOptionReq",
        "GREMessageType_ActionsAvailableReq",
        "GREMessageType_DeclareAttackersReq",
        "GREMessageType_DeclareBlockersReq",
        "GREMessageType_AssignDamageReq",
        "GREMessageType_OrderCombatDamageReq",
        "GREMessageType_PayCostsReq",
        "GREMessageType_SearchReq",
        "GREMessageType_DistributionReq",
        "GREMessageType_NumericInputReq",
        "GREMessageType_ChooseStartingPlayerReq",
        "GREMessageType_SelectReplacementReq",
        "GREMessageType_SelectNGroupReq",
        "GREMessageType_SelectFromGroupsReq",
        "GREMessageType_SearchFromGroupsReq",
        "GREMessageType_CastingTimeOptionsReq",
        "GREMessageType_SelectCountersReq",
        "GREMessageType_RevealHandReq",
        "GREMessageType_OrderReq",
        "GREMessageType_GatherReq",
        "GREMessageType_ConnectResp",
        "GREMessageType_OptionalActionMessage",
    ]
)

_DECISION_RESPONSE_TYPES = frozenset(
    [
        "GREMessageType_SelectTargetsResp",
        "GREMessageType_SubmitTargetsResp",
        "GREMessageType_SelectNResp",
        "GREMessageType_SelectNGroupResp",
        "GREMessageType_SelectFromGroupsResp",
        "GREMessageType_SearchFromGroupsResp",
        "GREMessageType_GroupOptionResp",
        "GREMessageType_GroupResp",
        "GREMessageType_OptionalActionResp",
        "GREMessageType_SubmitDeckResp",
        "GREMessageType_PromptResp",
        "GREMessageType_SubmitAttackersResp",
        "GREMessageType_SubmitBlockersResp",
        "GREMessageType_AssignDamageConfirmation",
        "GREMessageType_OrderDamageConfirmation",
    ]
)
