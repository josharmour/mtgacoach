"""Prompt-payload compaction and fallback advice helpers for the coach engine."""

import json
from typing import Any

from arenamcp.backend_health import LOCAL_FALLBACK_PREFIX
from arenamcp.coaching_hooks import (
    get_context_enrichers,
    get_fallback_advice_provider,
    get_non_passable_provider,
)
from arenamcp.mana import has_autotap_solution

_NON_PASSABLE_REQUEST_CLASSES = {
    "SelectTargetsRequest",
    "SelectNRequest",
    "SearchRequest",
    "GroupRequest",
    "DistributionRequest",
    "CastingTimeOptionRequest",
    "CastingTimeOptionsRequest",
    "CastingTimeOption_ModalRequest",
    "CastingTimeOption_ChooseOrCostRequest",
    "CastingTimeOption_NumericInputRequest",
    "CastingTimeOption_Replicate",
    "CastingTimeOption_SelectNRequest",
    "CastingTimeOption_SpecializeRequest",
    "CastingTimeOption_KickerRequest",
    "CastingTimeOption_AdditionalCostRequest",
    "CastingTimeOption_CostKeywordRequest",
    "PayCostsRequest",
    "MulliganRequest",
}

_NON_PASSABLE_REQUEST_TYPES = {
    "SelectTargets",
    "SelectN",
    "Search",
    "Group",
    "Distribution",
    "PayCosts",
    "Mulligan",
}


def is_non_passable_request(game_state: dict[str, Any]) -> bool:
    """True when the pending decision cannot be passed away."""
    provider = get_non_passable_provider()
    if provider is not None:
        result = provider(game_state)
        if result is not None:
            return bool(result)
    pending = str(game_state.get("pending_decision") or "")
    dec_type = str((game_state.get("decision_context") or {}).get("type") or "").lower()
    return pending in _NON_PASSABLE_REQUEST_TYPES or any(
        tok in dec_type
        for tok in ("target", "select_n", "search", "group", "casting", "modal", "pay_costs", "mulligan")
    )


def _compact_gre_target(target: Any) -> Any:
    """Reduce GRE target payloads to compact prompt-friendly fields."""
    if not isinstance(target, dict):
        return target

    compact = {}
    for key in ("targetType", "instanceId", "grpId", "zoneId", "seatId", "selection", "index"):
        value = target.get(key)
        if value not in (None, "", [], {}):
            compact[key] = value
    return compact or target


def _compact_legal_action_for_prompt(action: Any) -> Any:
    """Reduce raw GRE legal actions to the fields most useful to the model."""
    if not isinstance(action, dict):
        return action

    compact = {}
    for key in (
        "actionType",
        "grpId",
        "instanceId",
        "abilityGrpId",
        "sourceId",
        "alternativeGrpId",
        "selectionType",
        "selection",
        "shouldStop",
        "maxActivations",
        "isBatchable",
        "highlight",
    ):
        value = action.get(key)
        if value not in (None, "", [], {}):
            compact[key] = value

    targets = action.get("targets")
    if isinstance(targets, list) and targets:
        compact["targets"] = [_compact_gre_target(t) for t in targets[:4]]

    mana_options = action.get("manaPaymentOptions")
    if str(action.get("actionType", "")).removeprefix("ActionType_") == "Cast":
        compact["hasAutoTap"] = has_autotap_solution(action)
    if isinstance(mana_options, list) and mana_options:
        compact["manaPaymentOptionsCount"] = len(mana_options)

    costs = action.get("costs")
    if isinstance(costs, list) and costs:
        compact["costCount"] = len(costs)

    return compact or action


def _format_legal_actions_raw_for_prompt(
    actions: list[dict[str, Any]],
    max_actions: int = 12,
) -> str:
    """Format raw GRE legal actions compactly for prompt context."""
    if not actions:
        return "[]"

    compact_actions = [_compact_legal_action_for_prompt(action) for action in actions[:max_actions]]
    suffix = " …" if len(actions) > max_actions else ""
    return json.dumps(compact_actions, separators=(",", ":")) + suffix


