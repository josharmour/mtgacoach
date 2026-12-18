"""Generic optional extension hooks for the coaching core.

Core log-following modules remain self-contained with safe no-op defaults.
Optional runtime extensions can register additional observers, context lines,
or advisory hooks at startup without introducing hard imports into core modules.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

# Annotation observers: name -> callable(annotations, *, describe, local_seat, match_id, game_number, turn, phase, step, active_player) -> list[dict]
_ANNOTATION_OBSERVERS: dict[str, Callable[..., list[dict[str, Any]]]] = {}

# Prompt context enrichers: callable(game_state, raw_legal_actions, *, for_planner=False) -> list[str]
_CONTEXT_ENRICHERS: list[Callable[..., list[str]]] = []

# Optional external legal-move resolver: callable(game_state, raw_legal_actions_fn) -> tuple[list[str], str] | None
_LEGAL_MOVES_PROVIDER: Callable[..., tuple[list[str], str] | None] | None = None

# Optional modal legal-move resolver: callable(game_state) -> list[str]
_MODAL_MOVES_PROVIDER: Callable[[dict[str, Any]], list[str]] | None = None

# Optional external raw-legal-actions resolver: callable(game_state) -> list[dict[str, Any]] | None
_RAW_LEGAL_ACTIONS_PROVIDER: Callable[[dict[str, Any]], list[dict[str, Any]] | None] | None = None

# Optional external cast-menu gate: callable(game_state) -> str | None ("empty" | "authoritative" | None)
_ENGINE_CAST_GATE: Callable[[dict[str, Any]], str | None] | None = None

# Optional decision-type fallback mapper: callable(game_state, dec_type) -> str
_DECISION_TYPE_MAPPER: Callable[[dict[str, Any], str], str] | None = None

# Optional fallback advice helper for non-passable decision states: callable(game_state) -> str | None
_FALLBACK_ADVICE_PROVIDER: Callable[[dict[str, Any]], str | None] | None = None

# Optional custom narration formatter: callable(voice_mode, response) -> str | None
_VOICE_NARRATOR: Callable[[str, str], str | None] | None = None

# Optional plan-step evaluation guard: callable(plan, assessment, state, line, best, issues) -> str
_PLAN_GUARD_HOOK: Callable[..., str] | None = None

# Optional attack-declaration line hook: callable(state) -> tuple[list[int], str] | None
_ATTACK_LINE_HOOK: Callable[[dict[str, Any]], Any] | None = None

# Optional modal option filter hook for pending casting decisions: callable(decision, options, state) -> tuple
_CASTING_FILTER_HOOK: Callable[..., Any] | None = None

# Optional external request-label provider: callable(game_state) -> list[str]
_REQUEST_LABEL_PROVIDER: Callable[[dict[str, Any]], list[str]] | None = None

# Optional modal option label extractor: callable(game_state) -> list[tuple[int, str]]
_MODAL_OPTIONS_PROVIDER: Callable[[dict[str, Any]], list[tuple[int, str]]] | None = None

# Optional non-passable request detector: callable(game_state) -> bool | None
_NON_PASSABLE_PROVIDER: Callable[[dict[str, Any]], bool | None] | None = None

# Optional empirical value model provider: callable() -> Any | None
_VALUE_MODEL_PROVIDER: Callable[[], Any] | None = None

# Optional meta ranges provider: callable() -> Any | None
_META_RANGES_PROVIDER: Callable[[], Any] | None = None

# Optional target selection expander: callable(decision, chosen_ids) -> list[int]
_TARGET_EXPANDER: Callable[[Any, list[str]], list[int]] | None = None

# Optional card lookup overlay provider (object exposing get_card_info/enrich_with_oracle_text/etc.)
_CARD_LOOKUP_PROVIDER: Any = None

# Optional priority menu builder for loyalty activation checks: callable(state, actions) -> Any | None
_PRIORITY_MENU_BUILDER: Callable[[dict[str, Any], list[dict[str, Any]]], Any] | None = None

# Optional live request metadata extractor: callable(state) -> dict[str, Any]
_LIVE_REQUEST_PROVIDER: Callable[[Any], dict[str, Any]] | None = None

# Optional live actions state-overlay builder: callable(state, actions) -> dict[str, Any]
_LIVE_ACTIONS_OVERLAY: Callable[[dict[str, Any], list[dict[str, Any]]], dict[str, Any]] | None = None

# Optional extended narration policy provider: callable(mode) -> str | None
_NARRATION_POLICY_PROVIDER: Callable[[str], str | None] | None = None

# Optional extended post-match prompt suffix provider: callable(mode) -> str
_POSTMATCH_MODE_PROVIDER: Callable[[str], str] | None = None

# Optional ability describer override: callable(ability_grp_id) -> tuple[str, str]
_ABILITY_DESCRIBER: Callable[[int], tuple[str, str]] | None = None

# Optional remaining-outs provider for low-outlook explanations: callable(game_state) -> list[str] | None
_OUTLOOK_OUTS_PROVIDER: Callable[[dict[str, Any]], list[str] | None] | None = None

# Optional bootstrap hook run lazily on first hook query so runtime extensions can self-register
_BOOTSTRAP_HOOKS: list[Callable[[], None]] = []
_BOOTSTRAPPED = False


def register_bootstrap(fn: Callable[[], None]) -> None:
    if fn not in _BOOTSTRAP_HOOKS:
        _BOOTSTRAP_HOOKS.append(fn)


def _ensure_bootstrapped() -> None:
    global _BOOTSTRAPPED
    if _BOOTSTRAPPED:
        return
    _BOOTSTRAPPED = True
    for fn in list(_BOOTSTRAP_HOOKS):
        try:
            fn()
        except Exception:
            pass


def register_annotation_observer(name: str, extractor: Callable[..., list[dict[str, Any]]]) -> None:
    _ANNOTATION_OBSERVERS[str(name)] = extractor


def get_annotation_observers() -> dict[str, Callable[..., list[dict[str, Any]]]]:
    _ensure_bootstrapped()
    return dict(_ANNOTATION_OBSERVERS)


def register_context_enricher(fn: Callable[..., list[str]]) -> None:
    if fn not in _CONTEXT_ENRICHERS:
        _CONTEXT_ENRICHERS.append(fn)


def get_context_enrichers() -> list[Callable[..., list[str]]]:
    _ensure_bootstrapped()
    return list(_CONTEXT_ENRICHERS)


def register_legal_moves_provider(fn: Callable[..., tuple[list[str], str] | None] | None) -> None:
    global _LEGAL_MOVES_PROVIDER
    _LEGAL_MOVES_PROVIDER = fn


def get_legal_moves_provider() -> Callable[..., tuple[list[str], str] | None] | None:
    _ensure_bootstrapped()
    return _LEGAL_MOVES_PROVIDER


def register_modal_moves_provider(fn: Callable[[dict[str, Any]], list[str]] | None) -> None:
    global _MODAL_MOVES_PROVIDER
    _MODAL_MOVES_PROVIDER = fn


def get_modal_moves_provider() -> Callable[[dict[str, Any]], list[str]] | None:
    _ensure_bootstrapped()
    return _MODAL_MOVES_PROVIDER


def register_raw_legal_actions_provider(
    fn: Callable[[dict[str, Any]], list[dict[str, Any]] | None] | None,
) -> None:
    global _RAW_LEGAL_ACTIONS_PROVIDER
    _RAW_LEGAL_ACTIONS_PROVIDER = fn


def get_raw_legal_actions_provider() -> Callable[[dict[str, Any]], list[dict[str, Any]] | None] | None:
    _ensure_bootstrapped()
    return _RAW_LEGAL_ACTIONS_PROVIDER


def register_engine_cast_gate(fn: Callable[[dict[str, Any]], str | None] | None) -> None:
    global _ENGINE_CAST_GATE
    _ENGINE_CAST_GATE = fn


def get_engine_cast_gate() -> Callable[[dict[str, Any]], str | None] | None:
    _ensure_bootstrapped()
    return _ENGINE_CAST_GATE


def register_decision_type_mapper(fn: Callable[[dict[str, Any], str], str] | None) -> None:
    global _DECISION_TYPE_MAPPER
    _DECISION_TYPE_MAPPER = fn


def get_decision_type_mapper() -> Callable[[dict[str, Any], str], str] | None:
    _ensure_bootstrapped()
    return _DECISION_TYPE_MAPPER


def register_fallback_advice_provider(fn: Callable[[dict[str, Any]], str | None] | None) -> None:
    global _FALLBACK_ADVICE_PROVIDER
    _FALLBACK_ADVICE_PROVIDER = fn


def get_fallback_advice_provider() -> Callable[[dict[str, Any]], str | None] | None:
    _ensure_bootstrapped()
    return _FALLBACK_ADVICE_PROVIDER


def register_voice_narrator(fn: Callable[[str, str], str | None] | None) -> None:
    global _VOICE_NARRATOR
    _VOICE_NARRATOR = fn


def get_voice_narrator() -> Callable[[str, str], str | None] | None:
    _ensure_bootstrapped()
    return _VOICE_NARRATOR


def register_plan_guard_hook(fn: Callable[..., str] | None) -> None:
    global _PLAN_GUARD_HOOK
    _PLAN_GUARD_HOOK = fn


def get_plan_guard_hook() -> Callable[..., str] | None:
    _ensure_bootstrapped()
    return _PLAN_GUARD_HOOK


def register_attack_line_hook(fn: Callable[[dict[str, Any]], Any] | None) -> None:
    global _ATTACK_LINE_HOOK
    _ATTACK_LINE_HOOK = fn


def get_attack_line_hook() -> Callable[[dict[str, Any]], Any] | None:
    _ensure_bootstrapped()
    return _ATTACK_LINE_HOOK


def register_casting_filter_hook(fn: Callable[..., Any] | None) -> None:
    global _CASTING_FILTER_HOOK
    _CASTING_FILTER_HOOK = fn


def get_casting_filter_hook() -> Callable[..., Any] | None:
    _ensure_bootstrapped()
    return _CASTING_FILTER_HOOK


def register_request_label_provider(fn: Callable[[dict[str, Any]], list[str]] | None) -> None:
    global _REQUEST_LABEL_PROVIDER
    _REQUEST_LABEL_PROVIDER = fn


def get_request_label_provider() -> Callable[[dict[str, Any]], list[str]] | None:
    _ensure_bootstrapped()
    return _REQUEST_LABEL_PROVIDER


def register_modal_options_provider(fn: Callable[[dict[str, Any]], list[tuple[int, str]]] | None) -> None:
    global _MODAL_OPTIONS_PROVIDER
    _MODAL_OPTIONS_PROVIDER = fn


def get_modal_options_provider() -> Callable[[dict[str, Any]], list[tuple[int, str]]] | None:
    _ensure_bootstrapped()
    return _MODAL_OPTIONS_PROVIDER


def register_non_passable_provider(fn: Callable[[dict[str, Any]], bool | None] | None) -> None:
    global _NON_PASSABLE_PROVIDER
    _NON_PASSABLE_PROVIDER = fn


def get_non_passable_provider() -> Callable[[dict[str, Any]], bool | None] | None:
    _ensure_bootstrapped()
    return _NON_PASSABLE_PROVIDER


def register_value_model_provider(fn: Callable[[], Any] | None) -> None:
    global _VALUE_MODEL_PROVIDER
    _VALUE_MODEL_PROVIDER = fn


def get_value_model_provider() -> Callable[[], Any] | None:
    _ensure_bootstrapped()
    return _VALUE_MODEL_PROVIDER


def register_meta_ranges_provider(fn: Callable[[], Any] | None) -> None:
    global _META_RANGES_PROVIDER
    _META_RANGES_PROVIDER = fn


def get_meta_ranges_provider() -> Callable[[], Any] | None:
    _ensure_bootstrapped()
    return _META_RANGES_PROVIDER


def register_target_expander(fn: Callable[[Any, list[str]], list[int]] | None) -> None:
    global _TARGET_EXPANDER
    _TARGET_EXPANDER = fn


def get_target_expander() -> Callable[[Any, list[str]], list[int]] | None:
    _ensure_bootstrapped()
    return _TARGET_EXPANDER


def register_card_lookup_provider(provider: Any) -> None:
    global _CARD_LOOKUP_PROVIDER
    _CARD_LOOKUP_PROVIDER = provider


def get_card_lookup_provider() -> Any:
    _ensure_bootstrapped()
    return _CARD_LOOKUP_PROVIDER


def register_priority_menu_builder(fn: Callable[[dict[str, Any], list[dict[str, Any]]], Any] | None) -> None:
    global _PRIORITY_MENU_BUILDER
    _PRIORITY_MENU_BUILDER = fn


def get_priority_menu_builder() -> Callable[[dict[str, Any], list[dict[str, Any]]], Any] | None:
    _ensure_bootstrapped()
    return _PRIORITY_MENU_BUILDER


def register_live_request_provider(fn: Callable[[Any], dict[str, Any]] | None) -> None:
    global _LIVE_REQUEST_PROVIDER
    _LIVE_REQUEST_PROVIDER = fn


def get_live_request_provider() -> Callable[[Any], dict[str, Any]] | None:
    _ensure_bootstrapped()
    return _LIVE_REQUEST_PROVIDER


def register_live_actions_overlay(
    fn: Callable[[dict[str, Any], list[dict[str, Any]]], dict[str, Any]] | None,
) -> None:
    global _LIVE_ACTIONS_OVERLAY
    _LIVE_ACTIONS_OVERLAY = fn


def register_narration_policy_provider(fn: Callable[[str], str | None] | None) -> None:
    global _NARRATION_POLICY_PROVIDER
    _NARRATION_POLICY_PROVIDER = fn


def get_narration_policy_provider() -> Callable[[str], str | None] | None:
    _ensure_bootstrapped()
    return _NARRATION_POLICY_PROVIDER


def register_postmatch_mode_provider(fn: Callable[[str], str] | None) -> None:
    global _POSTMATCH_MODE_PROVIDER
    _POSTMATCH_MODE_PROVIDER = fn


def get_postmatch_mode_provider() -> Callable[[str], str] | None:
    _ensure_bootstrapped()
    return _POSTMATCH_MODE_PROVIDER


def register_ability_describer(fn: Callable[[int], tuple[str, str]] | None) -> None:
    global _ABILITY_DESCRIBER
    _ABILITY_DESCRIBER = fn


def get_ability_describer() -> Callable[[int], tuple[str, str]] | None:
    _ensure_bootstrapped()
    return _ABILITY_DESCRIBER


def register_outlook_outs_provider(fn: Callable[[dict[str, Any]], list[str] | None] | None) -> None:
    global _OUTLOOK_OUTS_PROVIDER
    _OUTLOOK_OUTS_PROVIDER = fn


def get_outlook_outs_provider() -> Callable[[dict[str, Any]], list[str] | None] | None:
    _ensure_bootstrapped()
    return _OUTLOOK_OUTS_PROVIDER


def live_request_info(state: Any) -> dict[str, Any]:
    """Return normalized live request metadata from ``state`` (empty in pure log mode)."""
    provider = get_live_request_provider()
    if provider is not None:
        try:
            info = provider(state)
            if isinstance(info, dict):
                return info
        except Exception:
            pass
    return {}


def live_actions_or_none(state: Any) -> list[dict[str, Any]] | None:
    """Return live extension action list if explicitly supplied, else None."""
    info = live_request_info(state)
    if info.get("has_actions"):
        return info.get("actions")
    return None


def live_actions(state: Any) -> list[dict[str, Any]]:
    """Return freshest available raw GRE legal actions (extension menu or log fallback)."""
    provided = live_actions_or_none(state)
    if provided is not None:
        return list(provided)
    if isinstance(state, dict):
        return list(state.get("legal_actions_raw") or ())
    return []


def with_live_actions(state: dict[str, Any], actions: list[dict[str, Any]]) -> dict[str, Any]:
    """Return a copy of ``state`` with ``actions`` attached for downstream evaluators."""
    _ensure_bootstrapped()
    if _LIVE_ACTIONS_OVERLAY is not None:
        return _LIVE_ACTIONS_OVERLAY(state, actions)
    return {**state, "legal_actions_raw": actions}