def _compact_prompt_value(
    value: Any,
    *,
    max_depth: int = 4,
    max_list_items: int = 10,
    max_dict_items: int = 16,
    max_string_length: int = 240,
    _depth: int = 0,
) -> Any:
    """Compact nested JSON-like data into a bounded prompt-friendly structure."""
    if _depth >= max_depth:
        if value is None or isinstance(value, (bool, int, float)):
            return value
        text = value if isinstance(value, str) else repr(value)
        return text if len(text) <= max_string_length else text[: max_string_length - 3] + "..."

    if value is None or isinstance(value, (bool, int, float)):
        return value

    if isinstance(value, str):
        return value if len(value) <= max_string_length else value[: max_string_length - 3] + "..."

    if isinstance(value, dict):
        compact: dict[str, Any] = {}
        for idx, (key, child) in enumerate(value.items()):
            if idx >= max_dict_items:
                compact["_truncated"] = True
                break
            compact[str(key)] = _compact_prompt_value(
                child,
                max_depth=max_depth,
                max_list_items=max_list_items,
                max_dict_items=max_dict_items,
                max_string_length=max_string_length,
                _depth=_depth + 1,
            )
        return compact

    if isinstance(value, (list, tuple)):
        compact = [
            _compact_prompt_value(
                child,
                max_depth=max_depth,
                max_list_items=max_list_items,
                max_dict_items=max_dict_items,
                max_string_length=max_string_length,
                _depth=_depth + 1,
            )
            for child in value[:max_list_items]
        ]
        if len(value) > max_list_items:
            compact.append({"_truncated": True})
        return compact

    text = repr(value)
    return text if len(text) <= max_string_length else text[: max_string_length - 3] + "..."


def _format_bounded_json_for_prompt(
    value: Any,
    *,
    max_chars: int = 5000,
) -> str:
    """Format bounded JSON data into a single prompt line."""
    text = json.dumps(_compact_prompt_value(value), separators=(",", ":"))
    return text if len(text) <= max_chars else text[: max_chars - 3] + "..."


def _format_raw_gre_events_for_prompt(
    events: list[dict[str, Any]],
    *,
    max_events: int = 4,
) -> str:
    """Format a bounded tail of raw GRE events for richer prompts."""
    if not events:
        return "[]"

    compact_events: list[dict[str, Any]] = []
    for event in events[-max_events:]:
        compact: dict[str, Any] = {}
        for key in ("seq", "type", "turn", "phase", "seat_id", "message_index", "payload_truncated"):
            value = event.get(key)
            if value not in (None, "", [], {}):
                compact[key] = value
        payload = event.get("payload")
        if payload not in (None, "", [], {}):
            compact["payload"] = _compact_prompt_value(
                payload, max_depth=3, max_list_items=8, max_dict_items=12
            )
        if compact:
            compact_events.append(compact)

    return json.dumps(compact_events, separators=(",", ":"))


def build_gre_context_lines(
    game_state: dict[str, Any],
    raw_legal_actions: list[dict[str, Any]],
    *,
    compact_gre: bool = False,
) -> list[str]:
    """Render bounded GRE log context and any optional registered enrichments."""
    lines: list[str] = []
    raw_gre_events = game_state.get("raw_gre_events") or []

    if raw_legal_actions and not compact_gre:
        lines.append("LegalGRE: " + _format_legal_actions_raw_for_prompt(raw_legal_actions))

    extra_lines: list[str] = []
    for enricher in get_context_enrichers():
        try:
            extra_lines.extend(enricher(game_state, raw_legal_actions, compact_gre=compact_gre) or ())
        except Exception:
            continue

    # Preserve canonical ordering: GRE_Request/Class/Payload before GRE_Recent, X_RANGE last.
    tail_lines: list[str] = []
    for line in extra_lines:
        if isinstance(line, str) and line.startswith("X_RANGE:"):
            tail_lines.append(line)
        else:
            lines.append(line)

    if raw_gre_events and not compact_gre:
        lines.append("GRE_Recent: " + _format_raw_gre_events_for_prompt(raw_gre_events))
    lines.extend(tail_lines)
    return lines


def _fallback_non_action_advice(game_state: dict[str, Any]) -> str:
    """Pick a sensible local fallback when legal_actions is empty.

    Output is tagged [LOCAL FALLBACK] — it is generated locally without
    the LLM and must never be mistaken for model advice.
    """
    provider = get_fallback_advice_provider()
    if provider is not None:
        provided = provider(game_state)
        if provided:
            return provided

    pending = str(game_state.get("pending_decision") or "")
    dec_type = str((game_state.get("decision_context") or {}).get("type") or "")
    if "target" in dec_type.lower() or "Target" in pending:
        msg = "Pick a target."
    elif "search" in dec_type.lower() or "Search" in pending:
        msg = "Pick a card from your library."
    elif "casting" in dec_type.lower() or "modal" in dec_type.lower():
        msg = "Choose a mode."
    elif "pay_costs" in dec_type.lower() or "PayCosts" in pending:
        msg = "Confirm the mana payment."
    elif "mulligan" in dec_type.lower() or "Mulligan" in pending:
        msg = "Make the mulligan call."
    else:
        msg = "pass priority"
    return f"{LOCAL_FALLBACK_PREFIX} {msg}"
