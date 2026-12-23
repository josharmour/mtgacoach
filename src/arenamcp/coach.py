"""Coach engine with pluggable LLM backends for MTG game coaching.

This module provides the CoachEngine for getting strategic advice from LLMs,
with support for online (mtgacoach.com) and local (Ollama/LM Studio) modes.
"""

import contextlib
import hashlib
import json
import logging
import os
import re
import threading
import time
from collections import Counter
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from arenamcp.rules_db import RulesDB

from arenamcp.backend_health import (
    BACKEND_ERROR_PREFIX,
    LOCAL_FALLBACK_PREFIX,
    is_backend_error_text,
    is_local_fallback_text,
)
from arenamcp.backends import LLMBackend, ProxyBackend
from arenamcp.board_compaction import group_counted, group_labels, group_trades, number_ranges
from arenamcp.card_db import is_unknown_card_name
from arenamcp.coach_analysis import _CoachAnalysisMixin
from arenamcp.coach_backends import (
    create_backend,
    get_models_for_mode,
    pick_thinking_model,
)
from arenamcp.coach_postprocess import _AdvicePostprocessMixin
from arenamcp.coach_prompt_utils import (
    _fallback_non_action_advice,
    _format_legal_actions_raw_for_prompt,
    build_gre_context_lines,
)
from arenamcp.coach_prompts import (
    CONCISE_SYSTEM_PROMPT,
    DECISION_PROMPTS,
    DECK_ANALYSIS_PROMPT,
    DEFAULT_SYSTEM_PROMPT,
    POST_MATCH_ANALYSIS_PROMPT,
    SIDEBOARD_RECOMMENDATION_PROMPT,
    WIN_PLAN_PROMPT,
)
from arenamcp.coach_structured import (
    build_choices,
    format_choices,
    is_verified,
    parse_structured_advice,
    structured_advice_enabled,
)
from arenamcp.coach_tracker import WordUsageTracker
from arenamcp.coach_triggers import GameStateTrigger
from arenamcp.coaching_hooks import (
    get_decision_type_mapper,
    get_engine_cast_gate,
    get_legal_moves_provider,
    get_modal_moves_provider,
    get_modal_options_provider,
    get_raw_legal_actions_provider,
    get_request_label_provider,
    get_voice_narrator,
)
from arenamcp.combat_keywords import (
    annotate_cant_be_blocked,
    has_combat_keyword,
    is_creature_modified,
    modified_conditional_keywords,
    printed_abilities_suppressed,
    printed_combat_keywords,
    unmet_modified_flag,
)
from arenamcp.death_triggers import annotate_death_swings, death_trigger_notes
from arenamcp.game_plan import (
    BACKGROUND_PRIORITY,
    STRATEGIC_LANE,
    accepted_call_kwargs,
    background_llm_allowed,
    is_skipped_call_text,
    is_unavailable_text,
    llm_available,
)
from arenamcp.land_drop_budget import land_drop_budget, land_drop_note
from arenamcp.mana import (
    get_local_seat_id,
    has_autotap_solution,
    haste_equipment_mana_hint,
    mana_cost_to_cmc,
)

logger = logging.getLogger(__name__)

# Second pass of the deck playbook: audit the discovery notes, then compile.
# Part of the playbook cache fingerprint, like the two prompts.
_PLAYBOOK_AUDIT_INSTRUCTIONS = (
    "\n\nAUDIT THE PROPOSED PLAYBOOK NOTES BELOW AGAINST THESE RULES, then "
    "compile a complete playbook using the required JSON shape. Correct unsupported "
    "claims instead of copying them for consistency. A spent ETB is not a continuing "
    "benefit of preserving its source. Recompute both resource comparisons from "
    "the same starting state, retaining every unaffected survivor. Verify costs, "
    "cast versus entry triggers, token restrictions and mana restrictions. Express "
    "affordability from surviving sources and actual tax; reject arbitrary cast-count "
    "cutoffs. Every conditional exception needs a supported mechanism and exceptions."
    "\nANALYSIS NOTES:\n"
)

# Model settings for the two deck-playbook passes. Discovery is where the
# strategic reasoning happens, so it keeps full thinking at the template
# default (no effort cap); compiling the audited JSON runs at low effort.
# Part of the cache fingerprint: changing either rebuilds cached playbooks.
# 2026-10-11: discovery ran with no effort set (the proxy's default is low:
# 444-861 reasoning tokens for a 99-card Brawl deck) and a 1800-token note
# budget; the one call meant to understand the whole deck was the cheapest
# call in the product. It now thinks at high effort with a larger budget.
_PLAYBOOK_PASS_SETTINGS = {
    "discovery": {"enable_thinking": True, "reasoning_effort": "high"},
    "compile": {"enable_thinking": False, "reasoning_effort": "low"},
}
_PLAYBOOK_DISCOVERY_MAX_TOKENS = 12000
# Outside a match (idle builds and the Decks window) there is no live match to
# protect, so the hosted path gets the same treatment as every other backend:
# discovery thinks at high effort with the full token budget and a 300 s cap.
# The compact settings above exist because builds were timing out while a match
# was already running (Q3, 2026-11).
_HOSTED_IDLE_DISCOVERY_SETTINGS = {"enable_thinking": True, "reasoning_effort": "high"}
_HOSTED_IDLE_DISCOVERY_TIMEOUT_S = 300.0
# Which build mode a cache entry was produced in ("match" = compact settings,
# "idle" = thinking settings). Readers that accept any mode pass both.
_PLAYBOOK_BUILD_MODES = ("match", "idle")
_PLAYBOOK_COMPILE_MAX_TOKENS = 12288
# The hosted current/DeepSeek path requested high reasoning and repeatedly
# exhausted its 120s cap without usable discovery notes. Keep analysis in the visible notes,
# then retain the full audited JSON budget; do not change legacy GLM policy.
_HOSTED_PLAYBOOK_SETTINGS = {"enable_thinking": False, "reasoning_effort": "none"}
_HOSTED_DISCOVERY_MAX_TOKENS = 1536
_HOSTED_DISCOVERY_TIMEOUT_S = 60.0


_HOSTED_DISCOVERY_BRIEF = (
    "Write only a compact handoff to the audited JSON pass, at most 600 tokens. "
    "Consider every supplied card but report only the 2-4 mechanisms that most affect winning, "
    "with their source IDs, costs, prerequisites and failure conditions. Include each designated "
    "commander's preserve-versus-recover tradeoff and resource arithmetic. Give the main win plan, "
    "fallback plan and key sequencing constraint. Fewer mechanisms are appropriate for a simple deck. "
    "Do not restate Oracle text, the instructions or every possible pairing. Missing information "
    "stays unknown. The next pass has all original rules and produces the complete playbook."
)


def _playbook_discovery_prompt(backend, outside_match=False):
    from arenamcp.deck_strategy import deck_discovery_prompt

    # Keep the internal analytical discovery pass in English even for non-English UI
    # settings so downstream tactical rules stay consistent with Oracle text; only
    # player-facing compile fields (archetype/plans/spoken_summary) are localized.
    base = deck_discovery_prompt()
    if _playbook_call_options(backend, True, outside_match)["reasoning_effort"] == "none":
        # Keep all rules/tradeoff checks; bound the visible handoff rather than
        # requesting a 4000-token essay before the independently audited pass.
        return base.split("Write concise analytical notes", 1)[0] + _HOSTED_DISCOVERY_BRIEF
    return base


def _playbook_call_options(backend, discovery, outside_match=False):
    from arenamcp.model_call_settings import HOSTED_FAMILIES, family_for_backend

    # Hosted settings follow the model actually served (the response's "model"
    # field), not the alias requested; before the first response the alias is
    # the best available guess.
    family = family_for_backend(backend)
    hosted = family in HOSTED_FAMILIES
    if family in {"glm", "deepseek"} and outside_match and discovery:
        # Idle build: no live match to protect, so think properly (Q3 2026-11).
        return dict(
            **_HOSTED_IDLE_DISCOVERY_SETTINGS,
            max_tokens=_PLAYBOOK_DISCOVERY_MAX_TOKENS,
            request_timeout_s=_HOSTED_IDLE_DISCOVERY_TIMEOUT_S,
        )
    settings = (
        _HOSTED_PLAYBOOK_SETTINGS
        if hosted
        else _PLAYBOOK_PASS_SETTINGS["discovery" if discovery else "compile"]
    )
    return dict(
        **settings,
        max_tokens=(_HOSTED_DISCOVERY_MAX_TOKENS if hosted else _PLAYBOOK_DISCOVERY_MAX_TOKENS)
        if discovery
        else _PLAYBOOK_COMPILE_MAX_TOKENS,
        request_timeout_s=(_HOSTED_DISCOVERY_TIMEOUT_S if hosted else 300.0) if discovery else 120.0,
    )


def _playbook_prompt_fingerprint(mode: str = "match") -> str:
    """Changes whenever the prompts, schema or per-pass model settings that built a cached playbook change."""
    from arenamcp.deck_strategy import DECK_DISCOVERY_PROMPT, LEGACY_PLAYBOOK_VERSION

    text = "\0".join(
        (
            str(LEGACY_PLAYBOOK_VERSION),
            DECK_DISCOVERY_PROMPT,
            DECK_ANALYSIS_PROMPT,
            _PLAYBOOK_AUDIT_INSTRUCTIONS,
            json.dumps(_PLAYBOOK_PASS_SETTINGS, sort_keys=True),
            json.dumps(_HOSTED_PLAYBOOK_SETTINGS, sort_keys=True),
            str(_HOSTED_DISCOVERY_MAX_TOKENS),
            _HOSTED_DISCOVERY_BRIEF,
        )
    )
    if mode == "idle":
        text += "\0".join(
            (
                "",
                mode,
                json.dumps(_HOSTED_IDLE_DISCOVERY_SETTINGS, sort_keys=True),
                str(_HOSTED_IDLE_DISCOVERY_TIMEOUT_S),
            )
        )
    from arenamcp.language import get_coach_language, is_non_english

    lang = get_coach_language()
    if is_non_english(lang):
        from arenamcp.deck_strategy import _PLAYBOOK_JSON_PROSE_FIELDS

        text += f"\0lang={lang}\0fields={','.join(_PLAYBOOK_JSON_PROSE_FIELDS)}"
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _gang_block_lines(attacking: list[dict], blockers: list[dict], allowed, engines_by_id: dict) -> list[str]:
    """'Gang-block kill available on <engine>' for each attacking engine of theirs our blockers can
    kill together (``combat_solver.gang_block_kill``; ``engines_by_id``: ``board_model.engine_facts``).

    Ledger #172 (match 2b77f14d T7, 2026-10-19): three Hare Apparents could have killed The
    Unbeatable Squirrel Girl on the turn before her 4 + 8 Squirrels; we chumped with Rabbits.
    """
    from arenamcp.combat_solver import gang_block_kill

    lines = []
    for attacker in attacking:
        facts = engines_by_id.get(attacker.get("instance_id"))
        if not facts:
            continue
        found = gang_block_kill(attacker, blockers, allowed or None)
        if found is None:
            continue
        chosen, killed = found
        why = []
        if facts.get("_tokens"):
            power, toughness = facts.get("_token_pt") or (1, 1)
            why.append(f"token engine: ~{facts['_tokens']} {power}/{toughness} tokens on their next turn")
        if facts.get("_drain"):
            why.append(f"drain engine: ~{facts['_drain']} damage to you each turn")
        if facts.get("_growth"):
            why.append(f"grows +{facts['_growth']}/+{facts['_growth']} each turn")
        damage = sum(int(b.get("power") or 0) for b in chosen)
        lines.append(
            f"Gang-block kill available on {attacker.get('name', '?')} {attacker.get('power')}/"
            f"{attacker.get('toughness')} ({'; '.join(why)}): {' + '.join(str(b.get('name', '?')) for b in chosen)} "
            f"deal {damage} into its {attacker.get('toughness')} toughness; it kills at most {killed} of them. "
            "Killing the engine now usually beats chumping it."
        )
    return lines


__all__ = [
    "CoachEngine",
    "GameStateTrigger",
    "WordUsageTracker",
    "create_backend",
    "get_models_for_mode",
    "pick_thinking_model",
    "DEFAULT_SYSTEM_PROMPT",
    "CONCISE_SYSTEM_PROMPT",
    "DECISION_PROMPTS",
    "WIN_PLAN_PROMPT",
    "DECK_ANALYSIS_PROMPT",
    "POST_MATCH_ANALYSIS_PROMPT",
    "SIDEBOARD_RECOMMENDATION_PROMPT",
    "_fallback_non_action_advice",
]


class _MemoStudyClient:
    """Thread-safe per-attempt memoizer for shared deck study lookups."""

    def __init__(self, inner: Any):
        self._inner = inner
        self._lock = threading.Lock()
        self._cache: dict[tuple[str, int], Any] = {}

    @classmethod
    def wrap(cls, client: Any) -> Any:
        if client is None or isinstance(client, cls):
            return client
        return cls(client)

    def fetch_study(self, deck_hash: str, *, version: int | None = None) -> dict[str, Any] | None:
        from arenamcp.deck_study import STUDY_VERSION

        ver = STUDY_VERSION if version is None else int(version)
        key = (deck_hash, ver)
        with self._lock:
            if key in self._cache:
                return self._cache[key]
        result = self._inner.fetch_study(deck_hash, version=ver)
        with self._lock:
            self._cache.setdefault(key, result)
            return self._cache[key]

    def upload_study(
        self,
        deck_hash: str,
        payload: dict[str, Any],
        *,
        version: int | None = None,
        model_id: str = "",
    ) -> bool:
        from arenamcp.deck_study import STUDY_VERSION

        ver = STUDY_VERSION if version is None else int(version)
        ok = self._inner.upload_study(deck_hash, payload, version=ver, model_id=model_id)
        if ok:
            with self._lock:
                self._cache.pop((deck_hash, ver), None)
        return ok

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


# LLM Backend Protocol and Implementations


class CoachEngine(_AdvicePostprocessMixin, _CoachAnalysisMixin):
    """Engine for getting MTG coaching advice from an LLM backend."""

    # Advice blocks the coaching loop: fail a call with no first token after
    # this long. 12 s, not the tactical coach 8 s: advice has no deterministic
    # move to fall back on, and 51 of 3638 successful calls (10-03..10-06,
    # p99 8.96 s) had their first token after 8 s at busy times on the server
    # shared with Hermes, many finishing within a second of it. Always at
    # least 2 s inside the call's budget.
    _ADVICE_FIRST_TOKEN_TIMEOUT_S = 12.0

    def __init__(self, backend: LLMBackend | None = None, system_prompt: str | None = None):
        """Initialize the coach engine.

        Args:
            backend: LLM backend to use (default: ProxyBackend)
            system_prompt: Custom system prompt (default: MTG coach persona)
        """
        self._backend = backend if backend is not None else ProxyBackend()
        self._system_prompt = system_prompt if system_prompt is not None else DEFAULT_SYSTEM_PROMPT
        self._word_tracker = WordUsageTracker()
        self._deck_strategy: str | None = None
        self._deck_strategy_pending = False
        self._deck_playbook = None
        self._deck_analysis_lock = threading.RLock()
        self._deck_analysis_generation = 0
        self._deck_analysis_identity = ""
        self._deck_analysis_error = ""
        # Playbooks by deck identity, reused across matches (plus a disk copy
        # for restarts), and the identity-keyed analyses currently running.
        self._playbook_cache: dict[str, Any] = {}
        self._study_withheld_identities: set[str] = set()
        self._playbook_runs: dict[str, threading.Event] = {}
        self._playbook_cancels: dict[str, threading.Event] = {}
        # Why each pending build runs: "idle" (outside a match, thinking) or
        # "match" (the live match's compact build). Idle builds are stopped at
        # a match boundary even for the same deck; in-match builds keep their
        # protected lifecycle.
        self._playbook_cancel_modes: dict[str, str] = {}
        self._strategy_reload_hooks: list[Any] = []
        # "Model offline" has been said for the current outage.
        self._offline_announced = False
        self._rules_db: RulesDB | None = None
        self.narration_mode = "advisor"
        # Last structured pick from get_advice ({"index", "action", "verified",
        # "trigger"}), for the coaching UI to consume; None when the reply was
        # free text or structured advice is off.
        self.last_structured_choice: dict[str, Any] | None = None
        self.last_overlay_actions: list[dict[str, Any]] = []
        self._advice_hooks: list[Any] = []
        # Persistent, adaptive strategic plan. Lazily constructed (game_plan.py
        # imports CoachEngine, so a module-level import here would cycle).
        self._game_plan_mgr = None

    def register_advice_hook(self, hook: Any) -> None:
        """Register a callback invoked whenever ``get_advice`` produces advice or a Q&A answer."""
        if callable(hook) and hook not in self._advice_hooks:
            self._advice_hooks.append(hook)

    def unregister_advice_hook(self, hook: Any) -> None:
        """Remove a previously registered advice callback."""
        if hook in self._advice_hooks:
            self._advice_hooks.remove(hook)

    def build_advice_structured_actions(
        self,
        game_state: dict[str, Any],
        advice_text: str = "",
    ) -> list[dict[str, Any]]:
        """Convert ``last_structured_choice`` into structured cues when self-contained."""
        choice = self.last_structured_choice
        if not isinstance(choice, dict) or not choice.get("verified"):
            return []
        raw_action = str(choice.get("action") or "").strip()
        if not raw_action:
            return []
        clean_action = re.sub(r"\s*\[[^\]]+\]", "", raw_action).strip()
        low_action = clean_action.lower()
        low_advice = str(advice_text or "").lower()

        def _has_target_context(card_name: str) -> bool:
            if not card_name or card_name.lower() not in low_advice:
                return False
            return bool(
                re.search(
                    r"\b(?:target(?:ing)?|kill|destroy|exile|remove|bounce|bolt|burn|shoot|point|counter|on|at)\b",
                    low_advice,
                )
            )

        if low_action.startswith("play "):
            card = clean_action[5:].strip()
            if card:
                return [{"action_type": "play", "card_name": card, "reasoning": advice_text}]
        elif low_action.startswith("cast "):
            card = clean_action[5:].strip()
            if card and not _has_target_context(card):
                return [{"action_type": "cast_spell", "card_name": card, "reasoning": advice_text}]
        elif low_action.startswith("activate "):
            card = clean_action[9:].split(":", 1)[0].strip()
            if card and not _has_target_context(card):
                return [{"action_type": "activate_ability", "card_name": card, "reasoning": advice_text}]
        elif low_action.startswith("equip "):
            card = clean_action[6:].split(":", 1)[0].strip()
            if card and not _has_target_context(card):
                return [{"action_type": "equip", "card_name": card, "reasoning": advice_text}]
        elif low_action.startswith("cycle "):
            card = clean_action[6:].split(":", 1)[0].strip()
            if card:
                return [{"action_type": "cycle", "card_name": card, "reasoning": advice_text}]
        return []

    def build_overlay_frame(
        self,
        game_state: dict[str, Any],
        advice_text: str = "",
        *,
        structured_actions: Any = None,
        card_positions: Any = None,
        expires_at: float | None = None,
        banner_title: str = "",
        banner_subtitle: str = "",
        include_play_banner: bool = False,
    ):
        """Build a Shared Core match overlay frame (``source="coach"``) for this advice."""
        from arenamcp.overlay_cues import build_match_overlay_frame

        actions = (
            structured_actions
            if structured_actions is not None
            else self.build_advice_structured_actions(game_state, advice_text)
        )
        return build_match_overlay_frame(
            game_state,
            advice_text=advice_text,
            structured_actions=actions or None,
            source="coach",
            card_positions=card_positions,
            expires_at=expires_at,
            banner_title=banner_title,
            banner_subtitle=banner_subtitle,
            include_play_banner=include_play_banner,
        )

    def _notify_advice_hooks(
        self,
        game_state: dict[str, Any],
        advice_text: str,
        *,
        trigger: str | None = None,
        question: str | None = None,
    ) -> None:
        actions = self.build_advice_structured_actions(game_state, advice_text)
        self.last_overlay_actions = actions
        if not advice_text or not advice_text.strip() or is_backend_error_text(advice_text):
            return
        for hook in list(self._advice_hooks):
            try:
                hook(
                    game_state=game_state,
                    advice_text=advice_text,
                    structured_actions=actions or None,
                    trigger=trigger,
                    question=question,
                )
            except Exception as exc:
                logger.debug("Advice hook failed (non-fatal): %s", exc)

    def _ensure_game_plan_mgr(self):
        """Lazily construct and return the GamePlanManager (or None on failure)."""
        if self._game_plan_mgr is None:
            try:
                from arenamcp.game_plan import GamePlanManager

                self._game_plan_mgr = GamePlanManager(self._backend)
                # The plan waits for the deck analysis, but not for ever: a
                # 99-card deck at high effort takes minutes, and 2026-10-11
                # 10:52 a stuck analysis left a whole match with no plan.
                self._game_plan_mgr.background_suspended_fn = self._deck_analysis_blocks_plan
                self._game_plan_mgr.set_playbook_source(lambda: getattr(self, "_deck_playbook", None))
            except Exception as e:
                logger.debug(f"GamePlanManager unavailable: {e}")
                return None
        return self._game_plan_mgr

    def get_backend_info(self) -> dict[str, Any]:
        """Return diagnostic info about the current LLM backend.

        Returns:
            Dict with backend_type, model, status, and other details.
        """
        be = self._backend
        info: dict[str, Any] = {
            "backend_type": type(be).__name__,
            "model": getattr(be, "model", None) or "(default)",
        }

        if isinstance(be, ProxyBackend):
            from arenamcp.backends.proxy import ONLINE_BASE_URL

            base_url = getattr(be, "_base_url", "")
            if base_url and (ONLINE_BASE_URL in base_url or getattr(be, "_is_online", False)):
                info["backend_name"] = "online"
            else:
                info["backend_name"] = "local"
            info["base_url"] = base_url
        else:
            info["backend_name"] = "unknown"

        return info

    def _zone_cards(self, game_state: dict[str, Any], zone_name: str) -> list[dict[str, Any]]:
        zones = game_state.get("zones")
        if isinstance(zones, dict):
            zone_value = zones.get(zone_name)
            if isinstance(zone_value, list):
                return zone_value

        zone_value = game_state.get(zone_name)
        return zone_value if isinstance(zone_value, list) else []

    def _get_local_seat_id(self, game_state: dict[str, Any]) -> int | None:
        return get_local_seat_id(game_state)

    def _parse_mana_value(self, mana_cost: str) -> int:
        return mana_cost_to_cmc(mana_cost)

    def _available_mana_now(self, game_state: dict[str, Any]) -> int:
        local_seat = self._get_local_seat_id(game_state)
        if local_seat is None:
            return 0

        available = 0
        for card in self._zone_cards(game_state, "battlefield"):
            controller = card.get("controller_seat_id") or card.get("owner_seat_id")
            if controller != local_seat:
                continue
            if "land" not in str(card.get("type_line", "")).lower():
                continue
            if card.get("is_tapped"):
                continue
            available += 1
        return available

    def _summarize_threat_card(self, threat: dict[str, Any]) -> str:
        card = threat.get("card") if isinstance(threat.get("card"), dict) else threat
        if not isinstance(card, dict):
            return ""

        parts: list[str] = []
        type_line = str(card.get("type_line", "") or "").strip()
        if type_line:
            parts.append(type_line)

        power = card.get("power")
        toughness = card.get("toughness")
        if power not in (None, "") and toughness not in (None, ""):
            parts.append(f"{power}/{toughness}")

        loyalty = card.get("counters", {}).get("Loyalty") if isinstance(card.get("counters"), dict) else None
        if loyalty not in (None, ""):
            parts.append(f"Loyalty {loyalty}")

        oracle_text = (
            self._clean_oracle_for_prompt(str(card.get("oracle_text", "") or "")).replace("\n", " ").strip()
        )
        if oracle_text:
            parts.append(oracle_text[:220] + ("..." if len(oracle_text) > 220 else ""))

        return " | ".join(parts)

    def _identify_threat_answers(
        self,
        game_state: dict[str, Any],
        threat: dict[str, Any],
    ) -> list[str]:
        threat_card = threat.get("card") if isinstance(threat.get("card"), dict) else threat
        threat_type = str(threat_card.get("type_line", "") or "").lower()
        threat_name = str(threat.get("name", threat_card.get("name", "that threat")) or "that threat")
        available_mana = self._available_mana_now(game_state)

        answers: list[str] = []
        for card in self._zone_cards(game_state, "hand"):
            name = str(card.get("name", "") or "").strip()
            if not name:
                continue

            mana_cost = str(card.get("mana_cost", "") or "")
            if mana_cost and self._parse_mana_value(mana_cost) > available_mana:
                continue

            oracle = str(card.get("oracle_text", "") or "").lower()
            if not oracle:
                continue

            reason = ""
            if "creature" in threat_type:
                if (
                    "destroy target creature" in oracle
                    or "destroy target nonartifact creature" in oracle
                    or "destroy target attacking creature" in oracle
                    or "exile target creature" in oracle
                ):
                    reason = "clean creature removal"
                elif "target creature gets -" in oracle or "deals" in oracle and "target creature" in oracle:
                    reason = "can kill or shrink it"
                elif "fight target creature" in oracle:
                    reason = "can fight it off the board"
            elif "planeswalker" in threat_type:
                if "target planeswalker" in oracle or "any target" in oracle or "target permanent" in oracle:
                    reason = "can answer the planeswalker directly"
            elif ("artifact" in threat_type or "enchantment" in threat_type) and (
                "target artifact" in oracle
                or "target enchantment" in oracle
                or "target nonland permanent" in oracle
                or "target permanent" in oracle
            ):
                reason = "can remove that permanent type"

            if not reason and ("target permanent" in oracle or "target nonland permanent" in oracle):
                reason = f"can answer {threat_name}"

            if reason:
                answers.append(f"{name} ({reason})")

        return answers[:4]

    def _threat_pressure_summary(self, game_state: dict[str, Any], threat: dict[str, Any]) -> str:
        local_seat = self._get_local_seat_id(game_state)
        if local_seat is None:
            return ""

        attackers: list[str] = []
        total_power = 0
        for card in self._zone_cards(game_state, "battlefield"):
            controller = card.get("controller_seat_id") or card.get("owner_seat_id")
            if controller != local_seat:
                continue
            if card.get("is_tapped"):
                continue
            if "creature" not in str(card.get("type_line", "")).lower():
                continue
            name = str(card.get("name", "") or "?")
            power = card.get("power")
            toughness = card.get("toughness")
            if power not in (None, ""):
                with contextlib.suppress(TypeError, ValueError):
                    total_power += int(power)
            attackers.append(
                f"{name} ({power}/{toughness})"
                if power not in (None, "") and toughness not in (None, "")
                else name
            )

        if not attackers:
            return "No untapped creatures available to pressure it right now."
        return f"Untapped pressure available: {', '.join(attackers[:4])} | total power {total_power}."

    def _build_threat_trigger_description(
        self,
        game_state: dict[str, Any],
        threat: dict[str, Any],
        *,
        is_verbose: bool,
    ) -> str:
        name = str(threat.get("name", "that threat") or "that threat")
        warning = str(threat.get("warning", "") or "").strip()
        summary = self._summarize_threat_card(threat)
        answers = self._identify_threat_answers(game_state, threat)
        pressure = self._threat_pressure_summary(game_state, threat)

        lines = [
            f"THREAT ALERT: {name}",
            "Requirements:",
            f"- Name {name} explicitly in the first sentence.",
            "- Explain why it matters in this exact board state, not in general.",
            "- Give the best concrete line using our current hand, battlefield, and deck plan.",
            "- If removal is available now, say which card answers it.",
            "- If removal is not available, give the best containment plan for this turn.",
            "- Do not give generic lines like 'consider attacking it' without naming attackers or the actual plan.",
        ]
        if warning:
            lines.append(f"Threat note: {warning}")
        if summary:
            lines.append(f"Threat details: {summary}")
        if answers:
            lines.append("Available answers now: " + ", ".join(answers))
        else:
            lines.append("Available answers now: none obvious in hand.")
        if pressure:
            lines.append(pressure)

        if is_verbose:
            lines.append("Explain the trade-off if the best line is to race, block, or hold interaction.")

        return "\n".join(lines)

    def _build_threat_fallback(self, game_state: dict[str, Any], threat: dict[str, Any]) -> str:
        """Local threat advice used when the LLM errors or returns empty.

        Output is tagged [LOCAL FALLBACK] — generated locally without the
        LLM, must never be mistaken for model advice. With a combat
        declaration pending, the combat solver's answer leads: at 18:51:49 on
        2026-10-06 a generic threat line was rewritten into "Block with:
        Diviner of Victory" while the computed optimal blocks were no blocks.
        """
        from arenamcp.language import get_coach_language

        lang = get_coach_language()
        name = str(threat.get("name", "That card") or "That card")
        combat = self._pending_combat_kind(game_state)
        if combat:
            line = self._combat_fallback_line(game_state, combat)
            if line:
                if lang == "ru":
                    return f"{LOCAL_FALLBACK_PREFIX} {name} — главная угроза. {line}"
                return f"{LOCAL_FALLBACK_PREFIX} {name} is the key threat. {line}"
        warning = str(threat.get("warning", "") or "").strip()
        answers = self._identify_threat_answers(game_state, threat)
        pressure = self._threat_pressure_summary(game_state, threat)
        threat_card = threat.get("card") if isinstance(threat.get("card"), dict) else threat
        threat_type = str(threat_card.get("type_line", "") or "").lower()

        if lang == "ru":
            if answers:
                msg = (
                    f"{name} — главная угроза. Лучшая линия: примените "
                    f"{answers[0].split(' (', 1)[0]} прямо сейчас, чтобы не дать ей раскрутиться."
                )
            elif "planeswalker" in threat_type and "No untapped creatures" not in pressure:
                msg = (
                    f"{name} — главная проблема. Атакуйте его свободными существами "
                    "на этом ходу, чтобы не дать набрать лояльность."
                )
            elif "creature" in threat_type:
                msg = (
                    f"{name} — опасная угроза. Сейчас нет чистого мгновенного ответа, "
                    "поэтому берегите блокеров, не ходите в плохие атаки и ищите ремувал."
                )
            else:
                msg = (
                    f"{name} — карта, на которую нужен ответ. Если убрать её сейчас нельзя, "
                    "играйте на сдерживание и берегите жизни."
                )
            return f"{LOCAL_FALLBACK_PREFIX} {msg}"

        if answers:
            msg = f"{name} is the key threat. Best line: use {answers[0].split(' (', 1)[0]} on it now, because {warning.lower() if warning else 'it will snowball if it stays in play'}."
        elif "planeswalker" in threat_type and "No untapped creatures" not in pressure:
            msg = f"{name} is the problem. Attack it this turn with the creatures you can spare and keep it from snowballing. {pressure}"
        elif "creature" in threat_type:
            msg = f"{name} is the threat to plan around. You do not have clean instant removal up, so preserve blockers, avoid bad attacks into it, and dig toward an answer."
        else:
            msg = f"{name} is the card to answer. {warning if warning else 'It will generate value if left alone.'} If you cannot remove it now, play to contain it and protect your life total."
        return f"{LOCAL_FALLBACK_PREFIX} {msg}"

    # ----- advice without the model -----------------------------------------

    @staticmethod
    def _pending_combat_kind(game_state: dict[str, Any]) -> str | None:
        """Which combat declaration is pending: "blockers", "attackers" or None."""
        context = game_state.get("decision_context")
        kind = str(context.get("type") or "").lower() if isinstance(context, dict) else ""
        extra_labels: list[str] = []
        label_provider = get_request_label_provider()
        if label_provider is not None:
            extra_labels = label_provider(game_state) or []
        request = " ".join([*extra_labels, str(game_state.get("pending_decision") or "")]).lower()
        if "block" in kind or "blocker" in request:
            return "blockers"
        if "attack" in kind or "attacker" in request:
            return "attackers"
        return None

    @staticmethod
    def _combat_fallback_line(game_state: dict[str, Any], kind: str) -> str:
        """The deterministic combat solver's answer as one line ("" when it cannot tell)."""
        try:
            if kind == "blockers":
                from arenamcp.combat_strategy import safe_default_blocks

                result = safe_default_blocks(game_state)
                if result is not None:
                    reason = result[1].strip()
                    return reason[:1].upper() + reason[1:] + "."
            elif kind == "attackers":
                from arenamcp.combat_strategy import combat_choice

                choice = combat_choice(game_state)
                if choice is not None and choice.explanation:
                    defense = (
                        f", you gain {choice.block_life_gain} blocking" if choice.block_life_gain else ""
                    )
                    if not choice.assignments:
                        return f"Hold your attackers (their counterattack: {choice.crackback}{defense})."
                    attacks = choice.explanation.split(f"; {choice.player_damage} damage to player", 1)[0]
                    gain = f"you gain {choice.attack_life_gain} life, " if choice.attack_life_gain else ""
                    return (
                        f"Attack: {attacks} ({choice.player_damage} damage, {gain}"
                        f"their counterattack {choice.crackback}{defense})."
                    )
        except Exception as error:  # never break advice on the solver
            logger.debug(f"combat fallback unavailable: {error}")
        return ""

    @staticmethod
    def _board_math_line(game_state: dict[str, Any]) -> str:
        """In our main phase with an empty stack: this turn's board-math deployment."""
        phase = str((game_state.get("turn") or {}).get("phase") or "").lower()
        if "main" not in phase or game_state.get("stack"):
            return ""
        try:
            from arenamcp.board_assessment import assess

            assessment = assess(game_state)
        except Exception as error:
            logger.debug(f"board math unavailable for fallback advice: {error}")
            return ""
        if assessment is None or not assessment.our_turn:
            return ""
        line = assessment.suggestion(0)
        if not line or line.startswith("no castable board play"):
            return ""
        return line[:1].upper() + line[1:] + "."

    _DRAW_FIRST_OVERRIDE_RE = re.compile(
        r"\b(?:"
        r"choose(?:\s+to)?\s+draw"
        r"|prefer(?:\s+to)?\s+draw"
        r"|prefer\s+(?:going\s+second|being\s+on\s+the\s+draw)"
        r"|always\s+(?:choose\s+)?draw"
        r"|draw[- ]first"
        r"|want(?:s)?\s+to\s+(?:be\s+on\s+the\s+draw|draw\s+first|go\s+second)"
        r"|choose\s+to\s+go\s+second"
        r")\b",
        re.IGNORECASE,
    )

    @classmethod
    def _text_requests_draw_first(cls, text: str) -> bool:
        for match in cls._DRAW_FIRST_OVERRIDE_RE.finditer(text):
            prefix = text[max(0, match.start() - 24) : match.start()]
            if re.search(r"\b(?:never|not|don['’]t|do\s+not|avoid)\s+(?:to\s+)?$", prefix, re.IGNORECASE):
                continue
            return True
        return False

    @staticmethod
    def _is_choose_starting_player(game_state: dict[str, Any]) -> bool:
        dec_ctx = game_state.get("decision_context")
        if (
            isinstance(dec_ctx, dict)
            and str(dec_ctx.get("type") or "").strip().lower() == "choose_starting_player"
        ):
            return True
        pending = str(game_state.get("pending_decision") or "").strip().lower()
        if pending in ("choose play/draw", "play or draw", "choose starting player"):
            return True
        raw_legal = game_state.get("legal_actions") or []
        if isinstance(raw_legal, (list, tuple)) and len(raw_legal) == 2:
            norm = {str(a).strip().lower() for a in raw_legal}
            if norm == {"choose: play", "choose: draw"}:
                return True
        return False

    def _has_draw_first_override(self, game_state: dict[str, Any]) -> bool:
        if game_state.get("prefer_draw") is True:
            return True
        dec_ctx = game_state.get("decision_context")
        if isinstance(dec_ctx, dict) and dec_ctx.get("prefer_draw") is True:
            return True
        texts: list[str] = []
        if self._deck_strategy:
            texts.append(str(self._deck_strategy))
        deck_ref = game_state.get("deck_reference")
        if deck_ref:
            texts.append(str(deck_ref))
        if self._deck_playbook is not None:
            try:
                pb_ctx = self._deck_playbook.decision_context(game_state)
                if pb_ctx:
                    texts.append(str(pb_ctx))
            except Exception:
                pass
            pb_data = getattr(self._deck_playbook, "data", None)
            if isinstance(pb_data, dict):
                from arenamcp.deck_strategy import DeckPlaybook

                stable, triggered = DeckPlaybook.select_user_directives(
                    pb_data.get("user_directives"), game_state, kinds={"mulligan"}
                )
                texts.extend(d["rule_text"] for d in stable + triggered)
        return any(self._text_requests_draw_first(t) for t in texts)

    def deterministic_advice(
        self,
        game_state: dict[str, Any],
        *,
        trigger: str | None = None,
        threat: dict[str, Any] | None = None,
    ) -> str:
        """Advice with no model call: the threat line, the combat solver or board math.

        Untagged ("" when there is nothing useful to say); callers add
        LOCAL_FALLBACK_PREFIX. Used while the model server is offline and when
        the tactical coach hands a window back to the player.
        """
        if self._is_choose_starting_player(game_state):
            return "Choose: Draw." if self._has_draw_first_override(game_state) else "Choose: Play."
        if threat:
            text = self._build_threat_fallback(game_state, threat)
            return text[len(LOCAL_FALLBACK_PREFIX) :].strip() if is_local_fallback_text(text) else text
        kind = self._pending_combat_kind(game_state) or {
            "combat_blockers": "blockers",
            "combat_attackers": "attackers",
        }.get(trigger or "")
        if kind:
            line = self._combat_fallback_line(game_state, kind)
            if line:
                return line
        return self._board_math_line(game_state)

    def _offline_advice(
        self,
        game_state: dict[str, Any],
        *,
        trigger: str | None = None,
        threat: dict[str, Any] | None = None,
        question: str | None = None,
    ) -> str:
        """Advice while the model server's breaker is open: no prompt, no call.

        Says "the model is offline" once per outage, not on every trigger;
        questions get an answer.
        """
        first = not self._offline_announced
        self._offline_announced = True
        if first:
            logger.warning("Coaching model offline (circuit open): advice falls back to board math")
        if question:
            return (
                f"{LOCAL_FALLBACK_PREFIX} The coaching model is offline right now, "
                "so I can't answer questions until it's back."
            )
        line = self.deterministic_advice(game_state, trigger=trigger, threat=threat)
        if first:
            line = f"Coaching model offline; board-math advice until it's back. {line}".strip()
        return f"{LOCAL_FALLBACK_PREFIX} {line}" if line else ""

    def _note_model_available(self) -> None:
        if self._offline_announced:
            self._offline_announced = False
            logger.info("Coaching model reachable again: advice uses the model")

    # ----- deck playbook -----------------------------------------------------
    #
    # 2026-10-06: 19 playbook runs (two background calls each, 30-46 s) for 4-5
    # distinct decks. Every match boundary and restart re-ran it, and 3 runs were
    # aborted when a new match with the same deck started. Playbooks are keyed by
    # deck identity, kept in memory and on disk, and one analysis per identity
    # runs at a time.
    _PLAYBOOK_CACHE_SCHEMA = 1
    _PLAYBOOK_CACHE_MAX_AGE_S = 30 * 24 * 3600.0
    _PLAYBOOK_CALL_CLASS = "background.deck_playbook"
    # Bounds on waiting for the model server (breaker open) and for the
    # strategic lane (a game-plan call in flight, at most 75 s).
    _PLAYBOOK_MODEL_WAIT_S = 300.0
    _PLAYBOOK_LANE_WAIT_S = 90.0

    def clear_deck_strategy(self) -> None:
        """Invalidate strategy and any late analysis from the previous deck/match.

        Playbooks already built stay cached by deck identity, so analysing the
        same deck again publishes them without a model call.
        """
        with self._deck_analysis_lock:
            self._deck_analysis_generation += 1
            self._deck_strategy = None
            self._deck_playbook = None
            self._deck_strategy_pending = False
            self._deck_analysis_identity = ""
            self._deck_strategy_pending_since = None
            self._deck_yielded_for_first_plan = False
            self._deck_analysis_error = ""
            self._last_advised_plan_intro = ""
            if self._game_plan_mgr is not None:
                self._game_plan_mgr.reset()
        # An outside-match build has no work a live match must wait for: stop
        # it now (this deck's included) so the match never queues behind a
        # minutes-long thinking build. In-match builds are left alone.
        self._cancel_idle_playbook_builds("strategy cleared at a match/deck boundary")

    def _cancel_idle_playbook_builds(self, reason: str) -> None:
        """Stop pending outside-match playbook builds, this deck's included.

        The match builds its own compact playbook; the next idle window
        rebuilds the thinking one. In-match builds keep their protected
        lifecycle (a new match with the same deck does not abort them).
        """
        with self._deck_analysis_lock:
            for other, cancel in list(self._playbook_cancels.items()):
                if self._playbook_cancel_modes.get(other) != "idle" or cancel.is_set():
                    continue
                logger.info("Idle playbook build for %s cancelled: %s", other[:8], reason)
                cancel.set()

    _PLAN_WAITS_FOR_DECK_ANALYSIS_S = 12.0

    def _deck_analysis_blocks_plan(self, *, settled_opening: bool = False) -> bool:
        """Give deck work a brief head start unless the opening hand is already settled."""
        if not self._deck_strategy_pending:
            return False
        since = getattr(self, "_deck_strategy_pending_since", None)
        if since is None:
            return False
        if not settled_opening and time.monotonic() - since < self._PLAN_WAITS_FOR_DECK_ANALYSIS_S:
            return True
        # The logical gate alone did not help: the deck request still held
        # STRATEGIC_LANE for its entire discovery/compile sequence. Cancel
        # that bounded attempt so a first game plan can actually acquire it.
        # The worker releases its lane in finally; never release another
        # worker's live token here or admit concurrent unbounded work.
        manager = self._game_plan_mgr
        if manager is None or getattr(manager, "_plan", None) is None:
            cancel = self._playbook_cancels.get(self._deck_analysis_identity)
            if (
                cancel is not None
                and not cancel.is_set()
                and not getattr(self, "_deck_yielded_for_first_plan", False)
            ):
                self._deck_yielded_for_first_plan = True
                if manager is not None:
                    STRATEGIC_LANE.reserve_next(
                        "game_plan", 30.0, opening=getattr(manager, "_opening_timing", None)
                    )
                logger.info(
                    "Deck playbook yields its occupied lane: first game plan has waited %.0fs",
                    time.monotonic() - since,
                )
                cancel.set()
        return False

    def begin_deck_analysis(self, identity: str) -> int:
        """Reserve this analysis before starting its worker, not after enrichment.

        A running analysis of a different deck is cancelled, so its model call
        stops occupying a server slot. A pending outside-match build of this
        very deck is cancelled too: the live match needs the deck now and must
        not queue behind a minutes-long thinking build. An in-match build of
        this deck keeps its protected lifecycle.
        """
        with self._deck_analysis_lock:
            for other, cancel in list(self._playbook_cancels.items()):
                if other == identity and self._playbook_cancel_modes.get(other) != "idle":
                    # A new match with the same deck does not abort an in-match
                    # build (compact lifecycle preserved).
                    continue
                reason = (
                    "a match needs this deck now"
                    if other == identity
                    else f"a different deck ({identity[:8]}) is being analysed"
                )
                logger.info("Deck playbook build %s cancelled: %s", other[:8], reason)
                cancel.set()
            if self._deck_analysis_identity != identity:
                self.clear_deck_strategy()
                self._deck_strategy_pending_since = time.monotonic()
            else:
                # A retry is not a deck change: retain the current plan and
                # original grace deadline instead of cancelling/resetting both.
                self._deck_analysis_generation += 1
            self._deck_analysis_identity = identity
            self._deck_strategy_pending = True
            return self._deck_analysis_generation

    def analyze_deck(
        self, game_state: dict, backend=None, *, analysis_generation=None, refresh: bool = False
    ) -> str | None:
        """Build and publish an Oracle-grounded playbook for this exact deck.

        A separate background backend keeps analysis off the tactical request
        path. No spoken summary can replace this internal strategic knowledge.

        A playbook already built for this deck identity (this session, or on
        disk from an earlier one with the same prompts and schema) is
        published with no model call; ``refresh=True`` rebuilds it. One
        analysis per identity runs at a time: a second request waits for the
        first instead of paying for its own, and a new match with the same
        deck does not abort an in-match build (only a different deck does, or
        a pending outside-match build, which the match must not wait on).
        """
        from arenamcp.deck_strategy import deck_identity

        identity = deck_identity(game_state)
        generation = analysis_generation
        if generation is None:
            if refresh:
                # An explicit refresh invalidates the old published policy;
                # an automatic same-deck retry must not reset the game plan.
                self.clear_deck_strategy()
            generation = self.begin_deck_analysis(identity)
        be = backend or self._backend
        start = time.perf_counter()
        run: threading.Event | None = None
        try:
            existing_directives: list[dict] | None = None
            prior_pb = self._cached_playbook(identity, game_state)
            if prior_pb is not None and isinstance(getattr(prior_pb, "data", None), dict):
                raw_ud = prior_pb.data.get("user_directives")
                if isinstance(raw_ud, list) and raw_ud:
                    existing_directives = list(raw_ud)
            # A skeleton playbook created only to hold imported Pilot Notes still needs full base analysis.
            is_skeleton_pb = (
                prior_pb is not None
                and isinstance(getattr(prior_pb, "data", None), dict)
                and not str(prior_pb.data.get("primary_plan") or "").strip()
                and not (prior_pb.data.get("mechanisms") or [])
                and not isinstance(prior_pb.data.get("study"), dict)
            )
            playbook = None if (refresh or is_skeleton_pb) else prior_pb
            source = "cache"
            waits = 0
            while playbook is None:
                run, running = self._claim_playbook_run(identity)
                if running is None:
                    playbook = self._build_playbook(
                        game_state,
                        be,
                        identity,
                        generation,
                        existing_user_directives=existing_directives,
                    )
                    source = "model"
                    self._store_playbook(playbook)
                    break
                waits += 1
                if waits > 2:
                    raise ValueError("The concurrent analysis of this deck produced no playbook")
                logger.info("Deck playbook for this deck is already being built; waiting for that analysis")
                running.wait(self._PLAYBOOK_MODEL_WAIT_S + 2 * 120.0)
                playbook = self._cached_playbook(identity, game_state)
                source = "the concurrent analysis"
                if playbook is None:
                    # The concurrent analysis ended without storing a playbook
                    # — cancelled at a match boundary (e.g. the idle build for
                    # this very deck) or failed. Take over and build it here
                    # rather than leave the live match without one.
                    logger.info("Concurrent deck playbook ended without a result; building it now")
            return self._publish_playbook(playbook, generation, start, source)
        except Exception as error:
            with self._deck_analysis_lock:
                if generation == self._deck_analysis_generation:
                    self._deck_analysis_error = str(error)
            logger.warning("Deck playbook analysis failed: %s", error)
            return None
        finally:
            if run is not None:
                self._finish_playbook_run(identity, run)
            with self._deck_analysis_lock:
                if generation == self._deck_analysis_generation:
                    self._deck_strategy_pending = False

    @staticmethod
    def _playbook_needs_study(playbook, *, study_client=None, build_full_study: bool = False) -> bool:
        """True when a G2 study/chapters upgrade is requested and missing (not withheld)."""
        if playbook is None or getattr(playbook, "study_withheld", False):
            return False
        if not (study_client is not None or build_full_study):
            return False
        data = getattr(playbook, "data", None)
        if not isinstance(data, dict):
            return True
        return not (isinstance(data.get("study"), dict) and isinstance(data.get("study_chapters"), dict))

    def _refresh_saved_strategy_if_present(self, prior_playbook, updated_playbook) -> None:
        """Keep an existing owner-saved strategy file synced when a shared/idle study is attached."""
        if getattr(updated_playbook, "study_withheld", False):
            return
        identity = getattr(updated_playbook, "identity", "")
        saved_path = self._saved_strategy_path(identity) if identity else None
        if getattr(prior_playbook, "saved_strategy_sha256", "") or (
            saved_path is not None and saved_path.is_file()
        ):
            self.save_deck_strategy(updated_playbook)

    def _attach_study_with_idle_cancel(
        self,
        playbook,
        game_state: dict,
        identity: str,
        cancel_event: threading.Event,
        *,
        study_client=None,
        backend=None,
        build_missing: bool = False,
        in_match=None,
    ):
        """Attach a shared/built study while registering ``cancel_event`` for match-boundary aborts."""
        with self._deck_analysis_lock:
            self._playbook_cancels[identity] = cancel_event
            self._playbook_cancel_modes[identity] = "idle"
        try:
            return self.attach_shared_study(
                playbook,
                game_state,
                study_client=study_client,
                backend=backend,
                build_missing=build_missing,
                cancel=cancel_event,
                in_match=in_match,
            )
        finally:
            with self._deck_analysis_lock:
                if self._playbook_cancels.get(identity) is cancel_event:
                    del self._playbook_cancels[identity]
                    self._playbook_cancel_modes.pop(identity, None)

    def _ensure_cached_study(
        self,
        playbook,
        game_state: dict,
        identity: str,
        be: Any,
        cancel_event: threading.Event,
        wanted,
        *,
        study_client=None,
        build_full_study: bool = False,
        in_match=None,
    ) -> tuple[Any, bool]:
        """Upgrade a cached legacy playbook via fast server lookup or single-flight idle study build."""
        if not self._playbook_needs_study(
            playbook, study_client=study_client, build_full_study=build_full_study
        ):
            return playbook, False
        if not wanted():
            if build_full_study:
                raise ValueError("Deck preparation paused for active play")
            return playbook, False
        playbook = self._attach_study_with_idle_cancel(
            playbook,
            game_state,
            identity,
            cancel_event,
            study_client=study_client,
            backend=be,
            build_missing=False,
            in_match=in_match,
        )
        if (
            not self._playbook_needs_study(
                playbook, study_client=study_client, build_full_study=build_full_study
            )
            or not build_full_study
        ):
            return playbook, False
        if not wanted():
            raise ValueError("Deck preparation paused for active play")
        run, running = self._claim_playbook_run(identity)
        if running is not None:
            running.wait(self._PLAYBOOK_MODEL_WAIT_S + 2 * 300.0)
            if not wanted():
                raise ValueError("Deck preparation paused for active play")
            refreshed = self._cached_playbook(identity, game_state, modes=("idle",))
            if refreshed is not None:
                playbook = refreshed
            if self._playbook_needs_study(
                playbook, study_client=study_client, build_full_study=build_full_study
            ):
                raise ValueError("The concurrent analysis of this deck produced no playbook")
            return playbook, False
        try:
            refreshed = self._cached_playbook(identity, game_state, modes=("idle",))
            if refreshed is not None:
                playbook = refreshed
            if not self._playbook_needs_study(
                playbook, study_client=study_client, build_full_study=build_full_study
            ):
                return playbook, False
            if not wanted():
                raise ValueError("Deck preparation paused for active play")
            updated = self._attach_study_with_idle_cancel(
                playbook,
                game_state,
                identity,
                cancel_event,
                study_client=study_client,
                backend=be,
                build_missing=True,
                in_match=in_match,
            )
            return updated, True
        finally:
            self._finish_playbook_run(identity, run)

    def prepare_playbook(
        self,
        game_state: dict,
        backend=None,
        *,
        refresh: bool = False,
        progress=None,
        cancel=None,
        in_match=None,
        study_client=None,
        build_full_study: bool = False,
    ):
        """Build (or load) the playbook for ``game_state``'s deck without publishing it.

        The Decks window uses this between matches: the result is stored in
        the playbook cache so the next match with that deck starts with no
        model call, and the live match's own playbook is left untouched.
        ``progress(stage)`` is told "cache", "discovery", "compile" or "done".
        """
        from arenamcp.deck_strategy import deck_identity

        identity = deck_identity(game_state)
        if not identity:
            raise ValueError("The deck list is empty or unknown")
        be = backend or self._backend
        cancel_event = cancel or threading.Event()
        if study_client is not None:
            study_client = _MemoStudyClient.wrap(study_client)
        elif build_full_study:
            from arenamcp.deck_study import DeckStudyClient

            study_client = _MemoStudyClient.wrap(DeckStudyClient())

        def wanted():
            return not cancel_event.is_set() and not (in_match and in_match())

        def wanted_for_build():
            # Keep checking ``cancel`` (not ``cancel_event``): ``_build_playbook``
            # observes ``cancel_event`` itself and must raise "cancelled" when it fires
            # mid-build (tests/test_deck_analysis_cancel.py:42).
            return not (cancel and cancel.is_set()) and not (in_match and in_match())

        prior_pb = self._cached_playbook(identity, game_state, modes=("idle",))
        existing_directives: list[dict] | None = None
        if prior_pb is not None and isinstance(getattr(prior_pb, "data", None), dict):
            raw_ud = prior_pb.data.get("user_directives")
            if isinstance(raw_ud, list) and raw_ud:
                existing_directives = list(raw_ud)
        is_skeleton_pb = (
            prior_pb is not None
            and isinstance(getattr(prior_pb, "data", None), dict)
            and not str(prior_pb.data.get("primary_plan") or "").strip()
            and not (prior_pb.data.get("mechanisms") or [])
            and not isinstance(prior_pb.data.get("study"), dict)
        )
        playbook = None if (refresh or is_skeleton_pb) else prior_pb
        if playbook is not None:
            playbook, built = self._ensure_cached_study(
                playbook,
                game_state,
                identity,
                be,
                cancel_event,
                wanted,
                study_client=study_client,
                build_full_study=build_full_study,
                in_match=in_match,
            )
            if progress:
                progress("done" if built else "cache")
            return playbook

        if not wanted():
            raise ValueError("Deck preparation paused for active play")
        run, running = self._claim_playbook_run(identity)
        if running is not None:
            running.wait(self._PLAYBOOK_MODEL_WAIT_S + 2 * 300.0)
            if not wanted():
                raise ValueError("Deck preparation paused for active play")
            playbook = self._cached_playbook(identity, game_state, modes=("idle",))
            if playbook is None:
                raise ValueError("The concurrent analysis of this deck produced no playbook")
            playbook, built = self._ensure_cached_study(
                playbook,
                game_state,
                identity,
                be,
                cancel_event,
                wanted,
                study_client=study_client,
                build_full_study=build_full_study,
                in_match=in_match,
            )
            if progress:
                progress("done" if built else "cache")
            return playbook
        try:
            playbook = self._build_playbook(
                game_state,
                be,
                identity,
                -1,
                wanted=wanted_for_build,
                progress=progress,
                cancel=cancel_event,
                outside_match=True,
                existing_user_directives=existing_directives,
            )
            if not wanted():
                raise ValueError("Deck preparation paused for active play")
            base_playbook = playbook
            attached_stored = False
            if study_client is not None or build_full_study:
                playbook = self._attach_study_with_idle_cancel(
                    base_playbook,
                    game_state,
                    identity,
                    cancel_event,
                    study_client=study_client,
                    backend=be,
                    build_missing=build_full_study,
                    in_match=in_match,
                )
                if not wanted():
                    raise ValueError("Deck preparation paused for active play")
                attached_stored = bool(
                    playbook is not base_playbook and not getattr(playbook, "study_withheld", False)
                )
            if not attached_stored and not getattr(playbook, "study_withheld", False):
                self._store_playbook(playbook, mode="idle")
            if progress:
                progress("done")
            return playbook
        finally:
            self._finish_playbook_run(identity, run)

    def attach_shared_study(
        self,
        playbook,
        game_state: dict,
        *,
        study_client=None,
        backend=None,
        build_missing: bool = False,
        cancel=None,
        in_match=None,
    ):
        """Attach a validated server-cached (or freshly built) full G2 study onto ``playbook``."""
        from collections import Counter

        from arenamcp.deck_study import (
            STUDY_VERSION,
            DeckStudyClient,
            build_deck_study,
            deck_study_hash,
            validate_study,
            validate_study_chapters,
        )

        def _cancelled() -> bool:
            return bool((cancel is not None and cancel.is_set()) or (in_match is not None and in_match()))

        if _cancelled():
            if build_missing:
                raise ValueError("Deck preparation paused for active play")
            return playbook

        client = study_client or DeckStudyClient()
        counts = Counter(
            gid for gid in (game_state.get("deck_cards") or []) if isinstance(gid, int) and gid > 4
        )
        try:
            dhash = deck_study_hash(playbook.catalog, playbook.commanders, counts=dict(counts))
        except Exception:
            return playbook
        if _cancelled():
            if build_missing:
                raise ValueError("Deck preparation paused for active play")
            return playbook
        hit = client.fetch_study(dhash, version=STUDY_VERSION)
        if _cancelled():
            if build_missing:
                raise ValueError("Deck preparation paused for active play")
            return playbook
        if (
            isinstance(hit, dict)
            and isinstance(hit.get("study"), dict)
            and isinstance(hit.get("chapters"), dict)
        ):
            updated = None
            try:
                validate_study(hit["study"], playbook.catalog)
                chapters = dict(hit["chapters"])
                if (
                    isinstance(hit.get("empirical_addendum"), dict)
                    and "empirical_fleet_addendum" not in chapters
                ):
                    chapters["empirical_fleet_addendum"] = hit["empirical_addendum"]
                validate_study_chapters(chapters, playbook.catalog)
                updated = playbook.with_current_study(hit["study"], chapters)
            except Exception as exc:
                logger.info("Shared deck study invalid for %s: %s", dhash[:12], exc)
            if updated is not None:
                if _cancelled():
                    if build_missing:
                        raise ValueError("Deck preparation paused for active play")
                    return playbook
                self._record_study_attachment(playbook, updated, dhash)
                return updated
        if not build_missing:
            return playbook
        if _cancelled():
            raise ValueError("Deck preparation paused for active play")
        be = backend or self._backend
        try:
            result = build_deck_study(
                playbook.catalog,
                playbook.commanders,
                be,
                format_name=str(game_state.get("format_name") or ""),
                deck_counts=dict(counts),
                study_client=client,
                cancel_check=_cancelled,
            )
        except ValueError as exc:
            if _cancelled():
                raise ValueError("Deck preparation paused for active play") from exc
            raise
        if _cancelled():
            raise ValueError("Deck preparation paused for active play")
        updated = playbook.with_current_study(result.study, result.chapters)
        if _cancelled():
            raise ValueError("Deck preparation paused for active play")
        self._record_study_attachment(playbook, updated, dhash)
        return updated

    def _record_study_attachment(self, prior_playbook, updated, dhash: str) -> None:
        ident = getattr(updated, "identity", "") or getattr(prior_playbook, "identity", "")
        if not getattr(updated, "study_withheld", False):
            if ident:
                with self._deck_analysis_lock:
                    self._study_withheld_identities.discard(ident)
            self._store_playbook(updated, mode="idle")
            self._refresh_saved_strategy_if_present(prior_playbook, updated)
            return
        if ident:
            with self._deck_analysis_lock:
                self._study_withheld_identities.add(ident)
        logger.warning(
            "Deck study withheld for %s (native print source or schema validation mismatch); "
            "skipping cache write",
            dhash[:12],
        )

    def _build_playbook(
        self,
        game_state: dict,
        be: Any,
        identity: str,
        generation: int,
        *,
        wanted=None,
        progress=None,
        cancel=None,
        outside_match: bool = False,
        existing_user_directives: list[dict] | None = None,
    ):
        """The two model calls: discovery notes, then the audited JSON playbook."""
        from arenamcp.caldera_breaker_strategy import (
            analysis_note as caldera_analysis_note,
        )
        from arenamcp.caldera_breaker_strategy import (
            validate_generated_plan as validate_caldera_plan,
        )
        from arenamcp.deck_strategy import (
            DeckPlaybook,
            analysis_reference,
            commander_ids,
            playbook_response_format,
        )
        from arenamcp.laelia_strategy import analysis_note, validate_generated_plan
        from arenamcp.match_context import prepare_match_context

        if wanted is None:

            def wanted() -> bool:
                # A cleared identity ("") is a match boundary, not a different deck.
                with self._deck_analysis_lock:
                    return self._deck_analysis_identity in ("", identity)

        prepared = prepare_match_context(game_state)
        catalog = prepared.get("deck_catalog") or {}
        commanders = commander_ids(game_state)
        if not catalog:
            raise ValueError("Starting deck and card rules are unavailable")
        user_message = (
            analysis_reference(game_state, catalog)
            + "\n\nDESIGNATED COMMANDER CARD IDS: "
            + json.dumps(commanders)
            + "\nAnalyze exactly these card IDs: "
            + json.dumps(sorted(catalog))
        )
        if deck_note := analysis_note(identity):
            user_message += "\n" + deck_note
        if caldera_note := caldera_analysis_note(catalog, commanders, game_state.get("deck_cards") or ()):
            user_message += "\n" + caldera_note
        preserved_directives = list(existing_user_directives or ())
        if not preserved_directives and game_state.get("arena_deck_id"):
            try:
                from arenamcp import logging_config
                from arenamcp.deck_strategy_editor import carry_over_user_directives

                preserved_directives = carry_over_user_directives(
                    logging_config.LOG_DIR / "deck_strategies",
                    str(game_state["arena_deck_id"]),
                    identity,
                    catalog,
                )
            except Exception as err:
                logger.debug("Directive carry-over skipped: %s", err)
        if preserved_directives:
            note_lines = [
                f"- [{d.get('kind', 'general')}] {d.get('title', '')}: {d.get('rule_text', '')}"
                for d in preserved_directives
                if isinstance(d, dict) and d.get("enabled", True) is not False and d.get("rule_text")
            ]
            if note_lines:
                user_message += (
                    "\n\nPLAYER-VERIFIED DECK STRATEGY NOTES "
                    "(incorporate faithfully where consistent with printed Oracle rules):\n"
                    + "\n".join(note_lines)
                )
        deadline = time.monotonic() + self._PLAYBOOK_MODEL_WAIT_S
        cancel = cancel or threading.Event()
        # Register the cancellation BEFORE waiting for the strategic lane
        # (verifier rejection of 4089f58, 2026-11-11): a match boundary that
        # lands while this build is still queued in acquire() must stop it
        # there. With the entry registered only after the grant,
        # clear_deck_strategy()/begin_deck_analysis() found no event to set,
        # the abort callback stayed False, and both model passes ran and the
        # cache was written.
        with self._deck_analysis_lock:
            self._playbook_cancels[identity] = cancel
            self._playbook_cancel_modes[identity] = "idle" if outside_match else "match"
        lane = None
        try:
            lane = STRATEGIC_LANE.acquire(
                "deck_playbook", self._PLAYBOOK_LANE_WAIT_S, abort=lambda: cancel.is_set() or not wanted()
            )
            if lane is None:
                if cancel.is_set():
                    raise ValueError("Deck analysis yielded or was superseded")
                if not wanted():
                    raise ValueError("Deck changed during analysis")
                raise ValueError(
                    f"Deck analysis deferred: strategic lane held or reserved for {STRATEGIC_LANE.holder or 'a game plan'}"
                )
            labels = accepted_call_kwargs(
                be,
                call_class=self._PLAYBOOK_CALL_CLASS,
                priority=BACKGROUND_PRIORITY,
                cancel_event=cancel,
                idle_playbook=True if outside_match else None,
            )

            # Separate strategic reasoning from encoding the result. Asking
            # the hosted model to do both inside a large decoding grammar led
            # to omitted branches and repeated invalid/truncated JSON.
            def complete(system, message, *, discovery=False):
                options = dict(
                    temperature=0.0,
                    background=True,
                    **_playbook_call_options(be, discovery, outside_match),
                    **labels,
                )
                if not discovery:
                    options["response_format"] = playbook_response_format(catalog, commanders)
                while True:
                    if cancel.is_set():
                        raise ValueError("Deck analysis yielded or was superseded")
                    if not wanted():
                        raise ValueError("Deck changed during analysis")
                    self._await_model(be, wanted, deadline, cancel=cancel)
                    try:
                        response = be.complete(system, message, **options)
                    except TypeError:
                        try:
                            response = be.complete(system, message, 12288)
                        except TypeError:
                            response = be.complete(system, message)
                    if not is_skipped_call_text(response):
                        break
                    if not wanted():
                        raise ValueError("Deck changed during analysis")
                    if cancel.is_set():
                        # 2026-10-11 10:52: a cancelled worker retried every
                        # 10 s for the whole match (each attempt cancelled at
                        # once, each superseding the live analysis's call),
                        # and the game plan stayed suspended behind it.
                        raise ValueError("Deck analysis cancelled by a newer analysis")
                    # Skipped while the server is down, or dropped by the
                    # proxy's background lane: nothing failed, try again.
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise ValueError("Model server unavailable for the deck analysis")
                    logger.info("Deck playbook call not made (%s); retrying shortly", str(response)[:120])
                    time.sleep(min(10.0, remaining))
                if not response or is_backend_error_text(response):
                    raise ValueError("Deck analysis backend returned no usable response")
                return response

            if progress:
                progress("discovery")
            notes = complete(_playbook_discovery_prompt(be, outside_match), user_message, discovery=True)
            user_message += _PLAYBOOK_AUDIT_INSTRUCTIONS + notes
            playbook = None
            from arenamcp.deck_strategy import deck_analysis_prompt

            analysis_prompt = deck_analysis_prompt()
            for attempt in range(2):
                if progress:
                    progress("compile")
                response = complete(analysis_prompt, user_message)
                try:
                    playbook = DeckPlaybook.parse(response, catalog, commanders, identity)
                    validate_generated_plan(playbook)
                    validate_caldera_plan(playbook)
                    break
                except (ValueError, TypeError, KeyError) as error:
                    logger.info("Deck playbook validation failed (attempt %d): %s", attempt + 1, error)
                    with self._deck_analysis_lock:
                        if generation == self._deck_analysis_generation:
                            self._deck_analysis_error = str(error)
                    if attempt:
                        raise
                    user_message += (
                        f"\n\nYour previous analysis failed validation: {error}. "
                        "Return the complete corrected JSON, preserving key-card roles, "
                        "commander policies and valid numbered Oracle rule references.\nPrevious response:\n"
                        + response
                    )
            assert playbook is not None
            self._repair_spoken_summary(playbook)
            if preserved_directives:
                from arenamcp.deck_strategy_editor import normalize_user_directives

                playbook.data["user_directives"] = normalize_user_directives(preserved_directives, catalog)
            if game_state.get("arena_deck_id") and not playbook.arena_deck_id:
                playbook.arena_deck_id = str(game_state["arena_deck_id"])
            return playbook
        finally:
            with self._deck_analysis_lock:
                if self._playbook_cancels.get(identity) is cancel:
                    del self._playbook_cancels[identity]
                    self._playbook_cancel_modes.pop(identity, None)
            STRATEGIC_LANE.release(lane)

    @staticmethod
    def _await_model(backend: Any, wanted, deadline: float, *, cancel=None) -> None:
        """Wait (on the analysis worker thread) while the model server is down."""
        announced = False
        while not background_llm_allowed(backend):
            if cancel is not None and cancel.is_set():
                raise ValueError("Deck analysis yielded or was superseded")
            if not wanted():
                raise ValueError("Deck changed during analysis")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ValueError("Model server unavailable for the deck analysis")
            if not announced:
                announced = True
                logger.info("Deck playbook waits for the model server to come back")
            time.sleep(min(2.0, remaining))

    def _publish_playbook(self, playbook, generation: int, start: float, source: str) -> str | None:
        strategy = playbook.render()
        with self._deck_analysis_lock:
            if generation != self._deck_analysis_generation:
                logger.info("Discarded deck analysis after deck/match changed")
                return None
            self._deck_playbook = playbook
            self._deck_strategy = strategy
            self._deck_analysis_error = ""
            mgr = self._ensure_game_plan_mgr()
            if mgr is not None:
                mgr.seed(strategy)
        elapsed = (time.perf_counter() - start) * 1000
        if getattr(playbook, "saved_strategy_sha256", ""):
            source = f"saved strategy {playbook.identity} (SHA-256 {playbook.saved_strategy_sha256})"
        if source == "model":
            logger.info(
                "Deck playbook complete: %.0fms, %d cards, %d mechanisms",
                elapsed,
                len(playbook.catalog),
                len(playbook.data["mechanisms"]),
            )
        else:
            logger.info(
                "Deck playbook reused from %s (no model call): %.0fms, %d cards, %d mechanisms",
                source,
                elapsed,
                len(playbook.catalog),
                len(playbook.data["mechanisms"]),
            )
        return strategy

    def _claim_playbook_run(self, identity: str) -> tuple[threading.Event | None, threading.Event | None]:
        """(our run, None) when this call analyses the deck, (None, running) when another does."""
        with self._deck_analysis_lock:
            running = self._playbook_runs.get(identity)
            if running is not None:
                return None, running
            run = threading.Event()
            self._playbook_runs[identity] = run
            return run, None

    def _finish_playbook_run(self, identity: str, run: threading.Event) -> None:
        with self._deck_analysis_lock:
            if self._playbook_runs.get(identity) is run:
                del self._playbook_runs[identity]
        run.set()

    @staticmethod
    def _playbook_cache_path(identity: str):
        """~/.arenamcp/cache/playbooks/<identity>.json (None for an unusable identity)."""
        if not re.fullmatch(r"[0-9a-f]{16,128}", identity or ""):
            return None
        from arenamcp import logging_config  # read at call time; tests sandbox it

        return logging_config.LOG_DIR / "cache" / "playbooks" / f"{identity}.json"

    @staticmethod
    def _saved_strategy_path(identity: str):
        from arenamcp import logging_config

        if not re.fullmatch(r"[0-9a-f]{16,128}", identity or ""):
            return None
        return logging_config.LOG_DIR / "deck_strategies" / f"{identity}.json"

    def register_strategy_reload_hook(self, callback: Any) -> None:
        """Register a callback invoked when the active deck's strategy is edited live."""
        if callable(callback) and callback not in self._strategy_reload_hooks:
            self._strategy_reload_hooks.append(callback)

    def hot_reload_deck_playbook(self, playbook: Any) -> None:
        """Update cache and live match state immediately after a user strategy edit."""
        identity = getattr(playbook, "identity", "")
        if not identity:
            return
        with self._deck_analysis_lock:
            self._playbook_cache[identity] = (playbook, "idle")
            active_ident = getattr(self._deck_playbook, "identity", "") or self._deck_analysis_identity
            is_active = bool(active_ident and active_ident == identity)
            if is_active:
                strategy = playbook.render()
                self._deck_playbook = playbook
                self._deck_strategy = strategy
                mgr = self._ensure_game_plan_mgr()
                if mgr is not None:
                    mgr.seed(strategy)
                    inv = getattr(mgr, "invalidate_for_strategy_update", None)
                    if callable(inv):
                        inv()
        if is_active:
            for hook in list(getattr(self, "_strategy_reload_hooks", ()) or ()):
                try:
                    hook(playbook)
                except Exception as err:
                    logger.debug("Strategy reload hook failed: %s", err)

    def save_deck_strategy(self, playbook, *, arena_deck_id: str = "") -> None:
        """Keep the Decks window's validated strategy until the player replaces it."""
        if playbook.study_withheld:
            # A temporarily unavailable source must not erase the owner's study.
            return
        if arena_deck_id and not getattr(playbook, "arena_deck_id", ""):
            from dataclasses import replace

            playbook = replace(playbook, arena_deck_id=str(arena_deck_id))
        path = self._saved_strategy_path(playbook.identity)
        if path is None:
            raise ValueError("Cannot save a strategy without an exact deck identity")
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(f".{os.getpid()}.{threading.get_ident()}.tmp")
        try:
            temporary.write_text(json.dumps(playbook.export()), encoding="utf-8")
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)
        with self._deck_analysis_lock:
            self._playbook_cache[playbook.identity] = (playbook, "idle")

    @classmethod
    def read_saved_strategy(cls, identity: str, game_state: dict):
        saved_path = cls._saved_strategy_path(identity)
        if saved_path is not None and saved_path.is_file():
            from arenamcp.deck_strategy import DeckPlaybook

            try:
                raw = saved_path.read_bytes()
                playbook = DeckPlaybook.restore(json.loads(raw), game_state)
                playbook.saved_strategy_sha256 = hashlib.sha256(raw).hexdigest()
                return playbook
            except (ValueError, KeyError, TypeError, OSError) as error:
                logger.warning("Could not load saved deck strategy %s: %s", identity, error)
        return None

    def _cached_playbook(
        self, identity: str, game_state: dict, modes: tuple[str, ...] = _PLAYBOOK_BUILD_MODES
    ):
        """A playbook built earlier for this exact deck (memory, then disk), else None."""
        if not identity:
            return None
        saved_playbook = self.read_saved_strategy(identity, game_state)
        if saved_playbook is not None:
            return saved_playbook
        with self._deck_analysis_lock:
            cached = self._playbook_cache.get(identity)
        if cached is not None:
            cached, built_mode = cached
            if "study" in cached.data:
                return cached.with_current_study(cached.data["study"])
            return cached if built_mode in modes else None
        path = self._playbook_cache_path(identity)
        if path is None or not path.exists():
            return None
        try:
            from arenamcp.deck_strategy import DeckPlaybook

            saved = json.loads(path.read_text(encoding="utf-8"))
            if saved.get("schema") != self._PLAYBOOK_CACHE_SCHEMA:
                raise ValueError("cache schema changed")
            built_mode = saved.get("mode", "match")
            if built_mode not in _PLAYBOOK_BUILD_MODES or saved.get("prompt") != _playbook_prompt_fingerprint(
                built_mode
            ):
                raise ValueError("built with different prompts or build mode")
            if time.time() - float(saved.get("saved_at") or 0) > self._PLAYBOOK_CACHE_MAX_AGE_S:
                raise ValueError("older than 30 days")
            # Revalidates version, deck/commander identity, catalog and evidence.
            playbook = DeckPlaybook.restore(saved["playbook"], game_state)
            from arenamcp.caldera_breaker_strategy import validate_generated_plan as validate_caldera_plan
            from arenamcp.laelia_strategy import validate_generated_plan

            validate_generated_plan(playbook)
            validate_caldera_plan(playbook)
            # A structured study has its own source validation. Preserve it across
            # preparation modes, including when its native evidence is temporarily unavailable.
            if built_mode not in modes and not (playbook.study_withheld or "study" in playbook.data):
                return None
        except Exception as error:
            logger.info("Ignoring cached deck playbook %s: %s", path.name, error)
            return None
        if not playbook.study_withheld:
            with self._deck_analysis_lock:
                self._playbook_cache[identity] = (playbook, built_mode)
        return playbook

    def _store_playbook(self, playbook, mode: str = "match") -> None:
        identity = getattr(playbook, "identity", "")
        if not identity:
            return
        with self._deck_analysis_lock:
            self._playbook_cache[identity] = (playbook, mode)
        path = self._playbook_cache_path(identity)
        if path is None:
            return
        try:
            payload = {
                "schema": self._PLAYBOOK_CACHE_SCHEMA,
                "mode": mode,
                "prompt": _playbook_prompt_fingerprint(mode),
                "saved_at": time.time(),
                "playbook": playbook.export(),
            }
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary = path.with_suffix(f".{os.getpid()}.{threading.get_ident()}.tmp")
            temporary.write_text(json.dumps(payload), encoding="utf-8")
            temporary.replace(path)
        except Exception as error:
            logger.warning("Could not save the deck playbook cache: %s", error)

    @staticmethod
    def _repair_spoken_summary(playbook) -> None:
        """Never speak a placeholder; fall back to the archetype and primary plan."""
        from arenamcp.commentary.overview_quality import PLACEHOLDER, speakable_overview
        from arenamcp.language import is_non_english

        data = playbook.data
        summary = data.get("spoken_summary")
        if is_non_english():
            if isinstance(summary, str) and summary.strip() and not PLACEHOLDER.search(summary):
                return
        if speakable_overview(summary):
            return
        # The archetype is a label; the primary plan must supply a whole sentence.
        # Never make a truncated fragment look complete by appending punctuation.
        label = str(data.get("archetype") or "").strip().rstrip(".")
        plan = str(data.get("primary_plan") or "").strip()
        sentence = re.match(r"^.*?[.!?](?:\s|$)", plan)
        parts = [
            part
            for part in (label + ".", sentence[0].strip() if sentence else "")
            if speakable_overview(part)
        ]
        replacement = " ".join(parts)
        if speakable_overview(replacement):
            data["spoken_summary"] = replacement
        elif parts:
            data["spoken_summary"] = parts[0]
        # Otherwise keep the source for diagnosis; both speech paths reject it.

    @staticmethod
    def _estimate_tokens(text: str) -> int:
        """Rough token estimate for logging: ~4 chars per token.

        OPTIMIZATION: Added for prompt size monitoring.
        """
        return len(text) // 4

    def _remove_reminder_text(self, text: str) -> str:
        """Remove reminder text (text in parentheses) from oracle text."""
        import re

        # Handle nested parens if possible, but simple greedy match usually works for MTG
        # Use simple non-greedy match for multiple parens
        return re.sub(r"\(.*?\)", "", text)

    @staticmethod
    def _clean_oracle_for_prompt(text: str) -> str:
        """Make oracle text safe and compact for the model prompt.

        MTGA-derived oracle text frequently ships raw HTML (``<nobr>``, ``<i>``,
        ``<br>``) and can carry the same ability repeated 2-3x (once raw, once
        ``<nobr>``-wrapped, then raw again), a modal ability together with its
        "•" modes. Strip the tags and drop the repeats so each ability appears
        exactly once and no raw markup leaks into the model input
        (:func:`arenamcp.match_context.oracle_lines`).
        """
        from arenamcp.match_context import oracle_lines

        if not text:
            return text
        return "\n".join(oracle_lines(text))

    @staticmethod
    def _land_has_abilities(oracle_text: str, type_line: str) -> bool:
        """Return True if a land card has any non-trivial abilities.

        Covers activated abilities (``{T}:``, ability costs), triggered
        abilities ("Whenever", "When"), static abilities, and keyword
        abilities like "Landfall" or "Matter."  Basic land reminder text
        (e.g. ``({T}: Add {G}.)``) is ignored.
        """
        # Basic land subtypes have no meaningful abilities beyond the
        # reminder text already stripped by _remove_reminder_text.
        basic_subtypes = {"plains", "island", "swamp", "mountain", "forest"}
        line_lower = type_line.lower()
        if all(sub not in line_lower for sub in basic_subtypes):
            # Non-basic land — it has abilities worth showing
            return True
        # Even a basic land might have been granted extra abilities
        # (e.g. by a spell), so check the oracle for anything beyond
        # simple mana production.
        oracle = oracle_text.lower()
        if "{t}:" not in oracle and "add " not in oracle:
            return False
        # Has some mana ability — check if there's anything beyond
        # the basic "{T}: Add {X}" pattern
        stripped = re.sub(r"\(.*?\)", "", oracle).strip().lower()
        # If after stripping parens there's still non-empty content,
        # the land has abilities beyond the basic reminder.
        tokens = set(stripped.split())
        basic_tokens = {"{t}", ":", "add", "{g}", "{w}", "{u}", "{b}", "{r}", "{c}", "{p}", "{s}"}
        return bool(tokens - basic_tokens)

    @staticmethod
    def _is_impending(card: dict) -> bool:
        """Check if a creature is in impending state (enchantment with time counters).

        When cast with impending, a card enters as an enchantment with time
        counters.  It is NOT a creature until the last counter is removed, so
        it should not be counted as an attacker, blocker, or combat threat.
        """
        counters = card.get("counters", {})
        has_time = any("time" in k.lower() for k in counters) if counters else False
        if not has_time:
            return False
        # Confirm oracle text mentions impending (avoids false positives on
        # other cards with time counters like suspend/vanishing)
        oracle = card.get("oracle_text", "").lower()
        return "impending" in oracle

    @staticmethod
    def _get_cmc(mana_cost: str) -> int:
        """Calculate converted mana cost from a mana cost string like '{1}{W}{W}'."""
        return mana_cost_to_cmc(mana_cost)

    # ------------------------------------------------------------------
    # Helpers extracted from _format_game_context
    # ------------------------------------------------------------------

    def _compute_combat_trade(self, atk: dict, blk: dict) -> tuple[str, bool, bool] | None:
        """Compute the combat trade result between an attacker and a blocker.

        Returns (result_string, atk_dies, blk_dies), or None if the blocker
        cannot legally block the attacker (e.g. flying vs no fly/reach).

        The combat solver resolves the fight, with the keywords each creature
        has now (granted ones too: 2026-10-19 T9, match 6175f002, Momo had
        double strike and lifelink from Practiced Offense and the prompt
        counted neither).
        """
        from arenamcp.combat_solver import _can_block, _has, _has_extended_keyword, _resolve_attacker

        if _has(atk, "menace") or not _can_block(atk, blk):
            return None  # This is a one-blocker example; the group solver handles menace.
        atk_name = atk.get("name", "?")
        atk_pow = atk.get("power") or 0
        atk_tgh = atk.get("toughness") or 0
        blk_name = blk.get("name", "?")
        blk_pow = blk.get("power") or 0
        blk_tgh = blk.get("toughness") or 0
        outcome = _resolve_attacker(atk, [blk])
        atk_dies, blk_dies = outcome.attacker_died, bool(outcome.blockers_died)
        lifelink = f"; {atk_name}'s lifelink gains {outcome.life_gained} life" if outcome.life_gained else ""

        if atk_dies and blk_dies:
            return f"TRADE (both die){lifelink}", True, True
        elif atk_dies:
            blk_left = blk_tgh - atk_pow
            blk_surv = (
                "indestructible"
                if blk_left <= 0 and _has_extended_keyword(blk, "indestructible")
                else f"{blk_left} left"
            )
            return f"{atk_name} dies, {blk_name} lives ({blk_surv})", True, False
        elif blk_dies:
            spill = outcome.damage_through
            trample_note = f", {spill} trample through" if spill > 0 else ""
            atk_left = atk_tgh - blk_pow
            atk_surv = (
                "indestructible"
                if atk_left <= 0 and _has_extended_keyword(atk, "indestructible")
                else f"{atk_left} left"
            )
            return (
                f"{blk_name} dies, {atk_name} lives ({atk_surv}){trample_note}{lifelink}",
                False,
                True,
            )
        else:
            return f"both live{lifelink}", False, False

    def _compute_optimal_blocking_damage(
        self, attackers: list[dict], blockers: list[dict], allowed: dict[int, set[int]] | None = None
    ) -> int:
        """Compute minimum damage through after optimal blocking assignment.

        Each attacker's damage comes from the combat solver (double strike,
        trample over the chosen blocker, combat-damage triggers marked by
        ``combat_strategy.with_hit_bonus``); a menace attacker needs two
        blockers. The biggest hits are blocked first.
        """
        from arenamcp.combat_solver import _can_block_this_attacker, _has, _resolve_attacker

        allowed = allowed or {}
        available_blk = list(blockers)
        damage_through = 0
        unblocked = {id(atk): _resolve_attacker(atk, []).damage_through for atk in attackers}
        for atk in sorted(attackers, key=lambda c: unblocked[id(c)], reverse=True):
            valid = [
                blk
                for blk in available_blk
                if _can_block_this_attacker(atk, blk, allowed.get(blk.get("instance_id")))
            ]
            need = 2 if _has(atk, "menace") else 1
            if len(valid) < need:
                damage_through += unblocked[id(atk)]
                continue
            tough = sorted(valid, key=lambda c: c.get("toughness") or 0, reverse=_has(atk, "trample"))
            chosen = tough[:need]
            for blocker in chosen:
                available_blk.remove(blocker)
            damage_through += _resolve_attacker(atk, chosen).damage_through
        return damage_through

    def _format_legal_moves(self, game_state: dict[str, Any], local_seat: int) -> tuple[list[str], str]:
        """Determine the legal moves and return (valid_moves, valid_moves_str)."""
        pending = game_state.get("pending_decision")
        if pending == "Mulligan":
            return ["KEEP", "MULLIGAN"], "KEEP, MULLIGAN"
        elif pending == "Mulligan Bottom":
            hand_cards = game_state.get("hand", [])
            card_names = [c.get("name", "Unknown") for c in hand_cards]
            return [f"Bottom: {n}" for n in card_names], ", ".join(card_names)
        else:
            legal_provider = get_legal_moves_provider()
            if legal_provider is not None:
                provided = legal_provider(game_state, self._resolve_raw_legal_actions)
                if provided is not None:
                    return provided
            try:
                from arenamcp.rules_engine import RulesEngine

                valid_moves = RulesEngine.get_legal_actions(game_state)

                dec_ctx = game_state.get("decision_context") or {}
                if dec_ctx.get("type") == "casting_time_options":
                    modal_moves = self._resolve_modal_legal_actions(game_state)
                    if modal_moves:
                        valid_moves = modal_moves

                if not valid_moves:
                    return [], 'NONE \u2014 say "pass priority"'
                else:
                    return valid_moves, ", ".join(valid_moves)
            except Exception as e:
                logger.error(f"RulesEngine error: {e}")
                return [], "Error"

    def _resolve_modal_legal_actions(self, game_state: dict[str, Any]) -> list[str]:
        """Resolve modal casting-time entries via any registered extension hook."""
        provider = get_modal_moves_provider()
        if provider is None:
            return []
        return provider(game_state, self._clean_oracle_for_prompt)

    def _format_post_land_planning(
        self,
        game_state: dict[str, Any],
        local_seat: int,
        valid_moves: list[str],
        is_my_turn: bool,
        phase: str,
    ) -> list[str]:
        """Compute post-land-drop planning lines."""
        import re as _re_plan

        from arenamcp.rules_engine import RulesEngine

        lines: list[str] = []
        if self._engine_cast_actions(game_state) is not None:
            return lines
        local_player = next((p for p in game_state.get("players", []) if p.get("is_local")), None)
        lands_played_count = local_player.get("lands_played", 0) if local_player else 0
        current_turn = (game_state.get("turn") or {}).get("turn_number", 0)
        bf = game_state.get("battlefield", [])
        lands_entered_this_turn = sum(
            1
            for c in bf
            if c.get("owner_seat_id") == local_seat
            and c.get("turn_entered_battlefield") == current_turn
            and "land" in (c.get("type_line") or "").lower()
        )
        if lands_entered_this_turn > 0:
            lands_played_count = max(lands_played_count, lands_entered_this_turn)

        _stack = game_state.get("stack", [])
        # recorded game: budget-aware — an unspent extra drop (Icetill
        # Explorer) still unlocks the post-land planning lines.
        has_land_drop = (
            is_my_turn
            and "Main" in phase
            and len(_stack) == 0
            and lands_played_count < land_drop_budget(game_state, local_seat)
        )
        if not (has_land_drop and valid_moves):
            return lines

        hand_cards = game_state.get("hand", [])
        command_cards = [
            c
            for c in game_state.get("command", [])
            if isinstance(c, dict) and c.get("owner_seat_id") == local_seat
        ]
        cur_mana = RulesEngine._count_available_mana(game_state, local_seat)

        hand_lands: dict[str, dict] = {}
        for c in hand_cards:
            if "Land" in c.get("type_line", ""):
                name = c.get("name", "")
                if name not in hand_lands:
                    hand_lands[name] = c

        if not hand_lands:
            return lines

        has_spelunking = any(
            c.get("owner_seat_id") == local_seat and "spelunking" in (c.get("name") or "").lower() for c in bf
        )

        candidate_spells: list[tuple[dict[str, Any], bool]] = []
        for c in hand_cards:
            if "Land" not in c.get("type_line", ""):
                candidate_spells.append((c, False))
        for c in command_cards:
            if "Land" not in c.get("type_line", ""):
                candidate_spells.append((c, True))

        post_land_parts = []
        for land_name, land_card in hand_lands.items():
            land_oracle = land_card.get("oracle_text", "")
            oracle_low = land_oracle.lower()
            enters_tapped = (
                "enters tapped" in oracle_low or "enters the battlefield tapped" in oracle_low
            ) and not has_spelunking

            post_mana = cur_mana if enters_tapped else cur_mana + 1
            land_colors: set[str] = set()
            for color, basic in [
                ("W", "Plains"),
                ("U", "Island"),
                ("B", "Swamp"),
                ("R", "Mountain"),
                ("G", "Forest"),
            ]:
                if basic in land_name or f"{{{color}}}" in land_oracle:
                    land_colors.add(color)
            if "any color" in oracle_low:
                land_colors = {"W", "U", "B", "R", "G"}

            # Pre-compute whether we have any creatures for targeting checks
            my_creatures = [
                c
                for c in bf
                if c.get("owner_seat_id") == local_seat
                and c.get("power") is not None
                and "land" not in c.get("type_line", "").lower()
            ]

            new_casts = []
            for c, is_cmd in candidate_spells:
                cost = c.get("mana_cost", "")
                cmc = RulesEngine._parse_cmc(cost)
                if is_cmd:
                    cmc += c.get("commander_casts", 0) * 2
                if cur_mana < cmc <= post_mana:
                    colored_pips = set(_re_plan.findall(r"\{([WUBRG])\}", cost))
                    existing_colors: set[str] = set()
                    for bf_card in bf:
                        if bf_card.get("owner_seat_id") == local_seat and not bf_card.get("is_tapped"):
                            bf_oracle = bf_card.get("oracle_text", "")
                            bf_name = bf_card.get("name", "")
                            for clr, bsc in [
                                ("W", "Plains"),
                                ("U", "Island"),
                                ("B", "Swamp"),
                                ("R", "Mountain"),
                                ("G", "Forest"),
                            ]:
                                if bsc in bf_name or f"{{{clr}}}" in bf_oracle:
                                    existing_colors.add(clr)
                    available_colors = land_colors | existing_colors
                    if not colored_pips or colored_pips.issubset(available_colors):
                        # Skip spells that need creature targets we don't have
                        c_oracle = (c.get("oracle_text", "") or "").lower()
                        needs_my_creature = (
                            "target creature you control" in c_oracle
                            or "creature you control fights" in c_oracle
                        )
                        if needs_my_creature and not my_creatures:
                            continue
                        name = c.get("name", "?")
                        if is_cmd:
                            name = f"{name} (Commander)"
                        new_casts.append(name)
            if new_casts:
                if len(new_casts) == 1:
                    post_land_parts.append(f"Play {land_name} \u2192 Cast {new_casts[0]}")
                else:
                    post_land_parts.append(
                        f"Play {land_name} \u2192 Cast (choose one: {' or '.join(new_casts)})"
                    )
        if post_land_parts:
            lines.append(f"THEN: {'; '.join(post_land_parts)}")
        return lines

    def _format_casting_time_options(
        self, game_state: dict[str, Any], decision_context: dict[str, Any]
    ) -> list[str]:
        """Format casting-time options with resolved modal option names.

        When bridge actions contain CastingTimeOption entries with choiceKind="modal",
        resolve each option's grpId to a card name so the LLM knows exactly what
        modal_index 0 vs 1 vs 2 means (e.g. "Search library" vs "Proliferate").
        """
        lines: list[str] = []

        modal_options: list[tuple[int, str]] = []
        modal_provider = get_modal_options_provider()
        if modal_provider is not None:
            modal_options = modal_provider(game_state) or []

        if not modal_options:
            # The log's CastingTimeOptionsReq names the modes too (#73).
            from arenamcp.rules_engine import RulesEngine

            for label in RulesEngine.casting_time_option_labels(decision_context):
                mode = re.match(r"Mode (\d+): (.*)", label)
                if mode:
                    modal_options.append((int(mode.group(1)), mode.group(2)))
        if modal_options:
            modal_options.sort(key=lambda x: x[0])
            lines.append(f"!!! DECISION: CHOOSE MODE ({len(modal_options)} options) !!!")
            for opt_idx, label in modal_options:
                lines.append(f"  modal_index={opt_idx}: {label}")
            lines.append("Set modal_index to the number of the best option.")
        else:
            # Fallback: no bridge data, generic casting-time prompt
            lines.append("!!! DECISION: CHOOSE CASTING OPTION !!!")
            lines.append("Evaluate: alternative cost vs normal cost (Foretell, Flashback, Escape)")

        return lines

    def _format_decision_lines(self, game_state: dict[str, Any]) -> list[str]:
        """Format decision context into display lines for the LLM prompt."""
        lines: list[str] = []
        pending_decision = game_state.get("pending_decision")
        decision_context = game_state.get("decision_context")
        if not pending_decision:
            return lines

        if decision_context:
            dec_type = decision_context.get("type", "unknown")
            type_mapper = get_decision_type_mapper()
            if type_mapper is not None:
                dec_type = type_mapper(game_state, dec_type)
            _simple = {
                "mulligan_bottom": lambda ctx: self._format_mulligan_bottom(ctx, game_state),
                "assign_damage": lambda ctx: [
                    "!!! DECISION: ASSIGN COMBAT DAMAGE !!!",
                    "Order: kill most important blocker/attacker first",
                ],
                "order_combat_damage": lambda ctx: [
                    "!!! DECISION: ORDER COMBAT DAMAGE !!!",
                    "Order: prioritize killing the biggest threat",
                ],
                "search": lambda ctx: [
                    f"!!! DECISION: SEARCH LIBRARY for {ctx.get('source_card', 'tutor')} !!!",
                    "Choose: a valid legal card for this tutor. If this is an X-cost creature tutor (e.g. Green Sun's Zenith, Finale of Devastation, Chord of Calling), you may ONLY select a card with CMC <= X. Never propose a card whose CMC exceeds X.",
                ],
                "choose_starting_player": lambda ctx: [
                    "!!! DECISION: PLAY OR DRAW !!!",
                    "Default: CHOOSE PLAY (going first wins significantly more across Constructed, Brawl, and Limited). Only choose Draw if the deck strategy explicitly calls for drawing first.",
                ],
                "explore": lambda ctx: [
                    "!!! DECISION: EXPLORE !!!",
                    "Keep land on top if needed, otherwise bottom for a better draw",
                ],
                "select_replacement": lambda ctx: [
                    "!!! DECISION: ORDER REPLACEMENT EFFECTS !!!",
                    "Choose: apply the replacement that gives most advantage first",
                ],
                "casting_time_options": None,  # Handled below with modal option resolution
                "select_counters": lambda ctx: [
                    "!!! DECISION: SELECT COUNTERS !!!",
                    "Choose: remove least valuable counters, keep most impactful",
                ],
                "order_triggers": lambda ctx: [
                    "!!! DECISION: ORDER TRIGGERED ABILITIES !!!",
                    "Order: resolve most impactful trigger last (it resolves first)",
                ],
                "select_n_group": None,  # Handled below with pile details and polarity
                "select_from_groups": lambda ctx: ["!!! DECISION: SELECT FROM GROUPS !!!"],
                "search_from_groups": lambda ctx: ["!!! DECISION: SEARCH FROM GROUPS !!!"],
                "gather": lambda ctx: ["!!! DECISION: GATHER !!!"],
            }
            if decision_context.get("prompt_choices"):
                # An effect's alternatives named by Arena's prompt text
                # (Perforating Artist: sacrifice / discard / lose 3 life).
                source = decision_context.get("source_card") or "an effect"
                oracle = self._clean_oracle_for_prompt(
                    self._remove_reminder_text(str(decision_context.get("source_oracle_text") or ""))
                ).strip()
                lines.append(f"!!! DECISION: CHOOSE ONE for {source} !!!")
                if oracle:
                    lines.append(f"Source text: {oracle}")
                texts = [
                    str(choice.get("text") or f"Choice #{choice.get('id')}")
                    for choice in decision_context["prompt_choices"]
                ]
                lines.append(f"Options: {', '.join(texts)}")
            elif dec_type == "choose_zone" and decision_context.get("zone_choices"):
                source = decision_context.get("source_card") or "an effect"
                oracle = self._clean_oracle_for_prompt(
                    self._remove_reminder_text(str(decision_context.get("source_oracle_text") or ""))
                ).strip()
                lines.append(f"!!! DECISION: SELECT ZONE(S) for {source} !!!")
                if oracle:
                    lines.append(f"Source text: {oracle}")
                labels = [
                    str(choice.get("label") or f"Zone #{choice.get('id')}")
                    for choice in decision_context["zone_choices"]
                ]
                lines.append(f"Options: {', '.join(labels)}")
            elif dec_type == "select_n_group":
                source = decision_context.get("source_card") or "an effect"
                oracle = self._clean_oracle_for_prompt(
                    self._remove_reminder_text(
                        str(
                            decision_context.get("source_oracle_text")
                            or decision_context.get("source_card_oracle_text")
                            or ""
                        )
                    )
                ).strip()
                prompt_text_str = str(decision_context.get("prompt_text") or "").strip()
                lines.append(f"!!! DECISION: CHOOSE A PILE for {source} !!!")
                if prompt_text_str:
                    lines.append(f"Prompt: {prompt_text_str}")
                if oracle:
                    lines.append(f"Source text: {oracle}")
                oracle_l = oracle.lower()
                prompt_l = prompt_text_str.lower()
                piles_list = [p for p in (decision_context.get("piles") or []) if isinstance(p, dict)]
                all_facedown = bool(piles_list) and all(bool(p.get("is_facedown")) for p in piles_list)
                if "opponent's hand" in prompt_l or ("opponent" in prompt_l and "hand" in prompt_l):
                    lines.append(
                        "Polarity: Opponent receives the pile you choose — pick the WEAKER pile for them."
                    )
                elif (
                    "turn face up" in prompt_l
                    or ("turn" in prompt_l and "face up" in prompt_l)
                    or (all_facedown and "turn a pile of your choice face up" in oracle_l)
                ):
                    lines.append("Polarity: Choose which pile to turn face up.")
                elif "sacrifice" in oracle_l and "pile" in oracle_l:
                    if re.search(
                        r"\b(?:they|each opponent|that opponent|an opponent)\s+sacrifices?\b"
                        r"|\byou choose one of their piles\b",
                        oracle_l,
                    ):
                        lines.append(
                            "Polarity: Opponent sacrifices the chosen pile — pick the pile that hurts them most."
                        )
                    else:
                        lines.append(
                            "Polarity: You SACRIFICE the chosen pile (you KEEP the other pile) — pick the pile you can most afford to lose."
                        )
                elif re.search(
                    r"\b(?:an opponent|defending player|that opponent|target opponent)\s+"
                    r"chooses one of (?:those|the) piles\.\s*"
                    r"(?:put that pile into (?:your|their|its owner's) graveyard|exile that pile)\b",
                    oracle_l,
                ):
                    lines.append(
                        "Polarity: Opponent LOSES the chosen pile (goes to graveyard/exile; opponent gets the other pile) — pick the STRONGER pile to deny."
                    )
                elif re.search(
                    r"\b(?:an opponent|defending player|that opponent|target opponent)\s+"
                    r"chooses one of (?:those|the) piles\b",
                    oracle_l,
                ):
                    lines.append(
                        "Polarity: Opponent receives the pile you choose — pick the WEAKER pile for them."
                    )
                else:
                    lines.append("Polarity: You KEEP the chosen pile — pick the stronger pile.")
                for pile in piles_list:
                    if pile.get("label"):
                        lines.append(f"  - {pile['label']}")
            elif dec_type in _simple and _simple[dec_type] is not None:
                lines.extend(_simple[dec_type](decision_context))
            elif dec_type == "casting_time_options":
                lines.extend(self._format_casting_time_options(game_state, decision_context))
            elif dec_type == "discard":
                lines.append(f"!!! DECISION: DISCARD {decision_context.get('count', 1)} card(s) !!!")
                lines.append("Choose: excess lands > high CMC uncastables > redundant copies")
            elif dec_type == "scry":
                lines.append(f"!!! DECISION: SCRY {decision_context.get('count', 1)} !!!")
                lines.append("Keep: needed lands/threats | Bottom: dead cards")
            elif dec_type == "surveil":
                lines.append(f"!!! DECISION: SURVEIL {decision_context.get('count', 1)} !!!")
                lines.append("Keep: want to draw | Graveyard: synergy or digging")
            elif dec_type == "target_selection":
                lines.append(f"!!! DECISION: TARGET for {decision_context.get('source_card', 'spell')} !!!")
                lines.append(
                    "FIRST decide whether this spell HELPS its target (ramp, "
                    "pump, protection, value auras) or HARMS it (damage, "
                    "destroy, exile, debuff, tax). Helpful effects target "
                    "YOUR permanents (YOURS); harmful ones target the "
                    "opponent's (OPP). For destructive effects (e.g. Cityscape Leveler, "
                    "removal spells, fight spells), ALWAYS target opponent permanents. "
                    "NEVER target your own permanents unless there are zero opponent targets on the board. "
                    "For Auras, apply the enchant restriction. Weigh a benefit to their creature against any independent entry payoff for you."
                )
            elif dec_type == "modal_choice":
                lines.append(
                    f"!!! DECISION: CHOOSE MODE ({decision_context.get('num_options', '?')} options) !!!"
                )
                lines.append("Evaluate: which mode solves current problem best")
            elif dec_type == "declare_attackers":
                legal = self._filter_legal_attacker_names(
                    game_state, decision_context.get("legal_attackers", [])
                )
                lines.append(f"!!! DECISION: DECLARE ATTACKERS ({len(legal)} legal) !!!")
                if legal:
                    lines.append(f"Can attack: {', '.join(legal[:8])}")
                try:
                    local_seat = next(
                        (p.get("seat_id") for p in game_state.get("players", []) if p.get("is_local")),
                        None,
                    )
                    opp_cards = [
                        c for c in game_state.get("battlefield", []) if c.get("owner_seat_id") != local_seat
                    ]
                    lines.extend(self._attack_tax_lines(opp_cards, game_state))
                except Exception:
                    pass
                lines.append("Choose: maximize damage while keeping safe blockers back")
            elif dec_type == "declare_blockers":
                legal = decision_context.get("legal_blockers", [])
                lines.append(f"!!! DECISION: DECLARE BLOCKERS ({len(legal)} legal) !!!")
                if legal:
                    lines.append(f"Can block: {', '.join(legal[:8])}")
                lines.extend(self._format_block_decision_details(game_state, decision_context))
                lines.append("Choose: trade up, double-block threats, protect life total")
                lines.append(
                    'ANSWER FORMAT: name every assignment — "Block [attacker] with '
                    '[blocker]" for each blocker you use — or say "No blocks" with '
                    'the damage you accept. NEVER say "block with X" without naming '
                    "which attacker X blocks."
                )
            elif dec_type == "pay_costs":
                source = decision_context.get("source_card", "spell")
                mana_cost = decision_context.get("mana_cost", "")
                cost_str = f" ({mana_cost})" if mana_cost else ""
                lines.append(f"!!! DECISION: PAY COSTS for {source}{cost_str} !!!")
                if decision_context.get("has_autotap", False):
                    lines.append(
                        "Auto-tap available \u2014 confirm or tap manually for better mana efficiency"
                    )
                else:
                    lines.append("Choose: tap lands that leave best mana open for responses")
            elif dec_type == "distribution":
                source = decision_context.get("source_card") or "effect"
                offer = decision_context.get("distribution_offer")
                if offer:
                    lower, upper = offer["min"], offer["max"]
                    amount = str(upper) if lower == upper else f"{lower} to {upper}"
                    lines.append(
                        f"Distribute {amount} from {source}. Per positive target: {offer['min_per']} to {offer['max_per']}."
                    )
                    board = game_state.get("battlefield") or (game_state.get("zones") or {}).get(
                        "battlefield", []
                    )
                    cards = {c.get("instance_id"): c for c in board}
                    for iid in offer["ids"]:
                        card = cards.get(iid) or {}
                        name = card.get("name") or "Target"
                        controller = card.get("controller_seat_id")
                        seat = f", controlled by seat {controller}" if controller in (1, 2) else ""
                        lines.append(f"  [{iid}] {name}{seat}")
                else:
                    total = decision_context.get("total")
                    amount = str(total) + " " if type(total) is int and total > 0 else ""
                    lines.append(f"Distribute {amount}from {source}.")
                lines.append(
                    "Choose the split using the source effect. Use the offered IDs for same-name targets."
                )
            elif dec_type == "numeric_input":
                source = decision_context.get("source_card", "effect")
                lines.append(
                    f"!!! DECISION: CHOOSE NUMBER for {source} ({decision_context.get('min', 0)}-{decision_context.get('max', '?')}) !!!"
                )
                lines.append("Choose: balance value vs. cost (life, mana, etc.)")
            elif dec_type == "mill":
                lines.append(f"!!! DECISION: MILL {decision_context.get('count', 1)} !!!")
            elif dec_type in ("sacrifice", "exile", "destroy", "return"):
                count = decision_context.get("count", 1)
                opts = decision_context.get("option_cards")
                lines.append(f"!!! DECISION: {dec_type.upper()} {count} !!!")
                if opts:
                    lines.append(f"Options: {', '.join(opts[:8])}")
                _advice = {
                    "sacrifice": "Choose: sacrifice least valuable permanent for the board state",
                    "exile": "Choose: exile least impactful card",
                    "destroy": "Choose: destroy biggest threat on the board",
                    "return": "Choose: return least important permanent",
                }
                lines.append(_advice[dec_type])
            elif dec_type in (
                "choose_creature",
                "choose_land",
                "choose_enchantment",
                "choose_artifact",
                "choose_permanent",
                "choose",
            ):
                count = decision_context.get("count", 1)
                label = dec_type.replace("choose_", "").upper() or "ITEM"
                opts = decision_context.get("option_cards")
                lines.append(f"!!! DECISION: CHOOSE {label} ({count}) !!!")
                if opts:
                    lines.append(f"Options: {', '.join(opts[:8])}")
                lines.append("Choose: pick the option that best advances your game plan")
            elif dec_type == "actions_available":
                lines.append(
                    f"!!! YOUR PRIORITY \u2014 {decision_context.get('num_actions', '?')} legal actions available !!!"
                )
            else:
                lines.append(f"!!! DECISION: {pending_decision} !!!")
        else:
            lines.append(f"!!! DECISION: {pending_decision} !!!")

        if pending_decision == "Mulligan":
            lines.extend(self._format_mulligan_hand(game_state))
        return lines

    def _format_mulligan_bottom(self, context: dict[str, Any], game_state: dict[str, Any]) -> list[str]:
        """London bottoming: the real count (the old formula always said 1) and a land/curve pick."""
        from arenamcp import mulligan_policy

        count = 0
        for spec in (context.get("raw") or {}).get("groupSpecs") or []:
            if isinstance(spec, dict) and "Bottom" in str(spec.get("subZoneType") or ""):
                try:
                    count = max(count, int(spec.get("upperBound") or spec.get("lowerBound") or 0))
                except (TypeError, ValueError):
                    pass
        count = count or mulligan_policy.mulligans_from_state(game_state) or 1
        lines = [
            f"!!! DECISION: MULLIGAN - PUT {count} CARD(S) ON BOTTOM !!!",
            "Keep: lands toward 2-3, cheap castable plays, bombs | Bottom: expensive/uncastable/redundant",
        ]
        hand = [card for card in game_state.get("hand") or [] if isinstance(card, dict)]
        ids = [int(card.get("instance_id") or 0) for card in hand]
        suggested = mulligan_policy.bottom_choice(game_state, ids, count)
        if suggested:
            lines.append("Land/curve suggestion: bottom " + mulligan_policy.card_names(game_state, suggested))
        return lines

    def _format_mulligan_hand(self, game_state: dict[str, Any]) -> list[str]:
        """Mulligan facts: count and resulting hand size, play/draw, per-card castability.

        The old summary gave only land/creature counts and an average CMC, so
        on 2026-10-06 the model called five-drops with Basic landcycling {2}
        "redundant 4-drops" and mulliganed two clear six-card keeps.
        """
        from arenamcp.mulligan_policy import describe

        if not game_state.get("hand"):
            return ["Waiting for hand..."]
        return [
            *describe(game_state, coach=self),
            "Decide: KEEP or MULLIGAN for the hand size you would keep.",
        ]

    def _format_mana_info(
        self, your_cards: list[dict], turn_num: int
    ) -> tuple[list[str], int, dict[str, int]]:
        """Compute mana pool info. Returns (lines, total_mana, mana_pool)."""
        import re

        lines: list[str] = []
        mana_pool = {"W": 0, "U": 0, "B": 0, "R": 0, "G": 0, "C": 0, "Any": 0}
        mana_sources: list[str] = []
        total_mana = 0
        creature_mana_source_count = 0

        for card in your_cards:
            type_line = card.get("type_line", "").lower()
            oracle = card.get("oracle_text", "")
            is_creature = "creature" in type_line
            is_land = "land" in type_line
            has_haste = "haste" in self._remove_reminder_text(oracle).lower()
            is_summoning_sick = (
                is_creature and card.get("turn_entered_battlefield") == turn_num and not has_haste
            )
            has_mana_ability = "add {" in oracle.lower() or "add one mana" in oracle.lower()
            if is_land and not has_mana_ability:
                for basic in ("plains", "island", "swamp", "mountain", "forest"):
                    if basic in type_line:
                        has_mana_ability = True
                        break
            if not card.get("is_tapped"):
                if is_land or (is_creature and has_mana_ability and not is_summoning_sick):
                    total_mana += 1
                    name = card.get("name", "")
                    if is_creature and has_mana_ability and not is_summoning_sick:
                        creature_mana_source_count += 1
                    source_colors: list[str] = []
                    if "Plains" in name or "plains" in type_line or "{W}" in oracle:
                        mana_pool["W"] += 1
                        source_colors.append("W")
                    if "Island" in name or "island" in type_line or "{U}" in oracle:
                        mana_pool["U"] += 1
                        source_colors.append("U")
                    if "Swamp" in name or "swamp" in type_line or "{B}" in oracle:
                        mana_pool["B"] += 1
                        source_colors.append("B")
                    if "Mountain" in name or "mountain" in type_line or "{R}" in oracle:
                        mana_pool["R"] += 1
                        source_colors.append("R")
                    if "Forest" in name or "forest" in type_line or "{G}" in oracle:
                        mana_pool["G"] += 1
                        source_colors.append("G")
                    if "{C}" in oracle:
                        mana_pool["C"] += 1
                        source_colors.append("C")
                    if "any color" in oracle.lower():
                        mana_pool["Any"] += 1
                        source_colors.append("Any")
                    if len(source_colors) > 1:
                        mana_sources.append("/".join(source_colors))
                    elif len(source_colors) == 1:
                        mana_sources.append(source_colors[0])

        mana_bonus_notes: list[str] = []
        for card in your_cards:
            oracle_lower = card.get("oracle_text", "").lower()
            name = card.get("name", "")
            bonus_match = re.search(
                r"whenever you tap a creature for mana,?\s*add an additional \{(\w)\}", oracle_lower
            )
            if bonus_match and creature_mana_source_count > 0:
                bonus_color = bonus_match.group(1).upper()
                bonus_total = creature_mana_source_count
                total_mana += bonus_total
                if bonus_color in mana_pool:
                    mana_pool[bonus_color] += bonus_total
                for _ in range(bonus_total):
                    mana_sources.append(f"+{bonus_color}")
                logger.info(
                    f"Mana bonus from {name}: +{bonus_total} {{{bonus_color}}} ({creature_mana_source_count} creature sources)"
                )
            if "untap" in oracle_lower and (
                "mana value" in oracle_lower or "converted mana cost" in oracle_lower
            ):
                untap_match = re.search(
                    r"(?:mana value|converted mana cost)\s*(\d+)\s*or greater.*untap|cast.*(?:mana value|converted mana cost)\s*(\d+).*untap|untap.*(?:mana value|converted mana cost)\s*(\d+)",
                    oracle_lower,
                )
                if untap_match:
                    threshold = untap_match.group(1) or untap_match.group(2) or untap_match.group(3)
                    mana_bonus_notes.append(
                        f"{name} untaps on MV{threshold}+ cast \u2192 tap again for extra mana"
                    )

        logger.info(f"Mana: {mana_pool} (Total: {total_mana})")
        if mana_sources:
            source_display = " ".join(f"{{{s}}}" if "/" in s else s for s in mana_sources)
            lines.append(f"Mana: {total_mana} (sources: {source_display})")
        else:
            lines.append("Mana: 0")
        for note in mana_bonus_notes:
            lines.append(f"\u26a0\ufe0f {note}")
        return lines, total_mana, mana_pool

    @staticmethod
    def _is_creature_now(card: dict) -> bool:
        current_types = card.get("card_types") or []
        if current_types:
            return any(str(kind).removeprefix("CardType_") == "Creature" for kind in current_types)
        return "creature" in str(card.get("type_line") or "").lower()

    @staticmethod
    def _rules_in_deck_reference(card: dict, game_state: dict[str, Any]) -> bool:
        """Omit repeated rules only when the same text is in the shared prefix.

        "Same" ignores markup and Arena's repeated renderings (the reference
        quotes the card database's text, a zone the bridge's), the way both
        are rendered (:func:`arenamcp.match_context.oracle_lines`).
        """
        if not game_state.get("deck_reference"):
            return False
        catalog = game_state.get("deck_catalog") or {}
        entry = catalog.get(card.get("grp_id")) or catalog.get(str(card.get("grp_id")))
        if not isinstance(entry, dict):
            return False
        quoted = game_state.get("deck_rules_grp_ids")
        if quoted is not None and card.get("grp_id") not in quoted:
            return False  # the reference lists this card by name only
        from arenamcp.card_facts.prompt_render import _normalize_native_text
        from arenamcp.match_context import oracle_lines

        def _comparable_rules(text: Any) -> list[str]:
            cleaned = _normalize_native_text(str(text or ""))
            stripped = re.sub(r"\(.*?\)", "", cleaned)
            return oracle_lines(stripped) or oracle_lines(cleaned)

        card_text = card.get("oracle_text")
        entry_text = entry.get("oracle_text")
        return bool(card_text) and (
            (card.get("modified_name") or card.get("name")) == entry.get("name")
            and _comparable_rules(card_text) == _comparable_rules(entry_text)
        )

    @staticmethod
    def _rules_shown_before(card: dict, shown: set[tuple[str, str]]) -> bool:
        """True for a later copy (same name and rules) on the same side; records a first copy in ``shown``."""
        key = (str(card.get("name") or ""), str(card.get("oracle_text") or ""))
        if not key[1]:
            return False
        if key in shown:
            return True
        shown.add(key)
        return False

    _PT_CHANGE = re.compile(r"\bgets? [+\-−]\d+/[+\-−]\d+")
    STATIC_BUFF_NOTE = " (static P/T buff: already included in the P/T shown)"

    @classmethod
    def _static_pt_buff(cls, oracle: str) -> bool:
        """True when the rules text holds a continuous P/T change (anthem, lord, aura, equipment).

        Arena's P/T for each creature already counts it. 2026-10-19 11:11:35
        (match 115944ce): "Iroh's 4 damage fails to kill the anthemed
        6-toughness Trostani" — a 5/5 that already included Anthem of
        Champions' +1/+1. Triggered, activated and until-end-of-turn changes
        are not continuous and are left alone.
        """
        text = re.sub(r"<[^>]*>", "", oracle or "").lower()
        for sentence in re.split(r"[\n.]", text):
            sentence = sentence.strip()
            if not cls._PT_CHANGE.search(sentence) or "end of turn" in sentence or "this turn" in sentence:
                continue
            if re.match(r"(?:when|whenever|at the beginning|at end)\b", sentence):
                continue
            if ":" in sentence.split(" get")[0]:  # "{2}{R}: ...", "-3: ..." — an activated ability
                continue
            return True
        return False

    @staticmethod
    def _creature_state_note(card: dict, is_local: bool) -> str:
        """What a planner needs to read off a creature line: tapped meaning, marked damage, damage that kills it.

        2026-10-19 (Mono-Red Burn): "[T]" was never explained, so the model
        pumped a Slickshot that had entered tapped "for this turn's combat",
        aimed Lightning Strike at a tapped Virulent Emissary "to clear the
        ground blocker" while its untapped twin blocked, and said Burst
        Lightning's 2 "kills neither Overseer" with Inspiring Overseer a 3/2.
        """
        from arenamcp.play_safety import creature_state_facts

        facts = creature_state_facts(card, mine=is_local)
        parts = (
            [facts["status"]]
            if (card.get("is_tapped") or card.get("is_attacking") or card.get("is_blocking"))
            else []
        )
        if "marked_damage" in facts:
            parts.append(f"{facts['marked_damage']} damage marked")
        dies_to = facts.get("dies_to_damage")
        if isinstance(dies_to, str):
            parts.append("indestructible: damage can't kill it")
        elif dies_to is not None and (not is_local or "marked_damage" in facts):
            # Their creatures always say what kills them; ours only once damaged.
            parts.append(f"dies to {dies_to} damage")
        return f" — {'; '.join(parts)}" if parts else ""

    def _format_board_card(
        self,
        card: dict,
        local_seat: int,
        turn_num: int,
        attachments: dict[int, list[dict]],
        name_counts: Counter,
        name_seen: dict[str, int],
        is_local: bool,
        *,
        for_planner: bool = False,
        rules_in_reference: bool = False,
        display_label: str | None = None,
        game_state: dict[str, Any] | None = None,
        compact_summary: str | None = None,
    ) -> list[str]:
        """Format a single battlefield card into display lines.

        Args:
            for_planner: Rules text remains relevant throughout a permanent's
                lifetime, including static restrictions and attack triggers on
                older permanents. Planner lines also spell out what a
                creature's tapped state and damage mean (_creature_state_note).
            display_label: The name shown instead of "Name #N" (a group of
                identical permanents: "Rabbit ×12 (#1..#12)", ledger #182).
        """
        lines: list[str] = []
        name = card.get("name", "Unknown")
        type_line = card.get("type_line", "").lower()
        current_types = card.get("card_types") or []
        is_creature = self._is_creature_now(card)
        is_land = "land" in type_line

        if display_label is not None:
            display_name = display_label
        elif name_counts[name] > 1:
            name_seen[name] = name_seen.get(name, 0) + 1
            display_name = f"{name} #{name_seen[name]}"
        else:
            display_name = name

        power = card.get("modified_power")
        if power is None:
            power = card.get("power")
        toughness = card.get("modified_toughness")
        if toughness is None:
            toughness = card.get("toughness")
        power_label = power if power is not None else "?"
        toughness_label = toughness if toughness is not None else "?"
        pt = f" {power_label}/{toughness_label}" if is_creature else ""
        if not is_creature and "vehicle" in type_line and card.get("power") is not None:
            pt = f" ({power_label}/{toughness_label} when crewed)"

        flags: list[str] = []
        if not is_creature and not is_land:
            if "equipment" in type_line:
                flags.append("EQUIPMENT")
            elif "artifact" in type_line:
                flags.append("ARTIFACT")
            if "enchantment" in type_line:
                flags.append("ENCHANT")
            if "planeswalker" in type_line:
                flags.append("PW")
        if card.get("is_tapped"):
            flags.append("T")
        if "creature" not in type_line and is_creature:
            flags.append("CREATURE NOW")
        elif current_types and not is_creature and card.get("power") is not None:
            flags.append("NOT A CREATURE")

        inst_id = card.get("instance_id")
        attached = attachments.get(inst_id, [])
        suppressed = printed_abilities_suppressed(card)
        raw_oracle_for_kw = "" if suppressed else card.get("oracle_text") or ""
        if suppressed:
            flags.append("PRINTED ABILITIES LOST")
        keywords = set(printed_combat_keywords(raw_oracle_for_kw))
        if is_creature and is_creature_modified(card, attached=attached):
            keywords |= set(modified_conditional_keywords(raw_oracle_for_kw))
        # Keywords the game object has now, granted ones included (2026-10-19
        # T9, match 6175f002: Momo's double strike and lifelink came from
        # Practiced Offense and the board line showed neither).
        if is_creature:
            keywords |= {str(kw).lower() for kw in card.get("keywords") or ()}
        if "flying" in keywords:
            flags.append("FLY")
        if "reach" in keywords:
            flags.append("RCH")
        if is_local and "haste" in keywords:
            flags.append("HST")
        if "vigilance" in keywords:
            flags.append("VIG")
        if "trample" in keywords:
            flags.append("TRM")
        if "first strike" in keywords:
            flags.append("FS")
        if "deathtouch" in keywords:
            flags.append("DTH")
        if "double strike" in keywords:
            flags.append("DS")
        if "lifelink" in keywords:
            flags.append("LL")
        if "menace" in keywords:
            flags.append("MEN")
        if "indestructible" in keywords:
            flags.append("IND")
        if is_creature and card.get("cant_be_blocked"):
            flags.append("UNBLOCKABLE")
        if is_creature and card.get("turn_entered_battlefield") == turn_num and "haste" not in keywords:
            flags.append("SS")
        elif (
            not is_creature
            and card.get("turn_entered_battlefield") == turn_num
            and (
                "vehicle" in type_line
                or re.search(r"becomes\b[^.\n]*\bcreature\b", card.get("oracle_text") or "", re.I)
            )
        ):
            flags.append("ENTERED THIS TURN — needs haste to attack if animated")
        if self._is_impending(card):
            flags.append("IMPENDING")
        if card.get("is_attacking"):
            atk_target = self._attack_target_label(card, game_state)
            flags.append(f"ATK->{atk_target}" if atk_target else "ATK")
        if card.get("is_blocking"):
            flags.append("BLK")
        if card.get("is_phased_out"):
            flags.append("PHASED OUT")
        if any("doesn't untap" in (a.get("oracle_text") or "").lower() for a in attached):
            flags.append("LOCKED")
        if is_creature and not suppressed:
            unmet_mod = unmet_modified_flag(card, attached=attached)
            if unmet_mod:
                flags.append(unmet_mod)

        obj_kind = card.get("object_kind", "")
        if obj_kind == "TOKEN":
            display_name = f"*{display_name}"
        counters = card.get("counters", {})
        counter_str = ""
        if counters:
            cparts = [f"{cc}{ct.replace('CounterType_', '')[:4]}" for ct, cc in counters.items()]
            counter_str = f" ({','.join(cparts)})"

        flag_str = f" [{','.join(flags)}]" if flags else ""
        state_note = self._creature_state_note(card, is_local) if is_creature and for_planner else ""
        buff_note = self.STATIC_BUFF_NOTE if self._static_pt_buff(raw_oracle_for_kw) else ""
        lines.append(f"  {display_name}{pt}{counter_str}{flag_str}{state_note}{buff_note}")

        raw_oracle = raw_oracle_for_kw
        is_basic_land = is_land and not self._land_has_abilities(raw_oracle, type_line)

        if raw_oracle and not is_basic_land and not rules_in_reference:
            stripped = self._remove_reminder_text(raw_oracle).strip()
            if stripped:
                cleaned = self._clean_oracle_for_prompt(stripped)
                option_gids = set((game_state or {}).get("_option_grp_ids") or ())
                card_gid = card.get("original_grp_id") or card.get("base_grp_id") or card.get("grp_id")
                if for_planner and card_gid not in option_gids:
                    summary = compact_summary
                    if summary is None:
                        try:
                            from arenamcp.card_facts.prompt_render import compact_history_rules

                            summary = compact_history_rules({0: card}, warm=True).get(0, "")
                        except (ImportError, OSError, TypeError, ValueError):
                            summary = ""
                    if summary and len(summary) < len(cleaned):
                        cleaned = summary
                lines.append(f"    {cleaned}")

        for key, label in (("granted_abilities", "Granted"), ("removed_abilities", "Removed")):
            abilities = card.get(key) or []
            if abilities:
                lines.append(f"    {label}: {', '.join(str(ability) for ability in abilities)}")

        if attached:
            for att in attached:
                att_name = att.get("name", "Unknown")
                att_oracle = self._remove_reminder_text(att.get("oracle_text", "")).strip()
                if is_local:
                    att_owner = "OPP" if att.get("owner_seat_id") != local_seat else "YOUR"
                else:
                    att_owner = "YOUR" if att.get("owner_seat_id") == local_seat else "OPP"
                buff_note = (
                    self.STATIC_BUFF_NOTE if self._static_pt_buff(att.get("oracle_text") or "") else ""
                )
                lines.append(f"    >> {att_owner} AURA: {att_name}{buff_note}")
                if att_oracle:
                    lines.append(f"       {self._clean_oracle_for_prompt(att_oracle)}")
        return lines

    # At least this many identical permanents on one side share a line (ledger #182).
    _BOARD_GROUP_MIN = 3

    def _format_board_side(
        self,
        cards: list[dict],
        local_seat: int,
        turn_num: int,
        attachments: dict[int, list[dict]],
        game_state: dict[str, Any],
        *,
        is_local: bool,
        for_planner: bool = False,
    ) -> list[str]:
        """One side of the battlefield, identical permanents as one line (ledger #182).

        Cards are numbered as before ("Rabbit #3"); permanents whose whole
        rendering is the same (P/T, tapped / sick / attacking / blocking flags,
        counters, damage, keywords, attachments, granted abilities and rules
        text), ``_BOARD_GROUP_MIN`` or more of them, are one line at the first
        one's place naming how many and which numbers:
        "*Rabbit ×12 (#1..#12) 1/1". 2026-10-19 match 41b07b15: 23 Soldier
        tokens and 12 Rabbits were 35 near-identical lines.
        """
        option_gids = set((game_state or {}).get("_option_grp_ids") or ())
        compact_board_rules: dict[int, str] | None = None
        if for_planner and cards:
            targets = {
                id(c): c
                for c in cards
                if isinstance(c, dict)
                and c.get("oracle_text")
                and (c.get("original_grp_id") or c.get("base_grp_id") or c.get("grp_id")) not in option_gids
            }
            if targets:
                try:
                    from arenamcp.card_facts.prompt_render import compact_history_rules

                    compact_board_rules = compact_history_rules(targets, warm=True)
                except (ImportError, OSError, TypeError, ValueError):
                    compact_board_rules = {}
            else:
                compact_board_rules = {}

        counts = Counter(c.get("name", "Unknown") for c in cards)
        seen: dict[str, int] = {}
        groups: dict[tuple, list[tuple[dict, int | None]]] = {}
        order: list[tuple[tuple, dict, int | None]] = []
        for card in cards:
            name = card.get("name", "Unknown")
            number = None
            if counts[name] > 1:
                seen[name] = seen.get(name, 0) + 1
                number = seen[name]
            # The card's rendering without its number or rules text: what the model reads of it.
            key_lines = self._format_board_card(
                card, local_seat, turn_num, attachments, Counter(), {}, is_local=is_local,
                for_planner=for_planner, rules_in_reference=True, display_label=str(name),
                game_state=game_state, compact_summary="",
            )  # fmt: skip
            is_opt = (
                card.get("original_grp_id") or card.get("base_grp_id") or card.get("grp_id")
            ) in option_gids
            key = (tuple(key_lines), str(card.get("oracle_text") or ""), bool(for_planner and is_opt))
            groups.setdefault(key, []).append((card, number))
            order.append((key, card, number))
        lines: list[str] = []
        rules_shown: set[tuple[str, str]] = set()
        for key, card, number in order:
            members = groups[key]
            name = str(card.get("name", "Unknown"))
            label = f"{name} #{number}" if number is not None else None
            if len(members) >= self._BOARD_GROUP_MIN:
                if card is not members[0][0]:
                    continue  # shown with the first of its group
                numbers = [n for _card, n in members if n is not None]
                label = f"{name} ×{len(members)}" + (f" ({number_ranges(numbers)})" if numbers else "")
            lines.extend(
                self._format_board_card(
                    card, local_seat, turn_num, attachments, Counter(), {}, is_local=is_local,
                    for_planner=for_planner,
                    rules_in_reference=self._rules_in_deck_reference(card, game_state)
                    or self._rules_shown_before(card, rules_shown),
                    display_label=label,
                    game_state=game_state,
                    compact_summary=None
                    if compact_board_rules is None
                    else compact_board_rules.get(id(card), ""),
                )
            )  # fmt: skip
        return lines

    # Matches attack-tax permanents (Ghostly Prison, Propaganda, War Tax
    # activations aside): "...can't attack you unless their controller pays
    # {2} for each creature...". Arena oracle text encodes costs as {o2}.
    _ATTACK_TAX_RE = re.compile(
        r"can't attack(?: you| you or planeswalkers you control)? unless"
        r".{0,80}?pays?[^.{]*\{o?(\d+)\}",
        re.IGNORECASE | re.DOTALL,
    )

    def _detect_attack_taxes(self, opp_cards: list[dict]) -> list[tuple[str, int]]:
        """Find opponent permanents taxing each attacker, with cost each."""
        taxes: list[tuple[str, int]] = []
        for card in opp_cards:
            oracle = card.get("oracle_text", "") or ""
            m = self._ATTACK_TAX_RE.search(oracle)
            if m:
                try:
                    taxes.append((card.get("name", "Unknown"), int(m.group(1))))
                except ValueError:
                    continue
        return taxes

    def _attack_tax_lines(self, opp_cards: list[dict], game_state: dict[str, Any] | None) -> list[str]:
        """Warning lines when attacking costs extra mana per creature.

        Field report 2026-07-16: opponent had Ghostly Prison and the coach
        advised casting spells until empty, then attacking with six
        creatures — a {12} tax it never counted. This is calculator work,
        not LLM judgment: state the price and the affordable attacker count.
        """
        if game_state is not None and game_state.get("players"):
            from arenamcp.attack_tax import AttackBudget

            budget = AttackBudget(game_state)
            relevant = [t for t in budget.taxes if t.controller != budget.seat]
            if not relevant:
                return []
            costs = [t.amount for t in relevant]
            if any(c is None for c in costs):
                return [
                    "!! ATTACK TAX: public condition or payment is unresolved; "
                    "no free/lethal attack is established."
                ]
            per = sum(costs)
            mana = sum(n for _iid, n, _creature in budget.sources)
            return [
                f"!! ATTACK TAX: {', '.join(t.name for t in relevant)} — attacking the player costs {{{per}}} PER CREATURE.",
                f"   With {mana} supported mana available, at most {mana // per if per else 0} attacker(s) "
                "before excluding their mana taps. BUDGET MANA BEFORE CASTING SPELLS; "
                "non-vigilant attacking mana creatures cannot also pay. Main-phase floating mana clears before combat.",
            ]
        taxes = self._detect_attack_taxes(opp_cards)
        if not taxes:
            return []
        per_attacker = sum(cost for _, cost in taxes)
        names = ", ".join(f"{n} (+{{{c}}} per attacker)" for n, c in taxes)
        lines = [f"!! ATTACK TAX: {names} — attacking costs {{{per_attacker}}} PER CREATURE."]
        if game_state is not None:
            try:
                mana = self._available_mana_now(game_state)
                afford = mana // per_attacker if per_attacker else 0
                lines.append(
                    f"   With {mana} mana available you can pay for at most "
                    f"{afford} attacker(s). BUDGET MANA BEFORE CASTING SPELLS "
                    "if you plan to attack this turn."
                )
            except Exception:
                lines.append(
                    "   Reserve mana for the tax before casting spells if you plan to attack this turn."
                )
        return lines

    @staticmethod
    def _untapped_blocker_line(opp_creatures: list[dict]) -> list[str]:
        """Which of their creatures can block this turn, stated once from the tapped flags.

        2026-10-19 T13 (match 1e4ccb0c): "All opposing creatures are tapped so
        Effigy attacks freely" while Perforating Artist stood untapped; the
        model then declined the pump. The [T] tags were there, unread.
        """
        if not opp_creatures:
            return []

        def describe(card: dict) -> str:
            power = card.get("modified_power")
            power = card.get("power") if power is None else power
            toughness = card.get("modified_toughness")
            toughness = card.get("toughness") if toughness is None else toughness
            pt = f" {power}/{toughness}" if power is not None and toughness is not None else ""
            return f"{card.get('name', '?')}{pt}"

        # Identical bodies once, with a count ("Soldier 1/1 ×23", ledger #182).
        untapped = group_counted(
            describe(c) for c in opp_creatures if not c.get("is_tapped") and not c.get("is_phased_out")
        )
        tapped = group_counted(str(c.get("name", "?")) for c in opp_creatures if c.get("is_tapped"))
        if untapped:
            line = f"Their untapped potential blockers: {', '.join(untapped)}"
            return [line + (f" (tapped, can't block: {', '.join(tapped)})" if tapped else "")]
        all_tapped = all(c.get("is_tapped") for c in opp_creatures)
        everything = " — all of their creatures are tapped" if all_tapped else ""
        return [f"Their untapped potential blockers: NONE{everything}"]

    def _format_attack_combat(
        self,
        your_cards: list[dict],
        opp_cards: list[dict],
        local_player: dict | None,
        opponent_player: dict | None,
        turn_num: int,
        valid_attackers: list[dict],
        game_state: dict[str, Any] | None = None,
        phase: str = "",
    ) -> list[str]:
        """Format the attack-side combat analysis (your turn attacking)."""
        lines: list[str] = []
        your_creatures = [c for c in your_cards if self._is_creature_now(c) and not self._is_impending(c)]
        opp_creatures = [c for c in opp_cards if self._is_creature_now(c) and not self._is_impending(c)]
        currently_attacking = [c for c in your_creatures if c.get("is_attacking")]
        effective_phase = phase or str(((game_state or {}).get("turn") or {}).get("phase") or "")
        if "Combat" in effective_phase and currently_attacking:
            lines.extend(self._untapped_blocker_line(opp_creatures))
            opp_life = opponent_player.get("life_total", 20) if opponent_player else 20
            atk_pwr = sum(
                (c.get("modified_power") if c.get("modified_power") is not None else c.get("power")) or 0
                for c in currently_attacking
            )
            atk_names = [c.get("name", "?") for c in currently_attacking]
            atk_counts = Counter(atk_names)
            atk_seen: dict[str, int] = {}
            atk_details = []
            for c, n in zip(currently_attacking, atk_names, strict=False):
                if atk_counts[n] > 1:
                    atk_seen[n] = atk_seen.get(n, 0) + 1
                    label = f"{n} #{atk_seen[n]}"
                else:
                    label = n
                p = c.get("modified_power")
                p = c.get("power") if p is None else p
                t = c.get("modified_toughness")
                t = c.get("toughness") if t is None else t
                pt = f"{p}/{t}" if isinstance(p, (int, float)) and isinstance(t, (int, float)) else "?/?"
                is_blocked = c.get("is_blocked")
                blk_str = (
                    " (unblocked)" if is_blocked is False else " (blocked)" if is_blocked is True else ""
                )
                atk_details.append(f"{label} {pt}{blk_str}")
            lines.append(
                f"Attacking now: {len(currently_attacking)}cr/{atk_pwr}pwr vs opp {opp_life} life \u2014 "
                f"{', '.join(atk_details)}"
            )
            return lines
        lines.extend(self._attack_tax_lines(opp_cards, game_state))
        lines.extend(self._untapped_blocker_line(opp_creatures))
        if any(
            not isinstance(c.get(stat), (int, float))
            for c in your_creatures + opp_creatures
            for stat in ("power", "toughness")
        ):
            lines.append(
                "Combat estimates unavailable: some creature stats are UNKNOWN, not zero. "
                "Use current rules and Arena's legal combat choices; do not infer that attacking deals no damage."
            )
            return lines
        opp_blockers = [c for c in opp_creatures if not c.get("is_tapped")]
        opp_block_count = len(opp_blockers)
        opp_life = opponent_player.get("life_total", 20) if opponent_player else 20
        your_attack_power = sum(c.get("power") or 0 for c in valid_attackers)
        from arenamcp.attack_tax import AttackBudget

        tax_budget = AttackBudget(game_state or {
            "players": [{**(local_player or {}), "is_local": True}, opponent_player or {}],
            "battlefield": your_cards + opp_cards,
            "turn": {"turn_number": turn_num},
        })  # fmt: skip
        all_payable = tax_budget.player_payment(valid_attackers) is not None

        # recorded game: Tetsuko made four attackers unblockable; the
        # prompt only showed blocks that couldn't happen.
        unblockable = [c for c in valid_attackers if c.get("cant_be_blocked")]
        unblockable_power = sum(c.get("power") or 0 for c in unblockable)

        if valid_attackers:
            lethal = (
                "LETHAL"
                if all_payable
                and (
                    (opp_block_count == 0 and your_attack_power >= opp_life) or unblockable_power >= opp_life
                )
                else f"{opp_block_count}blk"
            )
            attacker_names = [c.get("name", "?") for c in valid_attackers]
            atk_name_counts = Counter(attacker_names)
            atk_name_seen: dict[str, int] = {}
            deduped_names = []
            for n in attacker_names:
                if atk_name_counts[n] > 1:
                    atk_name_seen[n] = atk_name_seen.get(n, 0) + 1
                    deduped_names.append(f"{n} #{atk_name_seen[n]}")
                else:
                    deduped_names.append(n)
            lines.append(
                f"Atk: {len(valid_attackers)}cr/{your_attack_power}pwr vs {lethal} \u2014 can attack: "
                f"{', '.join(group_labels(deduped_names))}"
            )
            if unblockable:
                sources = ", ".join(sorted({str(c["cant_be_blocked"]) for c in unblockable}))
                lines.append(
                    f"Unblockable ({sources}): "
                    + ", ".join(f"{c.get('name', '?')} {c.get('power') or 0}" for c in unblockable)
                    + f" = {unblockable_power} potential damage no blocker can stop"
                    + (" (attack tax must be paid; full selection is not funded)" if not all_payable else "")
                )
            if valid_attackers and opp_blockers:
                # Each distinct line once (ledger #182: 15 attackers into 33 blockers were 528 lines).
                trades = []
                for atk in valid_attackers:
                    if has_combat_keyword(atk, "menace"):
                        lines.append(
                            f"{atk.get('name', '?')} has menace; blocking it requires at least two creatures."
                        )
                        continue
                    for blk in opp_blockers:
                        trade = self._compute_combat_trade(atk, blk)
                        if trade is None:
                            continue
                        result, atk_dies, blk_dies = trade
                        atk_name = atk.get("name", "?")
                        atk_pow = atk.get("power") or 0
                        atk_tgh = atk.get("toughness") or 0
                        blk_name = blk.get("name", "?")
                        blk_pow = blk.get("power") or 0
                        blk_tgh = blk.get("toughness") or 0
                        if atk_dies and blk_dies:
                            display_result = result
                        elif atk_dies:
                            display_result = f"BAD \u2014 {result}"
                        elif blk_dies:
                            display_result = f"GOOD \u2014 {result}"
                        else:
                            display_result = result
                        trades.append(
                            (
                                f"{blk_name} {blk_pow}/{blk_tgh}",
                                blk.get("instance_id") or id(blk),
                                f"{atk_name} {atk_pow}/{atk_tgh}",
                                atk.get("instance_id") or id(atk),
                                display_result,
                            )
                        )
                lines.extend(group_trades(trades))
        else:
            lines.append("Atk: None (T/SS)")

        opp_attack_power = sum(c.get("power") or 0 for c in opp_creatures)
        your_life = local_player.get("life_total", 20) if local_player else 20
        if opp_attack_power > 0:
            non_attackers = [c for c in your_creatures if c not in valid_attackers]
            allout_dmg = self._compute_optimal_blocking_damage(opp_creatures, non_attackers)
            life_after_allout = your_life - allout_dmg
            noatk_dmg = self._compute_optimal_blocking_damage(opp_creatures, your_creatures)
            life_after_noatk = your_life - noatk_dmg
            life_margin = your_life - opp_attack_power
            if life_after_allout <= 0:
                if life_after_noatk > 0:
                    lines.append(
                        f"\u26a0\ufe0f Crackback: opp {opp_attack_power}pwr \u2014 ALL-OUT lethal ({allout_dmg} through vs {your_life} life), but holding all {len(your_creatures)} blockers \u2192 only {noatk_dmg} through \u2192 SAFE at {life_after_noatk} life. Attack selectively!"
                    )
                else:
                    lines.append(
                        f"\u26a0\ufe0f Crackback: opp {opp_attack_power}pwr \u2192 LETHAL even with all {len(your_creatures)} blockers ({noatk_dmg} through vs {your_life} life)! Must race or remove threats!"
                    )
            elif life_margin <= 0:
                if allout_dmg < opp_attack_power and len(non_attackers) > 0:
                    lines.append(
                        f"Crackback: opp {opp_attack_power}pwr, but your {len(non_attackers)} blocker(s) absorb {opp_attack_power - allout_dmg} \u2192 only {allout_dmg} through vs {your_life} life \u2014 {'safe' if life_after_allout > 3 else 'tight'}"
                    )
                else:
                    lines.append(
                        f"Crackback: {opp_attack_power}pwr vs your {your_life} life \u2014 LETHAL if no blockers held!"
                    )
            elif life_margin <= 3:
                lines.append(
                    f"Crackback: {opp_attack_power}pwr vs your {your_life} life \u2014 DANGER (only {life_margin} margin!)"
                )
            else:
                lines.append(f"Crackback: {opp_attack_power}pwr vs your {your_life} life \u2014 safe")

        # Death triggers move life per death in this combat too (ledger #184).
        board_cards = (game_state or {}).get("battlefield") or (your_cards + opp_cards)
        for note in death_trigger_notes(board_cards, (local_player or {}).get("seat_id")):
            lines.append(f"Death trigger: {note}; every trade pays it.")

        # Deterministic attack solver — picks the attacker subset that
        # maximizes expected damage through while surviving worst-case
        # crackback. Surface its pick so the LLM can follow it.
        try:
            from arenamcp.combat_solver import display_deadline, optimal_attacks
            from arenamcp.combat_strategy import combat_choice

            recipient_plan = combat_choice(game_state) if game_state else None
            if recipient_plan is not None:
                lines.append(f"Computed recipient-aware attack: {recipient_plan.explanation}")
                return lines

            opp_next_turn_attackers = [c for c in opp_creatures]
            your_remaining_blockers = [
                c for c in your_creatures if c not in valid_attackers and not c.get("is_tapped")
            ]
            # A main-phase prompt only shows the pick (no attack request pending): big boards
            # get the short deadline instead of 2 s on the decision path (#162/#182).
            # Pass state=game_state (not pre-baked own_tricks) so each attacker subset
            # recomputes available mana without double-counting non-vigilant mana dorks.
            solver_plan = optimal_attacks(
                valid_attackers,
                opp_blockers,
                opp_life,
                your_life,
                opp_next_turn_attackers,
                your_remaining_blockers,
                deadline_s=display_deadline(len(valid_attackers)),
                caller="coach prompt",
                attack_budget=tax_budget,
                state=game_state,
            )
            if solver_plan is not None:
                lines.append(f"Computed optimal attack: {solver_plan.explanation}")
        except Exception as e:
            logger.debug(f"combat solver (attack) failed: {e}")

        return lines

    def _format_block_combat(
        self,
        your_cards: list[dict],
        opp_cards: list[dict],
        local_player: dict | None,
        turn_num: int,
        phase: str,
        _inferred_atk_ids: set[int],
        decision_context: dict[str, Any] | None = None,
        game_state: dict[str, Any] | None = None,
    ) -> list[str]:
        """Format the block-side combat analysis (opponent's turn)."""
        lines: list[str] = []
        ctx = decision_context or {}
        from arenamcp.combat_solver import _has, _resolve_attacker, blocker_options

        raw = ctx.get("raw_blockers")
        current_options = blocker_options(raw or [])
        allowed_map = (
            blocker_options(raw or [], ctx.get("blocker_options"))
            if ctx.get("blocker_options")
            else current_options
        )
        board = game_state or {"battlefield": your_cards + opp_cards}
        attacking = self._current_block_attackers(opp_cards, board, ctx, _inferred_atk_ids, current_options)
        if attacking:
            from arenamcp.combat_strategy import with_hit_bonus

            attacking = with_hit_bonus(attacking, board, (local_player or {}).get("seat_id"))
        your_creatures = [
            c
            for c in your_cards
            if self._is_creature_now(c) and not c.get("is_tapped") and not self._is_impending(c)
        ]
        if ctx.get("type") == "declare_blockers":
            declared = ctx.get("legal_blocker_ids")
            if isinstance(raw, list) or isinstance(declared, list):
                offered_blockers = set(current_options)
                offered_blockers.update(int(bid) for bid in declared or [] if str(bid).isdecimal())
                your_creatures = [c for c in your_creatures if c.get("instance_id") in offered_blockers]
        flyer_blockers = [c for c in your_creatures if _has(c, "flying") or _has(c, "reach")]

        if not attacking:
            return lines

        if any(
            not isinstance(c.get(stat), (int, float))
            for c in attacking + your_creatures
            for stat in ("power", "toughness")
        ):
            lines.append(
                f"Attackers: {', '.join(self._attacker_label_map(attacking, game_state=board).values())}"
            )
            lines.append(
                "Combat estimates unavailable: some creature stats are UNKNOWN, not zero. "
                "Use current rules and Arena's legal blocking choices."
            )
            return lines

        # Each attacker's unblocked damage: double strike twice, plus any
        # combat-damage trigger's extra (2026-10-19 T9, match 6175f002: "take 9"
        # was really 10 from Momo's granted double strike alone).
        def unblocked(card: dict) -> int:
            return _resolve_attacker(card, []).damage_through

        own_perm_by_id = {
            c.get("instance_id"): c
            for c in your_cards
            if isinstance(c, dict) and c.get("instance_id") is not None
        }
        face_attacking = [c for c in attacking if c.get("attack_target_id") not in own_perm_by_id]
        perm_attacking = [c for c in attacking if c.get("attack_target_id") in own_perm_by_id]
        face_flying_atk = [c for c in face_attacking if _has(c, "flying")]
        face_ground_atk = [c for c in face_attacking if not _has(c, "flying")]

        fly_dmg = sum(unblocked(c) for c in face_flying_atk)
        gnd_dmg = sum(unblocked(c) for c in face_ground_atk)
        total_incoming = fly_dmg + gnd_dmg
        your_life = local_player.get("life_total", 20) if local_player else 20

        # Explicit attacker list so the LLM knows exactly which creatures
        # are attacking (avoids confusion with same-named non-attackers),
        # with the combat keywords each has now (granted ones too).
        atk_names_raw = [c.get("name", "?") for c in attacking]
        _atk_counts = Counter(atk_names_raw)
        _atk_seen: dict[str, int] = {}
        atk_labels = []
        for c, n in zip(attacking, atk_names_raw, strict=False):
            p = c.get("power") or 0
            t = c.get("toughness") or 0
            tags = self._combat_keyword_flags(c)
            atk_target = self._attack_target_label(c, board)
            if atk_target:
                tags += f" [-> {atk_target}]"
            if c.get("combat_hit_bonus") and c in face_attacking:
                tags += f" (+{c['combat_hit_bonus']} more if it hits you: its combat-damage trigger)"
            if _atk_counts[n] > 1:
                _atk_seen[n] = _atk_seen.get(n, 0) + 1
                atk_labels.append(f"{n} #{_atk_seen[n]} {p}/{t}{tags}")
            else:
                atk_labels.append(f"{n} {p}/{t}{tags}")
        lines.append(f"Blk: {fly_dmg}fly/{gnd_dmg}gnd dmg | {len(flyer_blockers)}FLY-blk avail")
        lines.append(f"Attackers: {', '.join(group_labels(atk_labels))}")
        life_after_no_blocks = your_life - total_incoming
        if life_after_no_blocks <= 0:
            lines.append(
                f"\u26a0\ufe0f No blocks \u2192 {total_incoming} dmg \u2192 DEAD (from {your_life} life)! Must block!"
            )
        elif perm_attacking and total_incoming == 0:
            lines.append(f"No blocks \u2192 0 dmg to you ({your_life} life)")
        else:
            lines.append(
                f"No blocks \u2192 take {total_incoming} dmg \u2192 {life_after_no_blocks} life remaining"
            )
        if perm_attacking:
            from arenamcp.combat_strategy import loyalty as _walker_loyalty

            dmg_by_perm: dict[int, int] = {}
            for c in perm_attacking:
                tid = c.get("attack_target_id")
                walker_atk = {**c, "combat_hit_bonus": 0} if c.get("combat_hit_bonus") else c
                dmg_by_perm[tid] = dmg_by_perm.get(tid, 0) + unblocked(walker_atk)
            for tid, dmg in dmg_by_perm.items():
                target = own_perm_by_id[tid]
                tname = target.get("name", "Permanent")
                ttype = str(target.get("type_line") or "").lower()
                if "planeswalker" in ttype or "planeswalker" in [
                    str(x).lower() for x in (target.get("card_types") or ())
                ]:
                    loy = _walker_loyalty(target)
                    if loy is not None:
                        if dmg >= loy:
                            lines.append(
                                f"\u26a0\ufe0f Planeswalker under attack: {tname} ({loy} loyalty) faces "
                                f"{dmg} unblocked dmg \u2014 DIES if unblocked!"
                            )
                        else:
                            lines.append(
                                f"Planeswalker under attack: {tname} ({loy} loyalty) faces "
                                f"{dmg} unblocked dmg \u2192 {loy - dmg} loyalty remaining"
                            )
                    else:
                        lines.append(f"Planeswalker under attack: {tname} faces {dmg} unblocked dmg")
                else:
                    lines.append(f"Permanent under attack: {tname} faces {dmg} unblocked dmg")
        if face_flying_atk and not flyer_blockers:
            lines.append(f"\u26a0\ufe0f {fly_dmg} UNBLOCKABLE!")
        dth_atk = [c for c in attacking if _has(c, "deathtouch")]
        if dth_atk:
            lines.append(
                f"\u26a0\ufe0f DEATHTOUCH: {', '.join(c.get('name', '?') for c in dth_atk)} \u2014 any blocker DIES regardless of toughness!"
            )

        damage_through = (
            self._compute_optimal_blocking_damage(face_attacking, your_creatures, allowed_map)
            if face_attacking
            else 0
        )
        life_after_blocks = your_life - damage_through
        if damage_through < total_incoming:
            if any(_has(c, "lifelink") for c in your_creatures):
                lines.append(
                    f"Damage-only block estimate: {damage_through} through; lifelink is evaluated below."
                )
            elif life_after_blocks <= 0:
                lines.append(
                    f"\u26a0\ufe0f Best blocks \u2192 take {damage_through} dmg \u2192 DEAD (from {your_life} life)! Not enough blockers!"
                )
            else:
                lines.append(f"Best blocks \u2192 take {damage_through} dmg \u2192 {life_after_blocks} life")
        else:
            life_after_blocks = life_after_no_blocks

        if your_creatures and attacking:
            trades = []  # each distinct line once (ledger #182)
            for atk in attacking:
                if _has(atk, "menace"):
                    lines.append(
                        f"{atk.get('name', '?')} has menace; blocking it requires at least two creatures."
                    )
                    continue
                for blk in your_creatures:
                    offered = allowed_map.get(blk.get("instance_id"))
                    if offered is not None and atk.get("instance_id") not in offered:
                        continue
                    trade = self._compute_combat_trade(atk, blk)
                    if trade is None:
                        continue
                    result, _atk_dies, _blk_dies = trade
                    atk_name = atk.get("name", "?")
                    atk_pow = atk.get("power") or 0
                    atk_tgh = atk.get("toughness") or 0
                    blk_name = blk.get("name", "?")
                    blk_pow = blk.get("power") or 0
                    blk_tgh = blk.get("toughness") or 0
                    trades.append(
                        (
                            f"{blk_name} {blk_pow}/{blk_tgh}",
                            blk.get("instance_id") or id(blk),
                            f"{atk_name} {atk_pow}/{atk_tgh}",
                            atk.get("instance_id") or id(atk),
                            result,
                        )
                    )
            lines.extend(group_trades(trades))

        attacking_ids = {c.get("instance_id") for c in attacking}
        opp_non_attacking = [
            c
            for c in opp_cards
            if self._is_creature_now(c)
            and c.get("instance_id") not in attacking_ids
            and not self._is_impending(c)
        ]
        opp_next_turn_power = sum(unblocked(c) for c in attacking) + sum(
            _resolve_attacker(c, []).damage_through for c in opp_non_attacking
        )

        # Death triggers move life per death (ledger #184, match 4d934402 T11:
        # two Rabbit trades into Vein Ripper cost 8 life and gave them 8).
        board_cards = (game_state or {}).get("battlefield") or (your_cards + opp_cards)
        for note in death_trigger_notes(board_cards, (local_player or {}).get("seat_id")):
            lines.append(f"Death trigger: {note}; every block that kills or loses a creature pays it.")

        # Deterministic block solver — grounds the LLM in the actual
        # material/life outcome of every legal block assignment rather
        # than letting it guess. The LLM should follow this unless it
        # has a specific reason (e.g. a combat trick in hand).
        solver_plan = None
        try:
            from arenamcp.combat_solver import (
                attacking_trick_exposure,
                combat_resource_roles,
                mana_spending_restriction,
                optimal_blocks,
            )

            usable_blockers = your_creatures
            from arenamcp.combat_recovery import CombatRecovery

            recovery = CombatRecovery(game_state or {})
            # The attacker's open mana and hand price a trick after blocks (#74:
            # 2026-10-19 T13 match abde2a07, a zero-slack triple block into two
            # open mana met Scarblade's Malice and lost all three blockers).
            exposure = attacking_trick_exposure(game_state)
            # Their engines are worth what they do each turn, not a flat +3 a role (#172, #132):
            # the solver's value table reads ``_engine_value``.
            from arenamcp.board_model import engine_facts

            engines_by_id = engine_facts(game_state) if game_state else {}
            if engines_by_id:
                attacking = [
                    {**c, "_engine_value": engines_by_id[iid]["_engine_value"]}
                    if (iid := c.get("instance_id")) in engines_by_id
                    else c
                    for c in attacking
                ]
                face_attacking = [c for c in attacking if c.get("attack_target_id") not in own_perm_by_id]
            from arenamcp.combat_solver import own_combat_tricks

            own_tricks = own_combat_tricks(game_state) if game_state else ()
            solver_plan = (
                optimal_blocks(
                    face_attacking,
                    usable_blockers,
                    your_life,
                    blocker_allowed_attackers=allowed_map or None,
                    recovery_credit=recovery.credit if recovery.commanders else None,
                    trick_exposure=exposure,
                    own_tricks=own_tricks or None,
                )
                if face_attacking
                else None
            )
            if perm_attacking and usable_blockers:
                from arenamcp.combat_solver import _can_block
                from arenamcp.combat_strategy import walker_saving_blocks

                cards_by_id = {
                    c.get("instance_id"): c
                    for c in board_cards
                    if isinstance(c, dict) and c.get("instance_id") is not None
                }
                base_assign = dict(solver_plan.assignments) if solver_plan is not None else {}
                w_legal = allowed_map or {
                    c["instance_id"]: {
                        a["instance_id"]
                        for a in attacking
                        if a.get("instance_id") is not None and _can_block(a, c)
                    }
                    for c in usable_blockers
                    if c.get("instance_id") is not None
                }
                walker_adds = walker_saving_blocks(
                    attacking,
                    usable_blockers,
                    base_assign,
                    w_legal,
                    cards_by_id,
                    (local_player or {}).get("seat_id"),
                    own_commanders=set((local_player or {}).get("commander_ids") or ()),
                )
                if walker_adds:
                    save_parts = [
                        f"{cards_by_id.get(b, {}).get('name', 'Creature')} blocks "
                        f"{cards_by_id.get(a, {}).get('name', 'Attacker')} to save "
                        f"{cards_by_id.get(cards_by_id.get(a, {}).get('attack_target_id'), {}).get('name', 'planeswalker')}"
                        for b, a in walker_adds.items()
                    ]
                    lines.append("Recommended planeswalker-saving blocks: " + "; ".join(save_parts))
            if solver_plan is not None:
                life_after_blocks = your_life - solver_plan.net_life_lost
                lines.append(f"Computed optimal blocks: {solver_plan.explanation}")
                if solver_plan.trick_rejected:
                    lines.append(
                        f"Trick risk: rejected {solver_plan.trick_rejected}. An attack into more untapped "
                        "blockers than it can survive, with mana open, usually has the trick; above lethal "
                        "range take the hit or block with one creature rather than risk two or more."
                    )
                elif solver_plan.trick_risk:
                    lines.append(
                        f"Trick risk: {solver_plan.trick_risk}. Still the computed line: the alternatives "
                        "cost more here."
                    )
                lines.append(
                    "This search prices immediate combat plus supported, affordable commander entry "
                    "recovery below. Future resources are discounted and the full recast cost is charged. "
                    "It does not simulate all triggers or intervening plays. Check the deck's conditional "
                    "rules, hand and timing before deviating from the resulting resource comparison."
                )
                lines.append(
                    f"Recommended blocks leave {your_life - solver_plan.net_life_lost} life "
                    f"after {solver_plan.damage_through} combat damage, "
                    f"{solver_plan.blocker_life_gained} lifelink gain and {solver_plan.death_drain:+d} death-trigger loss. "
                    "Nonlethal damage still costs life; compare a single expendable blocker "
                    "with taking the hit, and account for the next attack."
                )
                lines.extend(f.explanation for f in recovery.forecasts(solver_plan.blockers_lost_ids))
                lines.extend(_gang_block_lines(attacking, usable_blockers, allowed_map, engines_by_id))
                resource_creatures = [
                    f"{card.get('name', '?')} ({', '.join(combat_resource_roles(card))})"
                    for card in usable_blockers
                    if combat_resource_roles(card)
                ]
                if resource_creatures:
                    lines.append(
                        "Resource creatures: "
                        + "; ".join(resource_creatures)
                        + ". Their value is not just power/toughness. Compare taking nonlethal damage "
                        "against losing future mana/cards and the ability to rebuild next turn. "
                        "Solver valuations are approximate; consider the hand and synergies."
                    )
                for card in usable_blockers:
                    restriction = mana_spending_restriction(card)
                    if restriction:
                        lines.append(f"Mana restriction — {card.get('name', '?')}: {restriction}.")
        except Exception as e:
            logger.debug(f"combat solver (blocks) failed: {e}")

        if 0 < life_after_blocks <= opp_next_turn_power:
            warning = (
                f"\u26a0\ufe0f Next turn: opp can attack for up to {opp_next_turn_power}pwr \u2014 "
                f"LETHAL if you're at {life_after_blocks} life after this combat!"
            )
            # 2026-10-19 T9 (match 6175f002): "Preserve blockers!" talked the
            # model out of the chump that was the survival line (the lethal
            # block guard had to put it back). When the computed blocks block
            # and not blocking leaves us within reach, blocking IS the line.
            if (
                solver_plan is not None
                and solver_plan.assignments
                and solver_plan.damage_through < total_incoming
                and life_after_no_blocks <= opp_next_turn_power
            ):
                warning += " Not blocking is worse: follow the computed blocks."
            else:
                warning += " Preserve blockers!"
            lines.append(warning)

        from arenamcp.commander_combat import commander_block_context

        lines.extend(
            commander_block_context(
                game_state
                or {"players": [local_player] if local_player else [], "battlefield": your_cards + opp_cards},
                ctx,
            )
        )
        return lines

    def _check_castability(
        self,
        type_line: str,
        cost: str,
        cmc: int,
        reqs: dict[str, int],
        total_mana: int,
        mana_pool: dict[str, int],
        can_play_land: bool,
    ) -> str:
        """Determine castability status string for a hand card."""
        if "land" in type_line:
            return "LAND" if can_play_land else "HOLD"
        elif total_mana >= cmc:
            color_ok = all(
                mana_pool.get(c, 0) + mana_pool.get("Any", 0) >= reqs[c] for c in "WUBRGC" if reqs[c] > 0
            )
            if color_ok:
                return "OK"
            missing_pips = "".join(
                f"{{{c}}}" * max(0, reqs[c] - mana_pool.get(c, 0) - mana_pool.get("Any", 0))
                for c in "WUBRGC"
                if reqs[c] > 0
            )
            return f"NEED:{missing_pips}" if missing_pips else f"NEED:{max(1, cmc - total_mana)}"
        else:
            missing_pips = "".join(
                f"{{{c}}}" * max(0, reqs[c] - mana_pool.get(c, 0) - mana_pool.get("Any", 0))
                for c in "WUBRGC"
                if reqs[c] > 0
            )
            generic_short = cmc - total_mana
            return f"NEED:{generic_short}+{missing_pips}" if missing_pips else f"NEED:{generic_short}"

    def _analyze_removal(
        self,
        oracle_lower: str,
        opp_creatures: list[dict],
        opp_nonland: list[dict],
        all_creatures: list[dict],
        battlefield: list[dict],
        card_name: str,
        no_target_card_names: set[str],
    ) -> str:
        """Analyze removal capabilities of a card. Mutates no_target_card_names."""
        import re

        removal_info = ""
        damage_match = re.search(r"deals?\s+(\d+)\s+damage", oracle_lower)
        minus_match = re.search(r"gets?\s+(-\d+)/(-\d+)", oracle_lower)
        is_destroy_creature = "destroy target creature" in oracle_lower
        is_exile_creature = "exile target creature" in oracle_lower
        # "destroy target creature or enchantment" / "or planeswalker" — broader than just creature
        is_destroy_creature_or = is_destroy_creature and (
            "or enchantment" in oracle_lower or "or planeswalker" in oracle_lower
        )
        is_exile_creature_or = is_exile_creature and (
            "or enchantment" in oracle_lower or "or planeswalker" in oracle_lower
        )
        is_destroy_permanent = (
            "destroy target permanent" in oracle_lower or "destroy target nonland permanent" in oracle_lower
        )
        is_destroy_art_ench = (
            "destroy target artifact" in oracle_lower
            or "destroy target enchantment" in oracle_lower
            or "naturalize" in oracle_lower
        )
        is_exile_permanent = (
            "exile target permanent" in oracle_lower
            or "exile target nonland permanent" in oracle_lower
            or "exile target artifact" in oracle_lower
            or "exile target enchantment" in oracle_lower
        )
        is_bounce_creature = "return target creature" in oracle_lower or (
            "put target creature" in oracle_lower and "top" in oracle_lower
        )
        is_bounce_permanent = (
            "return target nonland permanent" in oracle_lower or "return target permanent" in oracle_lower
        )

        if not (
            damage_match
            or minus_match
            or is_destroy_creature
            or is_exile_creature
            or is_destroy_permanent
            or is_destroy_art_ench
            or is_exile_permanent
            or is_bounce_creature
            or is_bounce_permanent
        ):
            return removal_info

        if is_bounce_creature or is_bounce_permanent:
            removal_info = " [RM:bounce]"
        elif is_destroy_permanent or is_exile_permanent:
            removal_info = " [RM:perm]"
        elif is_destroy_creature_or or is_exile_creature_or:
            removal_info = " [RM:creat/ench]"
        elif is_destroy_art_ench:
            removal_info = " [RM:art/ench]"
        elif is_destroy_creature or is_exile_creature:
            removal_info = " [RM:creat]"
        elif damage_match:
            removal_info = f" [RM:<={int(damage_match.group(1))}T]"
        elif minus_match:
            removal_info = f" [RM:<={abs(int(minus_match.group(2)))}T]"

        # Creature-removal value is not target legality (#330). Player burn,
        # untargeted damage, optional targets and modal spells cannot be
        # declared uncastable from an empty opposing-creature pool. Arena's
        # current menu remains authoritative (including player protection).
        if damage_match and (
            not re.search(r"\btarget\b", oracle_lower)
            or re.search(r"\b(?:any target|target (?:player|opponent)|planeswalker|battle)\b", oracle_lower)
            or any(text in oracle_lower for text in ("choose ", "up to", "you may"))
        ):
            return removal_info

        if damage_match:
            # Unrestricted creature damage can also target our own creatures;
            # lack of an opposing victim alone does not prove NO TARGETS.
            if "target creature" not in oracle_lower:
                return removal_info  # unsupported restrictions: do not invent legality
            target_pool = opp_creatures if "opponent controls" in oracle_lower else all_creatures
        elif is_bounce_creature:
            target_pool = all_creatures
        elif is_bounce_permanent:
            target_pool = [c for c in battlefield if "land" not in c.get("type_line", "").lower()]
        elif is_destroy_creature_or or is_exile_creature_or:
            # "destroy target creature or enchantment" — check opponent creatures + enchantments
            target_pool = opp_creatures + [
                c
                for c in opp_nonland
                if "enchantment" in c.get("type_line", "").lower()
                or "planeswalker" in c.get("type_line", "").lower()
            ]
        elif is_destroy_creature or is_exile_creature:
            target_pool = opp_creatures
        elif "nonland" in oracle_lower or is_destroy_permanent or is_exile_permanent:
            target_pool = opp_nonland
        elif is_destroy_art_ench:
            target_pool = [
                c
                for c in opp_nonland
                if any(t in c.get("type_line", "").lower() for t in ["artifact", "enchantment"])
            ]
        else:
            target_pool = opp_creatures

        mv_match = re.search(r"mana value (\d+) or less", oracle_lower)
        if mv_match and target_pool:
            mv_limit = int(mv_match.group(1))
            target_pool = [c for c in target_pool if self._get_cmc(c.get("mana_cost", "")) <= mv_limit]

        if not target_pool:
            removal_info += " [NO TARGETS]"
            no_target_card_names.add(card_name)
        return removal_info

    def _format_hand_cards(
        self,
        game_state: dict[str, Any],
        local_seat: int,
        total_mana: int,
        mana_pool: dict[str, int],
        opp_cards: list[dict],
        battlefield: list[dict],
        is_my_turn: bool,
        phase: str,
        turn_num: int,
        valid_moves: list[str],
    ) -> tuple[list[str], set[str], set[str]]:
        """Format the hand section. Returns (lines, no_target_card_names, uncastable_card_names)."""
        import re

        lines: list[str] = []
        no_target_card_names: set[str] = set()
        uncastable_card_names: set[str] = set()
        hand = game_state.get("hand", [])
        lines.append("")
        lines.append(
            "HAND (incomplete; these are only known cards, do not infer missing cards or no options):"
            if game_state.get("hand_complete") is False
            else "HAND:"
        )

        from arenamcp.combat_keywords import is_creature_now

        opp_creatures = [c for c in opp_cards if is_creature_now(c) and not self._is_impending(c)]
        opp_nonland = [c for c in opp_cards if "land" not in c.get("type_line", "").lower()]
        all_creatures = [c for c in battlefield if is_creature_now(c) and not self._is_impending(c)]

        if not hand:
            lines.append("  (empty)")
            return lines, no_target_card_names, uncastable_card_names

        local_player = next((p for p in game_state.get("players", []) if p.get("is_local")), None)
        lands_played = local_player.get("lands_played", 0) if local_player else 0
        stack = game_state.get("stack", [])
        # recorded game: budget-aware — extra-drop grants (Icetill Explorer)
        # keep hand lands marked LAND past the first drop instead of HOLD.
        can_play_land = (
            lands_played < land_drop_budget(game_state) and is_my_turn and "Main" in phase and len(stack) == 0
        )
        hand_name_counts = Counter(c.get("name", "Unknown") for c in hand)
        hand_name_seen: dict[str, int] = {}
        hand_rules_shown: set[tuple[str, str]] = set()
        engine_casts = self._engine_cast_actions(game_state)

        for card in hand:
            name = card.get("name", "Unknown")
            cost = card.get("mana_cost", "")
            type_line = card.get("type_line", "").lower()
            oracle_text = card.get("oracle_text", "")
            oracle_lower = oracle_text.lower()
            is_instant = "instant" in type_line or "flash" in oracle_lower
            timing = "I" if is_instant else "S"

            cmc = 0
            reqs = {"W": 0, "U": 0, "B": 0, "R": 0, "G": 0, "C": 0}
            cost_known = cost is not None
            if cost is None:
                cost = ""
            elif cost:
                generic = re.findall(r"\{(\d+)\}", cost)
                cmc += sum(int(g) for g in generic)
                for color in "WUBRGC":
                    count = len(re.findall(rf"\{{{color}\}}", cost))
                    reqs[color] += count
                    cmc += count
                hybrid = re.findall(r"\{[^}]+/[^}]+\}", cost)
                cmc += len(hybrid)

            matching_casts = []
            if engine_casts is not None and "land" not in type_line:
                matching_casts = [
                    action
                    for action in engine_casts
                    if (
                        action.get("instanceId") == card.get("instance_id")
                        if action.get("instanceId")
                        else action.get("grpId") and action.get("grpId") == card.get("grp_id")
                    )
                ]
                if any(has_autotap_solution(action) for action in matching_casts):
                    castable = "OK"
                else:
                    castable = "CANNOT AUTO-PAY" if matching_casts else "NOT AVAILABLE"
            else:
                castable = self._check_castability(
                    type_line, cost, cmc, reqs, total_mana, mana_pool, can_play_land
                )
            # Task 11: no cost fact -> no castability fact. A fabricated
            # zero-CMC made non-lands render "[OK]" (and X-spells "[OK,X=0]")
            # from absent data; the presence of the card still shows in the
            # Legal menu, which is the authority for what is castable.
            if engine_casts is None and not cost_known and "land" not in type_line:
                castable = "CAST?"

            # Track cards the player can't afford so they're filtered from Legal
            if castable.startswith("NEED"):
                uncastable_card_names.add(name)

            # Flag X-cost spells where X would be 0 — usually worthless
            has_x = "{X}" in cost or "{x}" in cost
            if engine_casts is None and has_x and "land" not in type_line:
                non_x_cost = cmc  # cmc already excludes X (parsed from {digit} and {color})
                x_value = max(0, total_mana - non_x_cost)
                if castable == "OK" and x_value == 0:
                    castable = "OK,X=0"

            is_aura = "aura" in type_line and "enchantment" in type_line
            # A later triggered ability has separate targets from casting the Aura.
            removal_info = (
                ""
                if is_aura
                else self._analyze_removal(
                    oracle_lower,
                    opp_creatures,
                    opp_nonland,
                    all_creatures,
                    battlefield,
                    name,
                    no_target_card_names,
                )
            )

            # Detect spells that require creatures we don't have
            # Sagas are exempt: Chapter I typically creates tokens or has
            # non-targeted effects, so casting is still valuable even when
            # later chapters need "target creature you control".
            is_saga = "saga" in type_line
            if "land" not in type_line and "creature" not in type_line and not is_saga and not is_aura:
                my_creatures = [
                    c
                    for c in battlefield
                    if c.get("owner_seat_id") == local_seat
                    and c.get("power") is not None
                    and "land" not in c.get("type_line", "").lower()
                ]
                needs_my_creature = (
                    "target creature you control" in oracle_lower
                    or "creature you control fights" in oracle_lower
                )
                if needs_my_creature and not my_creatures:
                    removal_info += " [NO TARGETS]"
                    no_target_card_names.add(name)

            if is_aura:
                from arenamcp.target_effects import aura_entry_payoff, creature_aura_hosts, offered_target_ids

                hosts = creature_aura_hosts(card, battlefield, local_seat)
                if hosts == [] and any(offered_target_ids(action) for action in matching_casts):
                    removal_info += " [Arena offers a target outside the current board snapshot]"
                elif hosts == []:
                    removal_info += " [NO TARGETS]"
                    no_target_card_names.add(name)
                elif hosts and all(
                    c.get("controller_seat_id", c.get("owner_seat_id")) not in (None, local_seat)
                    for c in hosts
                ):
                    removal_info += " [only opposing creature candidates]"
                    payoff = aura_entry_payoff(card)
                    if payoff:
                        removal_info += f" [on entry: {payoff}; weigh against enchanting their creature]"

            is_basic_land = "land" in type_line and (
                "basic" in type_line or name in ["Plains", "Island", "Swamp", "Mountain", "Forest"]
            )
            oracle_stripped = self._remove_reminder_text(oracle_text) if oracle_text else ""
            # Rules once per card: the deck reference quotes every card seen
            # this game, hand included, and a second copy repeats the first.
            rules_key = (name, oracle_stripped)
            show_oracle = (
                bool(oracle_text)
                and not is_basic_land
                and rules_key not in hand_rules_shown
                and not self._rules_in_deck_reference(card, game_state)
            )
            if show_oracle:
                hand_rules_shown.add(rules_key)

            type_tag = ""
            if "creature" not in type_line and "land" not in type_line:
                if "enchantment" in type_line and "aura" in type_line:
                    type_tag = " (AURA)"
                elif "enchantment" in type_line:
                    type_tag = " (ENCHANT)"
                elif "equipment" in type_line:
                    type_tag = " (EQUIP)"
                elif "artifact" in type_line:
                    type_tag = " (ART)"
                elif "planeswalker" in type_line:
                    type_tag = " (PW)"

            if hand_name_counts[name] > 1:
                hand_name_seen[name] = hand_name_seen.get(name, 0) + 1
                display_name = f"{name} #{hand_name_seen[name]}"
            else:
                display_name = name

            lines.append(f"  {display_name}{type_tag} {cost} [{timing},{castable}]{removal_info}")
            if show_oracle:
                lines.append(f"    {self._clean_oracle_for_prompt(oracle_stripped)}")
        return lines, no_target_card_names, uncastable_card_names

    @staticmethod
    def _stack_target_name_map(game_state: dict[str, Any]) -> dict[int, str]:
        """instance_id -> display name across every zone we can see.

        Used to turn a stack object's ``targeting`` instance ids into card
        names. Deliberately conservative: ids we cannot resolve render as
        ``#<id>`` rather than being guessed at as players, because a
        mislabelled target ("targets you" when it targets a creature) is
        strictly worse for the model than an opaque one.
        """
        names: dict[int, str] = {}
        for zone in ("battlefield", "stack", "graveyard", "hand", "exile", "command"):
            for card in game_state.get(zone) or []:
                if not isinstance(card, dict):
                    continue
                try:
                    iid = int(card.get("instance_id"))
                except (TypeError, ValueError):
                    continue
                name = card.get("modified_name") or card.get("name")
                if name:
                    names[iid] = str(name)
        return names

    @staticmethod
    def _coerce_nonbool_int(val: Any) -> int | None:
        if isinstance(val, bool) or val is None:
            return None
        if isinstance(val, int):
            return val
        if isinstance(val, str):
            text = val.strip()
            if text and (text.isdigit() or (text[0] == "-" and text[1:].isdigit())):
                try:
                    return int(text)
                except ValueError:
                    return None
        return None

    @classmethod
    def _iter_stack_annotations(cls, obj: dict[str, Any], game_state: dict[str, Any]) -> list[dict[str, Any]]:
        anns: list[dict[str, Any]] = []
        raw_obj_anns = obj.get("annotations")
        if isinstance(raw_obj_anns, list):
            anns.extend(a for a in raw_obj_anns if isinstance(a, dict))
        iid = cls._coerce_nonbool_int(obj.get("instance_id"))
        if iid is not None:
            for ann in game_state.get("annotations") or ():
                if not isinstance(ann, dict):
                    continue
                affected = ann.get("affectedIds") or ann.get("affected_ids") or ()
                affector = cls._coerce_nonbool_int(ann.get("affectorId", ann.get("affector_id")))
                if affector == iid or any(cls._coerce_nonbool_int(x) == iid for x in affected):
                    anns.append(ann)
        return anns

    @classmethod
    def _extract_stack_x_value(cls, obj: dict[str, Any], game_state: dict[str, Any]) -> int | None:
        x_keys = ("x_value", "xValue", "chosen_x", "chosenX", "value_x", "valueX", "X")
        containers: list[dict[str, Any]] = [obj]
        for sub_key in ("details", "metadata", "casting_details"):
            sub = obj.get(sub_key)
            if isinstance(sub, dict):
                containers.append(sub)
        for container in containers:
            for key in x_keys:
                if key in container:
                    val = cls._coerce_nonbool_int(container.get(key))
                    if val is not None and val >= 0:
                        return val
        for ann in cls._iter_stack_annotations(obj, game_state):
            ann_types = ann.get("type") or ()
            if isinstance(ann_types, str):
                ann_types = (ann_types,)
            type_blob = " ".join(str(t) for t in ann_types).lower()
            details = ann.get("details")
            if isinstance(details, dict):
                for key in x_keys:
                    if key in details:
                        val = cls._coerce_nonbool_int(details.get(key))
                        if val is not None and val >= 0:
                            return val
            elif isinstance(details, list):
                for kv in details:
                    if not isinstance(kv, dict):
                        continue
                    k = str(kv.get("key") or "").strip()
                    if k in x_keys or (k.lower() in {"value", "x", "amount"} and "x" in type_blob):
                        raw_vals = kv.get("valueInt32") or kv.get("value_int32") or kv.get("value")
                        if isinstance(raw_vals, list) and raw_vals:
                            raw_vals = raw_vals[0]
                        val = cls._coerce_nonbool_int(raw_vals)
                        if val is not None and val >= 0:
                            return val
        iid = cls._coerce_nonbool_int(obj.get("instance_id"))
        if iid is not None:
            for evt in reversed(game_state.get("recent_events") or ()):
                if not isinstance(evt, dict):
                    continue
                if cls._coerce_nonbool_int(evt.get("instance_id")) != iid:
                    continue
                for key in x_keys:
                    if key in evt:
                        val = cls._coerce_nonbool_int(evt.get(key))
                        if val is not None and val >= 0:
                            return val
        return None

    @classmethod
    def _extract_stack_modes(cls, obj: dict[str, Any], game_state: dict[str, Any]) -> list[str]:
        mode_keys = (
            "chosen_modes",
            "chosenModes",
            "selected_modes",
            "selectedModes",
            "modes",
            "mode_indices",
            "modeIndices",
            "chosen_mode",
            "chosenMode",
            "mode",
        )
        raw_items: list[Any] = []

        def _collect(value: Any) -> None:
            if value is None or isinstance(value, bool):
                return
            if isinstance(value, (list, tuple)):
                for item in value:
                    _collect(item)
            elif isinstance(value, (str, int)):
                if isinstance(value, str) and not value.strip():
                    return
                raw_items.append(value)

        containers: list[dict[str, Any]] = [obj]
        for sub_key in ("details", "metadata", "casting_details"):
            sub = obj.get(sub_key)
            if isinstance(sub, dict):
                containers.append(sub)
        for container in containers:
            for key in mode_keys:
                if key in container:
                    _collect(container.get(key))
            if raw_items:
                break

        if not raw_items:
            for ann in cls._iter_stack_annotations(obj, game_state):
                ann_types = ann.get("type") or ()
                if isinstance(ann_types, str):
                    ann_types = (ann_types,)
                type_blob = " ".join(str(t) for t in ann_types).lower()
                details = ann.get("details")
                if isinstance(details, dict):
                    for key in mode_keys:
                        if key in details:
                            _collect(details.get(key))
                elif isinstance(details, list):
                    for kv in details:
                        if not isinstance(kv, dict):
                            continue
                        k = str(kv.get("key") or "").strip()
                        if (
                            k in mode_keys
                            or ("mode" in k.lower())
                            or ("mode" in type_blob and k.lower() in {"value", "choice", "index"})
                        ):
                            for vk in ("valueString", "value_string", "valueInt32", "value_int32", "value"):
                                if vk in kv:
                                    _collect(kv.get(vk))
                                    break

        if not raw_items:
            iid = cls._coerce_nonbool_int(obj.get("instance_id"))
            if iid is not None:
                for evt in reversed(game_state.get("recent_events") or ()):
                    if not isinstance(evt, dict):
                        continue
                    if cls._coerce_nonbool_int(evt.get("instance_id")) != iid:
                        continue
                    for key in mode_keys:
                        if key in evt:
                            _collect(evt.get(key))
                    if raw_items:
                        break

        if not raw_items:
            return []

        oracle = str(obj.get("oracle_text") or "")
        bullets = [
            line.lstrip("•-* ").strip()
            for line in oracle.splitlines()
            if line.strip().startswith(("•", "\u2022"))
        ]
        numeric_vals = [cls._coerce_nonbool_int(x) for x in raw_items]
        all_numeric = all(v is not None for v in numeric_vals)
        zero_based = all_numeric and any(v == 0 for v in numeric_vals if v is not None)

        resolved: list[str] = []
        seen: set[str] = set()
        for item, num in zip(raw_items, numeric_vals, strict=True):
            if num is not None:
                if bullets:
                    idx = num if zero_based else (num - 1)
                    text = bullets[idx] if 0 <= idx < len(bullets) else f"mode #{num}"
                else:
                    text = f"mode #{num}"
            else:
                text = str(item).strip()
            if text and text not in seen:
                seen.add(text)
                resolved.append(text)
        return resolved

    def _format_stack_section(
        self,
        game_state: dict[str, Any],
        local_seat: int,
        *,
        for_planner: bool = False,
    ) -> list[str]:
        """Render the ordered stack with controller, targets, X-value and chosen modes.

        Every snapshot's stack is top-first, as Arena's Stack zone lists it:
        the FIRST entry resolves next (arenamcp.stack_order). The previous
        one-line ``Stack: A > B`` rendering both dropped targets entirely and
        implied the opposite resolution order, which made it impossible to
        reason about responses, counterspells or timing.

        Emits nothing when the stack is empty (the common case), so the token
        cost is zero for the great majority of decisions.
        """
        stack = game_state.get("stack") or []
        if not stack:
            return []

        target_names = self._stack_target_name_map(game_state)
        lines: list[str] = ["STACK (top resolves first):"]
        # Top of stack = first element (Arena's zone order, arenamcp.stack_order).
        for position, obj in enumerate(stack, start=1):
            if not isinstance(obj, dict):
                continue
            controller = obj.get("controller_seat_id")
            if controller is None:
                controller = obj.get("owner_seat_id")
            side = "YOU" if controller == local_seat else "OPP"
            name = obj.get("modified_name") or obj.get("name") or "Unknown"

            detail = ""
            targets = obj.get("targeting") or []
            if targets:
                rendered = []
                for tid in targets:
                    try:
                        tid_int = int(tid)
                    except (TypeError, ValueError):
                        continue
                    rendered.append(target_names.get(tid_int, f"#{tid_int}"))
                if rendered:
                    detail += f" -> targets: {', '.join(rendered)}"

            x_val = self._extract_stack_x_value(obj, game_state)
            if x_val is not None:
                detail += f" [X={x_val}]"

            mode_strs = self._extract_stack_modes(obj, game_state)
            if mode_strs:
                detail += f" [mode: {'; '.join(mode_strs)}]"

            suffix = "  <- resolves next" if position == 1 else ""
            lines.append(f"  {position}. {side} {name}{detail}{suffix}")
            if not (for_planner and self._rules_in_deck_reference(obj, game_state)):
                oracle = self._clean_oracle_for_prompt(str(obj.get("oracle_text") or ""))
                if oracle:
                    lines.append(f"     {oracle}")
        try:
            from arenamcp.stack_responses import stack_advisory_notes

            note = stack_advisory_notes(game_state)
        except Exception as exc:  # a prompt note never breaks the prompt
            logger.debug("No stack-response note: %s", exc)
            note = ""
        if note:
            lines.extend(note.splitlines())
        return lines

    @staticmethod
    def _normalize_zone_name(raw: Any, zone_id_map: dict[int, str]) -> str:
        if isinstance(raw, bool) or raw is None:
            return ""
        if isinstance(raw, int):
            return zone_id_map.get(raw, "")
        text = str(raw).strip()
        if not text:
            return ""
        if text.isdigit():
            return zone_id_map.get(int(text), "")
        cleaned = re.sub(r"^ZoneType_", "", text, flags=re.I).strip()
        low = cleaned.lower()
        canonical = {
            "hand": "Hand",
            "battlefield": "Battlefield",
            "graveyard": "Graveyard",
            "exile": "Exile",
            "library": "Library",
            "stack": "Stack",
            "command": "Command",
            "limbo": "Limbo",
            "revealed": "Revealed",
            "sideboard": "Sideboard",
        }
        return canonical.get(low, cleaned.title() if cleaned.islower() else cleaned)

    @classmethod
    def _build_zone_id_map(cls, game_state: dict[str, Any]) -> dict[int, str]:
        zone_map: dict[int, str] = {}
        zone_labels = (
            ("battlefield", "Battlefield"),
            ("hand", "Hand"),
            ("graveyard", "Graveyard"),
            ("exile", "Exile"),
            ("stack", "Stack"),
            ("command", "Command"),
            ("library", "Library"),
        )
        containers: list[dict[str, Any]] = [game_state]
        if isinstance(game_state.get("zones"), dict):
            containers.append(game_state["zones"])
        for container in containers:
            for key, label in zone_labels:
                cards = container.get(key)
                if not isinstance(cards, (list, tuple)):
                    continue
                for card in cards:
                    if not isinstance(card, dict):
                        continue
                    zid = cls._coerce_nonbool_int(card.get("zone_id"))
                    if zid is not None and zid not in zone_map:
                        zone_map[zid] = label
        raw_zone_defs = game_state.get("zone_definitions") or game_state.get("zone_map")
        if isinstance(raw_zone_defs, dict):
            for k, v in raw_zone_defs.items():
                zid = cls._coerce_nonbool_int(k)
                if zid is not None:
                    name = cls._normalize_zone_name(v, {})
                    if name:
                        zone_map[zid] = name
        elif isinstance(raw_zone_defs, list):
            for entry in raw_zone_defs:
                if not isinstance(entry, dict):
                    continue
                zid = cls._coerce_nonbool_int(entry.get("zoneId", entry.get("zone_id")))
                if zid is not None:
                    name = cls._normalize_zone_name(entry.get("type") or entry.get("zone_type"), {})
                    if name:
                        zone_map[zid] = name
        return zone_map

    @classmethod
    def _format_zone_transfer(cls, evt: dict[str, Any], zone_id_map: dict[int, str]) -> str:
        card = str(evt.get("card") or "?")
        from_name = cls._normalize_zone_name(evt.get("from_zone_name") or evt.get("from_zone"), zone_id_map)
        to_name = cls._normalize_zone_name(evt.get("to_zone_name") or evt.get("to_zone"), zone_id_map)
        raw_cat = str(evt.get("category") or "").strip()
        cat = re.sub(r"^ZoneTransferCategory_", "", raw_cat, flags=re.I).strip()
        if cat.lower() in {"", "none", "unspecified", "nil"}:
            cat = ""
        cat_label_map = {
            "sba_damage": "died",
            "destroy": "Destroy",
            "discard": "Discard",
            "sacrifice": "Sacrifice",
            "countered": "Countered",
            "mill": "Mill",
            "exile": "Exile",
            "castspell": "Cast",
            "playland": "Land",
            "draw": "Draw",
            "returntohand": "Bounce",
            "resolve": "Resolved",
        }
        cat_key = cat.lower()
        cat_label = cat_label_map.get(cat_key, cat)

        # Infer missing zone endpoints from well-known MTG transfer categories.
        cat_inferred: dict[str, tuple[str, str]] = {
            "discard": ("Hand", "Graveyard"),
            "mill": ("Library", "Graveyard"),
            "destroy": ("Battlefield", "Graveyard"),
            "sba_damage": ("Battlefield", "Graveyard"),
            "sacrifice": ("Battlefield", "Graveyard"),
            "countered": ("Stack", "Graveyard"),
            "draw": ("Library", "Hand"),
            "playland": ("Hand", "Battlefield"),
            "castspell": ("", "Stack"),
            "exile": ("", "Exile"),
            "returntohand": ("", "Hand"),
        }
        if (not from_name or not to_name) and cat_key in cat_inferred:
            inf_from, inf_to = cat_inferred[cat_key]
            from_name = from_name or inf_from
            to_name = to_name or inf_to

        informative_cat = (
            cat_label
            if cat_key in {"discard", "sacrifice", "countered", "mill", "destroy", "sba_damage"}
            or (cat_key == "exile" and to_name != "Exile")
            else ""
        )
        cat_suffix = f" ({informative_cat})" if informative_cat else ""
        if from_name and to_name:
            return f"{card}: {from_name} -> {to_name}{cat_suffix}"
        if to_name:
            return f"{card} -> {to_name}{cat_suffix}"
        if from_name:
            return f"{card} left {from_name}{cat_suffix}"
        if cat_label:
            return f"{card} ({cat_label})"
        return f"{card} moved zones"

    def _format_opponent_read_lines(
        self,
        game_state: dict[str, Any],
        local_seat: int,
        opp_seat: int | None,
    ) -> list[str]:
        """Return <=2 compact tactical lines summarizing public opponent read & posture.

        Strictly reads public zones only (battlefield, graveyard, exile, stack,
        command, revealed_cards). Returns [] when opponent has shown no public
        cards yet. Safe when called on ``CoachEngine.__new__(CoachEngine)``.
        """
        if not isinstance(game_state, dict):
            return []
        target_opp = opp_seat
        if target_opp is None and local_seat in (1, 2):
            target_opp = 3 - local_seat
        if target_opp is None:
            return []

        # Collect opponent's public non-face-down cards (never hidden zones).
        zones = game_state.get("zones") if isinstance(game_state.get("zones"), dict) else {}
        public_cards: list[tuple[str, dict[str, Any]]] = []
        seen_ids: set[tuple[str, int]] = set()
        for zone_name in ("battlefield", "graveyard", "exile", "stack", "command"):
            for source in (game_state, zones):
                cards = source.get(zone_name)
                if not isinstance(cards, (list, tuple)):
                    continue
                for card in cards:
                    if not isinstance(card, dict) or card.get("face_down"):
                        continue
                    seat = card.get("controller_seat_id")
                    if seat is None:
                        seat = card.get("owner_seat_id")
                    if seat != target_opp:
                        continue
                    iid = self._coerce_nonbool_int(card.get("instance_id"))
                    if iid is not None:
                        dedup_key = (zone_name, iid)
                        if dedup_key in seen_ids:
                            continue
                        seen_ids.add(dedup_key)
                    public_cards.append((zone_name, card))

        revealed = game_state.get("revealed_cards")
        has_revealed = isinstance(revealed, list) and any(
            isinstance(c, dict) and c.get("name") for c in revealed
        )
        if not public_cards and not has_revealed:
            return []

        reader = getattr(self, "_opponent_read", None)
        if reader is None:
            try:
                from arenamcp.opponent_read import OpponentRead

                reader = OpponentRead()
                with contextlib.suppress(Exception):
                    self._opponent_read = reader
            except Exception:
                reader = None

        # Threat classes from OpponentRead + lightweight public scan (when object_kind is omitted).
        classes: set[str] = set()
        posture = None
        plan_hint = ""
        if reader is not None:
            try:
                state_for_read = (
                    game_state
                    if game_state.get("local_seat_id") in (1, 2)
                    else {**game_state, "local_seat_id": local_seat}
                )
                classes.update(reader.threat_classes(state_for_read))
                posture = reader.opponent_posture(state_for_read)
                plan_block = reader.plan_block(state_for_read)
                if plan_block:
                    for raw_line in plan_block.splitlines():
                        stripped = raw_line.strip()
                        if stripped.startswith("Evidence ("):
                            compact = re.sub(r"\s+", " ", stripped)
                            if len(compact) > 160:
                                compact = compact[:157].rstrip() + "..."
                            plan_hint = compact
                            break
            except Exception as exc:
                logger.debug("opponent read tactical summary failed: %s", exc)

        from arenamcp.opponent_tricks import _SWEEPER_TEXT

        # Lightweight public-card scan for threat classes & observed colors.
        colors: set[str] = set()
        opp_creatures = 0
        for zone_name, card in public_cards:
            tline = str(card.get("type_line") or "").lower()
            oracle = str(card.get("oracle_text") or "").lower()
            mana_cost = str(card.get("mana_cost") or "")
            kws = {str(k).lower() for k in (card.get("keywords") or ())}
            for sym in ("W", "U", "B", "R", "G"):
                if f"{{{sym}}}" in mana_cost or f"{{{sym}/" in mana_cost or f"/{sym}}}" in mana_cost:
                    colors.add(sym)
            if "land" in tline:
                for basic, sym in (
                    ("plains", "W"),
                    ("island", "U"),
                    ("swamp", "B"),
                    ("mountain", "R"),
                    ("forest", "G"),
                ):
                    if basic in tline or f"add {{{sym.lower()}}}" in oracle:
                        colors.add(sym)
            if zone_name == "battlefield" and "creature" in tline:
                opp_creatures += 1
            if "creature" in tline and ("flying" in kws or bool(re.search(r"(?:^|\n|, )flying\b", oracle))):
                classes.add("flyers")
            if "counter target" in oracle:
                classes.add("counterspells")
            if _SWEEPER_TEXT.search(oracle):
                classes.add("sweepers")
            if (
                zone_name == "graveyard"
                and any(
                    kw in oracle
                    for kw in ("flashback", "escape", "unearth", "disturb", "from your graveyard")
                )
            ) or any(kw in oracle for kw in ("reanimate", "from your graveyard", "mill")):
                classes.add("graveyard")
            if any(kw in oracle for kw in ("deals 3 damage", "deals 2 damage", "haste")) and (
                "instant" in tline or "sorcery" in tline or "creature" in tline
            ):
                classes.add("aggro_burn")
            if "you win the game" in oracle:
                classes.add("fast_combo")
        if opp_creatures >= 4:
            classes.add("wide_board")

        parts: list[str] = []
        color_order = [c for c in ("W", "U", "B", "R", "G") if c in colors]
        if color_order:
            parts.append("/".join(color_order))
        if posture is not None and getattr(posture, "known", False):
            if posture.tapped_out:
                if posture.open_mana == 0:
                    parts.append("tapped out")
                elif posture.opp_hand == 0:
                    parts.append("empty-handed")
            else:
                csum = f" ({posture.color_summary})" if posture.color_summary else ""
                parts.append(f"{posture.open_mana} open mana{csum}")
                if posture.sweeper_risk in ("high", "moderate"):
                    parts.append(f"sweeper risk: {posture.sweeper_risk}")
                if posture.interaction_risk in ("high", "moderate"):
                    parts.append(f"interaction risk: {posture.interaction_risk}")
                if posture.pass_signals:
                    parts.append(posture.pass_signals[0])
        if classes:
            parts.append("threats: " + ", ".join(sorted(classes)))

        out: list[str] = []
        if parts:
            out.append("Opp read: " + "; ".join(parts))
        if plan_hint:
            out.append(f"Opp read plan: {plan_hint}")
        return out[:2]

    def _format_zones_and_events(
        self,
        game_state: dict[str, Any],
        local_seat: int,
        opp_seat: int | None,
        *,
        for_planner: bool = False,
    ) -> list[str]:
        """Format recent events, revealed cards, stack, graveyard, command zone, and library."""
        lines: list[str] = []
        recent_events = game_state.get("recent_events", [])
        if recent_events:
            window = recent_events[-15:]
            # A spell that finished resolving emits BOTH resolution_start and
            # resolution_complete. Rendering both wastes tokens on "X
            # resolving; X resolved" — keep "resolving" only while the object
            # is still mid-resolution (no matching complete in the window).
            _completed_ids = {
                evt.get("instance_id") for evt in window if evt.get("type") == "resolution_complete"
            }
            _zone_id_map = (
                self._build_zone_id_map(game_state)
                if any(isinstance(e, dict) and e.get("type") == "zone_transfer" for e in window)
                else {}
            )
            event_strs = []
            for evt in window:
                etype = evt.get("type", "")
                if etype == "damage_dealt":
                    target_label = evt.get("target")
                    if not target_label:
                        tid = evt.get("target_id")
                        if tid == local_seat:
                            target_label = "You"
                        elif opp_seat is not None and tid == opp_seat:
                            target_label = "Opponent"
                        elif tid:
                            target_label = next(
                                (
                                    str(c.get("name"))
                                    for c in (game_state.get("battlefield") or [])
                                    if isinstance(c, dict) and c.get("instance_id") == tid and c.get("name")
                                ),
                                f"#{tid}",
                            )
                        else:
                            target_label = "?"
                    event_strs.append(
                        f"{evt.get('source', '?')} dealt {evt.get('amount', 0)} to {target_label}"
                    )
                elif etype == "zone_transfer":
                    event_strs.append(self._format_zone_transfer(evt, _zone_id_map))
                elif etype == "counter_added":
                    event_strs.append(f"+{evt.get('amount', 1)} counter on {evt.get('card', '?')}")
                elif etype == "counter_removed":
                    event_strs.append(f"-{evt.get('amount', 1)} counter from {evt.get('card', '?')}")
                elif etype == "token_created":
                    event_strs.append(f"Token: {evt.get('card', '?')}")
                elif etype == "card_revealed":
                    event_strs.append(f"Revealed: {evt.get('card', '?')}")
                elif etype == "controller_changed":
                    event_strs.append(f"{evt.get('card', '?')} changed controller")
                # Action history: what actually went on the stack and what came
                # off it. These were emitted by gamestate but silently dropped
                # here, so the prompt had no record of casts/resolutions at all.
                elif etype in ("resolution_start", "resolution_complete"):
                    card = str(evt.get("card") or "?")
                    # An unresolved grp_id renders as "Card#12345" / "Unknown",
                    # which is pure token cost with no strategic signal.
                    if card.startswith("Card#") or is_unknown_card_name(card):
                        continue
                    if etype == "resolution_start":
                        if evt.get("instance_id") in _completed_ids:
                            continue
                        event_strs.append(f"{card} resolving")
                    else:
                        event_strs.append(f"{card} resolved")
            if event_strs:
                lines.append(f"Recent: {'; '.join(event_strs)}")

        # server.get_game_state publishes the opponent's revealed hand cards
        # as [{instance_id, grp_id, name, zone}] (log-derived, public); a raw
        # GameState snapshot still carries the older per-seat dict.
        revealed = game_state.get("revealed_cards") or []
        if isinstance(revealed, list):
            names = [str(card.get("name") or "") for card in revealed if isinstance(card, dict)]
            if any(names):
                lines.append(f"Opp hand (revealed): {', '.join(name for name in names if name)}")
        elif isinstance(revealed, dict) and opp_seat is not None:
            opp_revealed = revealed.get(str(opp_seat), revealed.get(opp_seat, []))
            if opp_revealed:
                lines.append(f"Opp revealed {len(opp_revealed)} card(s) this game")

        lines.extend(self._format_stack_section(game_state, local_seat, for_planner=for_planner))

        compact_gy_exile = bool(for_planner and game_state.get("deck_reference"))
        uses_gy_exile = True
        if compact_gy_exile:
            from arenamcp.match_context import (
                _has_graveyard_or_exile_play,
                _is_basic_mana_land,
                _state_uses_graveyard_or_exile,
            )

            uses_gy_exile = _state_uses_graveyard_or_exile(
                game_state, offered=game_state.get("_option_grp_ids") or ()
            )

        for zone_name in ("graveyard", "exile"):
            cards = game_state.get(zone_name) or []
            if not cards:
                continue
            lines.append(f"{zone_name.upper()}:")
            # Preserve every known identity and its rules: recursion, flashback,
            # escape and exile permissions can matter at any point in a match.
            # Group identical copies rather than imposing an arbitrary cutoff.
            groups: dict[tuple[str, str, str, str], int] = {}
            for card in cards:
                owner = card.get("owner_seat_id")
                side = "YOUR" if owner == local_seat else "OPP" if owner == opp_seat else "UNKNOWN OWNER"
                name = str(card.get("name") or "Unknown")
                card_type = str(card.get("type_line") or "")
                if self._rules_in_deck_reference(card, game_state) or (
                    compact_gy_exile
                    and (
                        _is_basic_mana_land(card)
                        or (not uses_gy_exile and not _has_graveyard_or_exile_play(card))
                    )
                ):
                    oracle = ""
                else:
                    oracle = self._clean_oracle_for_prompt(str(card.get("oracle_text") or ""))
                key = (side, name, card_type, oracle)
                groups[key] = groups.get(key, 0) + 1
            for (side, name, card_type, oracle), quantity in groups.items():
                count = f" x{quantity}" if quantity > 1 else ""
                type_label = f" [{card_type}]" if card_type else ""
                lines.append(f"  {side}: {name}{count}{type_label}")
                if oracle:
                    lines.append(f"    {oracle}")

        command = game_state.get("command", [])
        if command:
            your_cmds = [c for c in command if c.get("owner_seat_id") == local_seat]
            opp_cmds = [c for c in command if c.get("owner_seat_id") != local_seat]
            cmd_parts = []
            for c in your_cmds:
                cost_str = f" {c.get('mana_cost', '')}" if c.get("mana_cost") else ""
                cmd_parts.append(f"  YOUR CMD: {c.get('name', 'Unknown')}{cost_str}")
                # The deck reference's COMMANDER REFERENCE quotes these rules.
                oracle = (
                    ""
                    if self._rules_in_deck_reference(c, game_state)
                    else self._clean_oracle_for_prompt(c.get("oracle_text", "") or "")
                    .replace("\n", " ")
                    .strip()
                )
                if oracle:
                    cmd_parts.append(f"    {oracle}")
            for c in opp_cmds:
                cost_str = f" {c.get('mana_cost', '')}" if c.get("mana_cost") else ""
                cmd_parts.append(f"  OPP CMD: {c.get('name', 'Unknown')}{cost_str}")
                oracle = (
                    self._clean_oracle_for_prompt(c.get("oracle_text", "") or "").replace("\n", " ").strip()
                )
                if oracle:
                    cmd_parts.append(f"    {oracle}")
            lines.append("COMMAND ZONE:")
            lines.extend(cmd_parts)

        library_summary = game_state.get("library_summary", "")
        if library_summary:
            from arenamcp.match_context import LIBRARY_POINTER

            lines.append("")
            # Without a search/scry/surveil/mill effect in play the inventory
            # only restates the deck reference minus the visible zones.
            lines.append(library_summary if game_state.get("library_listed", True) else LIBRARY_POINTER)

        # Compact 1-2 line remaining library outs summary in the volatile user
        # context (never in system_prompt, so KV-cache prefix matching stays 100%).
        library_outs_compact = str(game_state.get("library_outs_compact") or "").strip()
        if not library_outs_compact and (
            game_state.get("deck_cards")
            or game_state.get("library")
            or (isinstance(game_state.get("zones"), dict) and game_state["zones"].get("library"))
        ):
            try:
                from arenamcp.match_context import compact_library_outs_summary

                library_outs_compact = compact_library_outs_summary(game_state)
            except Exception as exc:
                logger.debug("compact library outs skipped: %s", exc)
                library_outs_compact = ""
        if library_outs_compact:
            lines.extend(library_outs_compact.splitlines()[:2])

        # Compact <=2 line opponent read & threat posture from public cards only.
        opp_read_lines = self._format_opponent_read_lines(game_state, local_seat, opp_seat)
        if opp_read_lines:
            lines.extend(opp_read_lines)
        return lines

    def _resolve_raw_legal_actions(self, game_state: dict[str, Any]) -> list[dict[str, Any]]:
        """Pick the freshest raw GRE legal-action list available."""
        provider = get_raw_legal_actions_provider()
        if provider is not None:
            provided = provider(game_state)
            if provided is not None:
                return provided
        return game_state.get("legal_actions_raw") or []

    def _engine_cast_actions(self, game_state: dict[str, Any]) -> list[dict[str, Any]] | None:
        """Current engine cast menu; None means only local estimates are available."""
        gate = get_engine_cast_gate()
        gate_state = gate(game_state) if gate is not None else None
        if gate_state == "empty":
            return []
        if gate_state != "authoritative" and not any(
            "hasAutoTap" in action or "autoTapSolution" in action
            for action in game_state.get("legal_actions_raw") or []
        ):
            return None
        return [
            action
            for action in self._resolve_raw_legal_actions(game_state)
            if str(action.get("actionType", "")).removeprefix("ActionType_") == "Cast"
        ]

    def _post_filter_uncastable_legal_moves(
        self,
        lines: list[str],
        valid_moves: list[str],
        raw_legal_actions: list[dict[str, Any]],
        no_target_card_names: set[str],
        uncastable_card_names: set[str],
        game_state: dict[str, Any],
    ) -> None:
        """Filter unsafe plays without overriding Arena's confirmed payment solutions."""
        cards_to_filter = set(no_target_card_names)
        if not valid_moves:
            return

        def _is_unaffordable(move: str) -> bool:
            if not isinstance(move, str):
                return False
            lowered = move.lower()
            if lowered.startswith("cast "):
                return "[ok]" not in lowered or any(f"Cast {nt}" in move for nt in no_target_card_names)
            # Activated abilities the mana check proved unpayable — the GRE
            # lists them as legal to announce, but the player would have to
            # abort the half-paid activation.
            return lowered.startswith("activate ability") and "[need:" in lowered

        filtered_moves = [m for m in valid_moves if not _is_unaffordable(m)]
        if filtered_moves == valid_moves:
            return

        if not filtered_moves:
            new_legal = 'NONE — say "pass priority"'
        else:
            new_legal = ", ".join(filtered_moves[:8])
            if len(filtered_moves) > 8:
                new_legal += f"... (+{len(filtered_moves) - 8})"
        lines[1] = f"Legal: {new_legal}"

        if not raw_legal_actions:
            return

        filter_grp_ids: set[int] = set()
        for zone_name in ("hand", "command"):
            for card in game_state.get(zone_name, []):
                if card.get("name") in cards_to_filter:
                    gid = card.get("grp_id")
                    if gid:
                        filter_grp_ids.add(gid)
        filtered_raw = [
            a
            for a in raw_legal_actions
            if not (
                str(a.get("actionType", "")).removeprefix("ActionType_") == "Cast"
                and (a.get("grpId") in filter_grp_ids or not has_autotap_solution(a))
            )
            and not (a.get("actionType") == "ActionType_Activate" and a.get("_unaffordable"))
        ]
        for i, line in enumerate(lines):
            if isinstance(line, str) and line.startswith("LegalGRE:"):
                lines[i] = "LegalGRE: " + _format_legal_actions_raw_for_prompt(filtered_raw)
                break

    def _format_game_context(
        self,
        game_state: dict[str, Any],
        question: str = "",
        *,
        for_planner: bool = False,
        include_tactical_advisories: bool = True,
    ) -> str:
        """Format the game state into a COMPACT context for the LLM.

        Orchestrator that delegates to focused helper methods for each section.
        Unknown facts are represented by omission or an explicit UNKNOWN
        marker, never by zero.

        Args:
            for_planner: If True, omit heavy GRE JSON dumps. Preserve all
                strategically relevant card rules and public zones.
        """
        # Determine local player seat and active turn
        players = game_state.get("players", [])
        local_player = next((p for p in players if p.get("is_local")), None)
        local_seat = local_player.get("seat_id") if local_player else 1

        turn = game_state.get("turn", {})
        active_seat = turn.get("active_player", 0)
        priority_seat = turn.get("priority_player", 0)
        is_my_turn = active_seat == local_seat
        has_priority = priority_seat == local_seat

        phase = turn.get("phase", "Unknown").replace("Phase_", "")
        step = turn.get("step", "").replace("Step_", "")
        turn_num = turn.get("turn_number", 0)

        # Legal moves
        valid_moves, valid_moves_str = self._format_legal_moves(game_state, local_seat)

        lines = []
        match_num = game_state.get("_match_number")
        match_id = game_state.get("match_id") or ""
        match_tag = ""
        if match_num is not None:
            short_id = match_id[:8] if match_id else "?"
            match_tag = f" [Match #{match_num} id={short_id}]"
        lines.append(
            f"=== NEW GAME ==={match_tag}" if turn_num <= 1 and match_tag else f"=== GAME ==={match_tag}"
        )
        lines.append(f"Legal: {valid_moves_str}")
        raw_legal_actions = self._resolve_raw_legal_actions(game_state)
        lines.extend(build_gre_context_lines(game_state, raw_legal_actions, compact_gre=for_planner))

        # Post-land planning
        lines.extend(self._format_post_land_planning(game_state, local_seat, valid_moves, is_my_turn, phase))

        # Get player info
        opponent_player = None
        for p in players:
            if not p.get("is_local"):
                opponent_player = p
                break
        opp_seat = opponent_player.get("seat_id") if opponent_player else None

        is_your_turn = active_seat == local_seat
        # A missing or unrecognised active seat renders as UNKNOWN, not as
        # the opponent's turn.
        active_unknown_effective = active_seat not in (local_seat, opp_seat) or active_seat is None
        if active_unknown_effective:
            active_label = "UNKNOWN"
            priority_label = "UNKNOWN"
        else:
            active_label = "YOUR" if is_your_turn else "OPP"
            priority_label = (
                "You" if priority_seat == local_seat else "Opp" if priority_seat == opp_seat else "UNKNOWN"
            )
        is_main_phase = "Main" in phase
        stack = game_state.get("stack", [])
        stack_empty = len(stack) == 0
        can_cast_sorcery = is_your_turn and is_main_phase and stack_empty and has_priority
        is_blocking = "DeclareBlock" in step and not is_your_turn

        # Decision context
        pending_decision = game_state.get("pending_decision")
        if pending_decision:
            lines.extend(self._format_decision_lines(game_state))

        # Turn/phase/priority line
        if pending_decision in ("Mulligan", "Mulligan Bottom"):
            lines.append("YOUR MULLIGAN DECISION")
        else:
            phase_str = f"{phase}/{step}" if step else phase
            lines.append(f"T{turn_num} {active_label} | {phase_str} | Pri:{priority_label}")

        # Timing rules
        if pending_decision not in ("Mulligan", "Mulligan Bottom"):
            if can_cast_sorcery:
                lines.append("Timing: ALL SPELLS")
            elif is_blocking:
                lines.append("ACTION: DECLARE BLOCKERS")
            elif is_your_turn and is_main_phase and not stack_empty:
                lines.append("Timing: ALL SPELLS (after stack resolves)")
            else:
                lines.append("Timing: INSTANTS ONLY")

        # Life totals
        your_life = local_player.get("life_total", "?") if local_player else "?"
        opp_life = opponent_player.get("life_total", "?") if opponent_player else "?"
        damage_taken = game_state.get("damage_taken", {})
        your_dmg = damage_taken.get(str(local_seat), damage_taken.get(local_seat, 0))
        opp_dmg = damage_taken.get(str(opp_seat), damage_taken.get(opp_seat, 0)) if opp_seat else 0
        your_dmg_str = f" (taken {your_dmg})" if your_dmg else ""
        opp_dmg_str = f" (taken {opp_dmg})" if opp_dmg else ""
        lines.append(f"Life: You={your_life}{your_dmg_str} Opp={opp_life}{opp_dmg_str}")

        # Battlefield
        battlefield = game_state.get("battlefield", [])
        # Mark creatures a static grant (Tetsuko Umezawa) makes unblockable so
        # the board tags and the combat lines below agree with the rules text.
        annotate_cant_be_blocked(battlefield)
        # And each creature's life swing when it dies (Vein Ripper): the block
        # and attack solvers below read it (ledger #184).
        annotate_death_swings(battlefield)
        your_cards = [
            c
            for c in battlefield
            if (c.get("controller_seat_id") or c.get("owner_seat_id")) == local_seat
            and c.get("type_line", "").lower() != "ability"
        ]
        opp_cards = [
            c
            for c in battlefield
            if (c.get("controller_seat_id") or c.get("owner_seat_id")) != local_seat
            and c.get("type_line", "").lower() != "ability"
        ]

        # Mana info
        if self._engine_cast_actions(game_state) is not None:
            mana_lines = [
                "Mana: castability comes from Arena's current payment solutions, not a local estimate. "
                "Recheck available options after each action."
            ]
            total_mana, mana_pool = 0, {}
        else:
            mana_lines, total_mana, mana_pool = self._format_mana_info(your_cards, turn_num)
        lines.extend(mana_lines)
        haste_mana = haste_equipment_mana_hint(battlefield, local_seat, turn_num)
        if haste_mana:
            lines.append(haste_mana)

        # Land drop status. P2-9: lands_played is inferred post-message and
        # lags for seconds after a drop — the CURRENT window's menu is the
        # authority. "Land: AVAILABLE" with no "Play Land:" entry produced
        # play_land hallucinations (Forest #3, 2026-07-05 22:50).
        # recorded game: the menu stays authoritative past the first drop when
        # a card grants more (Icetill Explorer): the binary lands_played==0
        # check printed "Land: USED (1)" while three Play Land options were
        # still legal, and the typed decision passed the drop away.
        lands_played = local_player.get("lands_played", 0) if local_player else 0
        has_land_entry = any(
            str(la).strip().lower().startswith(("play land:", "action: playmdfc"))
            for la in (game_state.get("legal_actions") or [])
        )
        if is_your_turn and has_land_entry:
            if lands_played == 0:
                lines.append("Land: AVAILABLE")
            else:
                note = land_drop_note(game_state, local_seat)
                if note:
                    lines.append(f"Land: AVAILABLE ({note}; {lands_played} already played)")
                else:
                    lines.append(
                        f"Land: AVAILABLE ({lands_played} already played; a further land play is still legal)"
                    )
        elif is_your_turn and lands_played == 0:
            lines.append("Land: not playable in this window (no Play Land action)")
        elif is_your_turn:
            lines.append(f"Land: USED ({lands_played})")
        else:
            lines.append("Land: N/A (opp turn)")

        # Build attachment map
        _attachments: dict[int, list[dict]] = {}
        for card in battlefield:
            parent_id = card.get("parent_instance_id")
            if parent_id is not None:
                _attachments.setdefault(parent_id, []).append(card)

        # Battlefield display
        if battlefield:
            lines.append("")
            lines.append("YOUR BOARD:")
            if your_cards:
                lines.extend(
                    self._format_board_side(
                        your_cards, local_seat, turn_num, _attachments, game_state, is_local=True,
                        for_planner=for_planner,
                    )
                )  # fmt: skip
            else:
                lines.append("  (empty)")

            # Pre-compute inferred attackers for DeclareBlock display
            _inferred_atk_ids: set[int] = set()
            _dec_ctx = game_state.get("decision_context") or {}
            _in_block_decision = ("Combat" in phase and not is_your_turn and "DeclareBlock" in step) or str(
                _dec_ctx.get("type") or ""
            ) == "declare_blockers"
            if _in_block_decision:
                has_explicit_atk = any(c.get("is_attacking") for c in opp_cards)
                if not has_explicit_atk:
                    # GRE-authoritative attacker ids from the DeclareBlockersReq
                    # (log path) / bridge blockers payload beat the tapped-
                    # creature heuristic — vigilance attackers stay untapped and
                    # mana-tapped creatures aren't attacking (issue #420).
                    _inferred_atk_ids |= self._attacker_ids_from_decision_context(_dec_ctx)
                if not has_explicit_atk and not _inferred_atk_ids:
                    for c in opp_cards:
                        c_type = c.get("type_line", "").lower()
                        c_oracle = self._remove_reminder_text(c.get("oracle_text", "")).lower()
                        is_ss = c.get("turn_entered_battlefield") == turn_num and "haste" not in c_oracle
                        if c.get("is_tapped") and "creature" in c_type and not is_ss:
                            _inferred_atk_ids.add(c.get("instance_id"))

            lines.append("OPP BOARD:")
            if opp_cards:
                # Add inferred ATK flag before formatting
                shown = [
                    {**card, "is_attacking": True}
                    if card.get("instance_id") in _inferred_atk_ids and not card.get("is_attacking")
                    else card
                    for card in opp_cards
                ]
                lines.extend(
                    self._format_board_side(
                        shown, local_seat, turn_num, _attachments, game_state, is_local=False,
                        for_planner=for_planner,
                    )
                )  # fmt: skip
            else:
                lines.append("  (empty)")

            # Combat analysis — the zero-priority recommendation ("Atk: None
            # (T/SS)") is a direct machine decision from tapped/ETB facts, so
            # it runs only when whose turn it is is known.
            combat_derivable = not active_unknown_effective
            if ("Combat" in phase or "Main" in phase) and is_your_turn and combat_derivable:
                your_creatures = [
                    c for c in your_cards if self._is_creature_now(c) and not self._is_impending(c)
                ]
                valid_attackers = [
                    c
                    for c in your_creatures
                    if not c.get("is_tapped")
                    and not (
                        c.get("turn_entered_battlefield") == turn_num
                        and "haste" not in self._remove_reminder_text(c.get("oracle_text", "")).lower()
                    )
                ]
                lines.extend(
                    self._format_attack_combat(
                        your_cards,
                        opp_cards,
                        local_player,
                        opponent_player,
                        turn_num,
                        valid_attackers,
                        game_state=game_state,
                        phase=phase,
                    )
                )
            # A GRE declare_blockers decision is authoritative even when the
            # phase string hasn't caught up (or is missing) — gating the block
            # solver on "Combat" in phase alone silently dropped the
            # "Computed optimal blocks:" line on exactly the decision it
            # exists for. _in_block_decision already encodes this rule for the
            # inferred-attacker flags above; the dispatch must agree with it.
            elif ("Combat" in phase or _in_block_decision) and not is_your_turn and combat_derivable:
                lines.extend(
                    self._format_block_combat(
                        your_cards,
                        opp_cards,
                        local_player,
                        turn_num,
                        phase,
                        _inferred_atk_ids,
                        decision_context=game_state.get("decision_context"),
                        game_state=game_state,
                    )
                )
        else:
            lines.append("")
            lines.append("BOARD: Empty")

        # Recent events and revealed cards
        lines.extend(self._format_zones_and_events(game_state, local_seat, opp_seat, for_planner=for_planner))

        # Counts are public information; card identities in hidden zones are
        # not. The live server stores these counts in the nested zones payload.
        zones = game_state.get("zones") or {}
        opp_hs = opponent_player.get("hand_size") if opponent_player else None
        if opp_hs is None:
            opp_hs = zones.get("opponent_hand_count", game_state.get("opponent_hand_count"))
        known_opp_hand = opp_hs if isinstance(opp_hs, int) else None
        if known_opp_hand is None:
            lines.append("Opp hand: UNKNOWN")
        else:
            lines.append(f"Opp hand: {int(known_opp_hand)} card(s)")
        from arenamcp.library_counts import observed_library_count

        your_library = observed_library_count(game_state)
        if your_library is not None:
            lines.append(f"Your library: {your_library} card(s)")
        else:
            lines.append("Your library: UNKNOWN (missing observations do not mean empty)")
        opp_library = zones.get("opponent_library_count", game_state.get("opponent_library_count"))
        if opp_library is None and opponent_player:
            opp_library = opponent_player.get("library_size", opponent_player.get("library_count"))
        if isinstance(opp_library, int):
            lines.append(f"Opp library: {opp_library} card(s)")

        # Hand cards
        hand_lines, no_target_card_names, uncastable_card_names = self._format_hand_cards(
            game_state,
            local_seat,
            total_mana,
            mana_pool,
            opp_cards,
            battlefield,
            is_my_turn,
            phase,
            turn_num,
            valid_moves,
        )
        lines.extend(hand_lines)

        # Post-filter: drop spells the GRE thought were legal but our mana /
        # target analysis says aren't actually castable, and rewrite the
        # Legal: line and LegalGRE: raw-action line to match.
        self._post_filter_uncastable_legal_moves(
            lines,
            valid_moves,
            raw_legal_actions,
            no_target_card_names,
            uncastable_card_names,
            game_state,
        )

        if include_tactical_advisories:
            try:
                tactical_notes = self._format_tactical_advisories(game_state)
                if tactical_notes:
                    lines.append("")
                    lines.extend(tactical_notes)
            except Exception as e:
                logger.debug(f"Tactical advisories skipped: {e}")

        # MCTS Multi-Ply Evaluation & Decision Packet Injection
        try:
            from arenamcp.mcts_evaluator import MCTSEvaluator, searched_lines

            mcts_eval = MCTSEvaluator.evaluate(game_state)
            if mcts_eval and (mcts_eval.branches or mcts_eval.blunder_traps):
                # When the line search has lines (the strategic block's LINES /
                # CANDIDATE LINES), the heuristic 'Suggested line' can only
                # contradict them: leave it out. It stays when the search has
                # nothing (ARENAMCP_LINE_SEARCH=0, truncated, no assessment).
                # the tactical coach typed-decision prompt renders through here too.
                lines.append("")
                lines.append(
                    mcts_eval.format_for_llm_prompt(include_suggested_line=not searched_lines(game_state))
                )
        except Exception as e:
            logger.debug(f"MCTS prompt injection skipped: {e}")

        return "\n".join(lines)

    @staticmethod
    def _format_tactical_advisories(game_state: dict[str, Any]) -> list[str]:
        """Collect concise board/hand/timing advisories; returns [] on ordinary boards."""
        from arenamcp.combat_strategy import (
            indirect_enchantment_targets,
            post_blockers_debuff_patience_advisory,
            visible_direct_damage_reach,
        )
        from arenamcp.opening_fetches import prefer_surveil_fetch_target, should_hold_fetchland
        from arenamcp.play_safety import board_safety_advisories
        from arenamcp.resource_hold import resource_hold_notes

        notes: list[str] = []
        seen: set[str] = set()

        def _add(text: str) -> None:
            cleaned = str(text or "").strip()
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                notes.append(cleaned)

        _add(board_safety_advisories(game_state))
        for hold_note in resource_hold_notes(game_state):
            _add(hold_note)
        _add(post_blockers_debuff_patience_advisory(game_state))
        _add(should_hold_fetchland(game_state))

        reach = visible_direct_damage_reach(game_state)
        if reach.elevate_lifegain and reach.advisory and CoachEngine._has_lifegain_option(game_state):
            _add(reach.advisory)

        for target in indirect_enchantment_targets(game_state)[:2]:
            _add(f"INDIRECT ENCHANTMENT TARGET: {target.advisory}")

        decision_ctx = game_state.get("decision_context") or {}
        dec_type = str(decision_ctx.get("type") or "").lower()
        if dec_type in ("search", "search_library"):
            raw_candidates = [
                c
                for c in (
                    decision_ctx.get("candidates")
                    or game_state.get("pending_selection_objects")
                    or game_state.get("library")
                    or []
                )
                if isinstance(c, dict)
            ]
            land_candidates = [
                c
                for c in raw_candidates
                if "land"
                in f"{c.get('type_line') or ''} {' '.join(str(t) for t in (c.get('card_types') or ()))}".lower()
            ]
            if land_candidates and len(land_candidates) == len(raw_candidates):
                from arenamcp.land_sequence import tutor_land_note

                _add(tutor_land_note(land_candidates, game_state))
                surveil_pick = prefer_surveil_fetch_target(land_candidates, game_state)
                if surveil_pick is not None:
                    _add(
                        f"FETCH TARGET PRIORITY (SURVEIL): No immediate untapped mana is required — "
                        f"favor {surveil_pick.get('name') or 'Surveil land'} for free card selection."
                    )

        return notes

    @staticmethod
    def _has_lifegain_option(game_state: dict[str, Any]) -> bool:
        """True when a local card in hand/board or a pending decision option can gain life."""
        local_seat = game_state.get("local_seat_id")
        if local_seat is None:
            for p in game_state.get("players") or ():
                if isinstance(p, dict) and p.get("is_local"):
                    local_seat = p.get("seat_id")
                    break
        lifegain_re = re.compile(r"\bgains?\s+(?:\d+|x|that much|life)\b|\byou gain\b[^.\n]*\blife\b", re.I)
        dec_ctx = game_state.get("decision_context") or {}
        for opt in dec_ctx.get("options") or dec_ctx.get("modes") or ():
            if lifegain_re.search(str(opt)):
                return True
        for card in game_state.get("hand") or ():
            if isinstance(card, dict) and lifegain_re.search(str(card.get("oracle_text") or "")):
                return True
        for card in game_state.get("battlefield") or ():
            if not isinstance(card, dict):
                continue
            ctrl = card.get("controller_seat_id") or card.get("owner_seat_id")
            if local_seat is not None and ctrl not in (None, local_seat):
                continue
            oracle = str(card.get("oracle_text") or "")
            if ":" in oracle and lifegain_re.search(oracle):
                return True
        return False

    def _filter_legal_attacker_names(
        self, game_state: dict[str, Any], legal_attackers: list[str]
    ) -> list[str]:
        """Filter declared attacker names against the GRE-authoritative list.

        The GRE protocol's ``qualifiedAttackers`` already enforces summoning
        sickness, tap state, defender, etc. Trusting it avoids false negatives
        when our local ``turn_entered_battlefield`` is stale (e.g. instance ID
        changes after ETB triggers reset the entered-turn tracker).

        Falls through to the input list if no GRE-authoritative declare-
        attackers context is available — that path only runs as a fallback-
        advice sanity check on hallucinated LLM names, where letting the names
        through unchanged is safer than incorrectly filtering them out.
        """
        if not legal_attackers:
            return []

        decision_ctx = game_state.get("decision_context") or {}
        if str(decision_ctx.get("type", "") or "").lower() == "declare_attackers":
            gre_names = decision_ctx.get("legal_attackers") or []
            if gre_names:
                valid = Counter(gre_names)
                filtered: list[str] = []
                for name in legal_attackers:
                    if valid[name] > 0:
                        filtered.append(name)
                        valid[name] -= 1
                if len(filtered) != len(legal_attackers):
                    logger.info(
                        "Filtered declare attackers vs GRE qualifiedAttackers: %s -> %s",
                        legal_attackers,
                        filtered,
                    )
                return filtered

        return list(legal_attackers)

    @staticmethod
    def _attacker_ids_from_decision_context(
        decision_context: dict[str, Any] | None,
    ) -> set[int]:
        """Attacker instance ids named by a declare_blockers decision context.

        The GRE DeclareBlockersReq is the authoritative statement of who is
        attacking: each blockers[] entry lists the attackerInstanceIds it may
        block. Both the log path (gamestate.py DeclareBlockersReq handler) and
        the bridge enrichment (GRE blocker state) surface that
        as ``attacker_ids`` + ``raw_blockers`` on decision_context.
        """
        ctx = decision_context or {}
        if str(ctx.get("type") or "") != "declare_blockers":
            return set()
        ids: set[int] = set()
        for aid in ctx.get("attacker_ids") or []:
            try:
                ids.add(int(aid))
            except (TypeError, ValueError):
                continue
        for blk in ctx.get("raw_blockers") or []:
            if not isinstance(blk, dict):
                continue
            for aid in blk.get("attackerInstanceIds") or []:
                try:
                    ids.add(int(aid))
                except (TypeError, ValueError):
                    continue
        return ids

    def _current_block_attackers(self, opp_cards, state, ctx, inferred, current_options):
        from arenamcp.combat_strategy import phantom_attackers

        flagged = {c.get("instance_id") for c in opp_cards if c.get("is_attacking")}
        ids = set(flagged or inferred or self._attacker_ids_from_decision_context(ctx))
        for offered in current_options.values():
            ids.update(offered)
        ids -= phantom_attackers(state, ids, ctx.get("raw_blockers"))
        return [c for c in opp_cards if c.get("instance_id") in ids]

    def _collect_block_decision_attackers(self, game_state: dict[str, Any]) -> list[dict]:
        """Use the same current attacker evidence for the declaration and its damage estimate."""
        from arenamcp.combat_solver import blocker_options

        local_seat = get_local_seat_id(game_state)
        opp_cards = [
            c
            for c in game_state.get("battlefield") or []
            if (c.get("controller_seat_id") or c.get("owner_seat_id")) != local_seat
        ]
        ctx = game_state.get("decision_context") or {}
        return self._current_block_attackers(
            opp_cards, game_state, ctx, (), blocker_options(ctx.get("raw_blockers") or [])
        )

    _COMBAT_KEYWORDS = (
        "flying",
        "deathtouch",
        "trample",
        "first strike",
        "double strike",
        "menace",
        "lifelink",
        "vigilance",
        "indestructible",
    )

    def _combat_keyword_flags(self, card: dict) -> str:
        """Compact ``[FLYING,DEATHTOUCH]``-style suffix for combat listings."""
        found = [kw.upper().replace(" ", "-") for kw in self._COMBAT_KEYWORDS if has_combat_keyword(card, kw)]
        return f" [{','.join(found)}]" if found else ""

    @staticmethod
    def _attack_target_label(card: dict, game_state: dict[str, Any] | None) -> str:
        """Name (and loyalty, if planeswalker) of a battlefield permanent this attacker targets, or ''."""
        target_id = card.get("attack_target_id")
        if not isinstance(target_id, int) or isinstance(target_id, bool) or not game_state:
            return ""
        for perm in game_state.get("battlefield") or ():
            if isinstance(perm, dict) and perm.get("instance_id") == target_id:
                name = str(perm.get("name") or "").strip()
                if not name:
                    return ""
                ttype = str(perm.get("type_line") or "").lower()
                if "planeswalker" in ttype or "planeswalker" in [
                    str(x).lower() for x in (perm.get("card_types") or ())
                ]:
                    from arenamcp.combat_strategy import loyalty as _walker_loyalty

                    loy = _walker_loyalty(perm)
                    if loy is not None:
                        return f"{name} ({loy} loyalty)"
                return name
        return ""

    def _attacker_label_map(
        self, attackers: list[dict], *, game_state: dict[str, Any] | None = None
    ) -> dict[int, str]:
        """instance_id -> ``Name #N P/T [KEYWORDS]`` labels, deduped by name."""
        names = [c.get("name", "?") for c in attackers]
        counts = Counter(names)
        seen: dict[str, int] = {}
        out: dict[int, str] = {}
        for c, n in zip(attackers, names, strict=False):
            p = c.get("power") if c.get("power") is not None else "?"
            t = c.get("toughness") if c.get("toughness") is not None else "?"
            label = n
            if counts[n] > 1:
                seen[n] = seen.get(n, 0) + 1
                label = f"{n} #{seen[n]}"
            atk_target = self._attack_target_label(c, game_state)
            target_suffix = f" [-> {atk_target}]" if atk_target else ""
            out[int(c.get("instance_id") or 0)] = (
                f"{label} {p}/{t}{self._combat_keyword_flags(c)}{target_suffix}"
            )
        return out

    def _format_block_decision_details(
        self, game_state: dict[str, Any], decision_context: dict[str, Any]
    ) -> list[str]:
        """Enumerate attackers (name, P/T, keywords) for a block decision.

        Also lists per-blocker legal-attacker candidates when the GRE says a
        blocker is restricted to a subset of the attackers (covers menace /
        skulk-style restrictions that keyword scans can't see). Log-path
        parity for issue #420: without these lines the LLM saw only blocker
        names and could not name which attacker to block.
        """
        lines: list[str] = []
        attackers = self._collect_block_decision_attackers(game_state)
        if not attackers:
            return lines
        label_by_id = self._attacker_label_map(attackers, game_state=game_state)
        lines.append(
            "Attackers: " + ", ".join(label_by_id[int(a.get("instance_id") or 0)] for a in attackers)
        )

        # Per-blocker candidate restrictions from the raw GRE blockers payload.
        raw_blockers = decision_context.get("raw_blockers") or []
        blocker_ids = decision_context.get("legal_blocker_ids") or []
        blocker_names = decision_context.get("legal_blockers") or []
        name_by_blocker_id: dict[int, str] = {}
        if len(blocker_ids) == len(blocker_names):
            for bid, bname in zip(blocker_ids, blocker_names, strict=False):
                try:
                    name_by_blocker_id[int(bid)] = bname
                except (TypeError, ValueError):
                    continue
        try:
            from arenamcp.combat_solver import blocker_options

            allowed_map = blocker_options(raw_blockers, decision_context.get("blocker_options"))
        except Exception:
            allowed_map = {}
        all_attacker_ids = set(label_by_id)
        for bid, allowed in allowed_map.items():
            if not allowed or allowed >= all_attacker_ids:
                continue  # unrestricted — no extra line needed
            bname = name_by_blocker_id.get(bid, f"Creature {bid}")
            atk_labels = [label_by_id[a] for a in sorted(allowed) if a in label_by_id]
            if atk_labels:
                lines.append(f"  {bname} can ONLY block: {', '.join(atk_labels)}")
        return lines

    def _extract_card_name_words(self, game_state: dict[str, Any]) -> set[str]:
        """Extract all words from card names in the current game state.

        These words are excluded from overuse tracking since they're card names.
        """
        import re

        card_words: set[str] = set()

        # Collect card names from all zones
        for zone in ["battlefield", "hand", "graveyard", "stack", "exile", "command"]:
            for card in game_state.get(zone, []):
                name = card.get("name", "")
                # Extract words from card name
                words = re.findall(r"\b[a-z]+\b", name.lower())
                card_words.update(words)

        return card_words

    # Fields trimmed from raw_json output: large, noisy, or internal. Includes
    # raw_gre_events (megabytes per turn), legal_actions_raw (the bridge action
    # list which is already surfaced via decision_context), and underscore-
    # prefixed fields used for internal bookkeeping. See _format_game_context_raw_json.
    _RAW_JSON_TRIM_FIELDS = frozenset(
        {
            "deck_reference",
            "deck_catalog",
            "raw_gre_events",
            "legal_actions_raw",
            "_match_number",
            "_pending_request_raw",
            "annotations",
        }
    )

    def _normalize_game_state_cards(self, game_state: dict[str, Any]) -> None:
        """In-place normalize all card dictionaries in the game state to ensure
        they have a type_line, synthesizing one if type_line is empty but
        card_types or subtypes are present.
        """

        def normalize_card(card: dict[str, Any]) -> None:
            if not isinstance(card, dict):
                return
            type_line = card.get("type_line")
            if not type_line or not str(type_line).strip():
                card_types = card.get("card_types") or []
                subtypes = card.get("subtypes") or []
                if isinstance(card_types, str):
                    card_types = [card_types]
                if isinstance(subtypes, str):
                    subtypes = [subtypes]

                type_parts = []
                if card_types:
                    type_parts.append(" ".join(card_types))
                if subtypes:
                    type_parts.append("—")
                    type_parts.append(" ".join(subtypes))
                card["type_line"] = " ".join(type_parts).strip()

        # Normalize cards in list-based zones at the top level
        for _key, value in game_state.items():
            if isinstance(value, list):
                for item in value:
                    if isinstance(item, dict) and "instance_id" in item:
                        normalize_card(item)
            elif isinstance(value, dict):
                # Also normalize cards in nested dictionary lists (like game_state["zones"])
                for _sub_key, sub_val in value.items():
                    if isinstance(sub_val, list):
                        for item in sub_val:
                            if isinstance(item, dict) and "instance_id" in item:
                                normalize_card(item)

    def _build_context(
        self,
        game_state: dict[str, Any],
        question: str = "",
        *,
        for_planner: bool = False,
    ) -> str:
        self._normalize_game_state_cards(game_state)
        """Pick the active prompt variant for the user-message context.

        Reads MTGACOACH_PROMPT_VARIANT once per call. Honors:
          - 'raw_json' -> _format_game_context_raw_json
          - anything else (or unset) -> _format_game_context (compressed)

        Forwards optional kwargs only when they're non-default to preserve
        the calling convention of legacy callers and tests that patch
        _format_game_context with a simple lambda(state).
        """
        kwargs: dict[str, Any] = {}
        if question:
            kwargs["question"] = question
        compact_local = getattr(self._backend, "prompt_profile", "") == "local_compact"
        if for_planner or compact_local:
            kwargs["for_planner"] = True
        if os.environ.get("MTGACOACH_PROMPT_VARIANT", "default").lower() == "raw_json":
            return self._format_game_context_raw_json(game_state, **kwargs)
        return self._format_game_context(game_state, **kwargs)

    def _format_game_context_raw_json(
        self,
        game_state: dict[str, Any],
        question: str = "",
        *,
        for_planner: bool = False,
    ) -> str:
        """Ablation variant: emit the game_state dict as JSON, no compression.

        Tests Gemini's claim that the structured-English formatting in
        _format_game_context is obsolete for small models like gemma4:e2b.
        Strips obviously-noisy fields (raw_gre_events, internal markers)
        but does NO derivation — the model gets the same dict the rest of
        the coach pipeline sees. Round-trippable, content-faithful, and
        directly comparable to the compressed builder when both are run
        on the same game_state.

        for_planner is accepted for API parity with the compressed builder
        but currently has no effect here.
        """
        cleaned = {k: v for k, v in game_state.items() if k not in self._RAW_JSON_TRIM_FIELDS}
        body = json.dumps(cleaned, ensure_ascii=False, separators=(",", ":"), default=str)
        suffix = f"\n\nThe player asks: {question}" if question else ""
        return f"Game state (JSON):\n{body}{suffix}"

    @staticmethod
    def _grounded_plan_text(mgr: Any, game_state: dict[str, Any]) -> str:
        """The same grounded block the tactical coach uses: ROLE + this turn + facts, then the plan.

        Board facts (clocks, race, lethal flags) are recomputed from this
        advice's snapshot by board_assessment; managers without
        ``strategy_block`` fall back to the plain plan text.
        """
        block = getattr(mgr, "strategy_block", None)
        if callable(block):
            try:
                text = block(game_state)
                if isinstance(text, str):
                    return text
            except Exception as e:
                logger.debug(f"Grounded plan block failed (using plan text): {e}")
        return mgr.plan_text() or ""

    @staticmethod
    def _plan_framing_instruction(plan_block: str, *, our_turn: bool, plan_changed: bool) -> str:
        """Return the GAME PLAN prompt suffix, gated by when to recite it aloud.

        The plan stays in the prompt as context either way (so advice is
        plan-aware), but it's only *spoken* on the opponent's turn or when the
        win strategy just changed. On our own turn with an unchanged plan it's
        silent background and the model gives just the concrete play. Returns ""
        when there is no plan yet.
        """
        if not plan_block:
            return ""
        recite = (not our_turn) or plan_changed
        if recite:
            return (
                "\n\n" + plan_block + "\n\nLead with the concrete recommended move FIRST, then briefly "
                "name the plan and how this move advances it."
            )
        return (
            "\n\n" + plan_block + "\n\nUse this game plan as SILENT background only. Do NOT name, recite, "
            "or summarize the plan or win condition in your answer. Give ONLY the "
            "concrete next play and its immediate tactical reason."
        )

    def get_advice(
        self,
        game_state: dict[str, Any],
        question: str | None = None,
        trigger: str | None = None,
        style: str | None = None,
        threat: dict[str, Any] | None = None,
        narration_mode: str | None = None,
    ) -> str:
        """Get coaching advice for the current game state.

        Args:
            game_state: Dict from get_game_state() MCP tool
            question: Optional user question to answer
            trigger: Optional trigger name (e.g., "combat_attackers", "low_life")
            style: Advice style ("concise" or "verbose")
            threat: Optional threat card dict for threat_detected triggers

        Returns:
            Advice string from the LLM
        """

        from arenamcp.language import get_coach_language, is_non_english, language_prompt_instruction
        from arenamcp.match_context import (
            dynamic_strategic_policy,
            prepare_match_context,
            split_deck_reference,
            strategic_policy,
        )
        from arenamcp.narration import narration_policy

        lang = get_coach_language()
        non_english = is_non_english(lang)
        voice_mode = narration_mode or getattr(self, "narration_mode", "advisor")
        self.last_structured_choice = None
        # Model server down (circuit breaker open): no prompt, no call, no
        # 17 s wait — deterministic advice, and "offline" said once.
        if not llm_available(self._backend):
            offline = self._offline_advice(game_state, trigger=trigger, threat=threat, question=question)
            self._notify_advice_hooks(game_state, offline, trigger=trigger, question=question)
            return offline
        self._note_model_available()
        # Priority: explicit arg > object property > default.
        # Accept both new names (quick/chatty) and legacy (concise/verbose).
        selected_style = style if style else getattr(self, "advice_style", "quick")
        raw_key = selected_style.lower()
        if raw_key in ("chatty", "verbose"):
            style_key = "chatty"
        elif raw_key in ("quick", "concise"):
            style_key = "quick"
        else:
            style_key = raw_key
        is_verbose = style_key == "chatty"  # retained name for legacy code below

        # Deterministic Play-first default when winning the die roll (unless an
        # explicit draw-first override / deck note, question, or non-English mode).
        if (
            not question
            and not non_english
            and style_key != "pirate"
            and self._is_choose_starting_player(game_state)
            and not self._has_draw_first_override(game_state)
        ):
            response = (
                "Choose: Play. Going first gives you tempo, mana initiative, and the first threat on board."
                if style_key in ("chatty", "explain")
                else "Choose: Play."
            )
            if structured_advice_enabled():
                choices = build_choices(game_state)
                for idx, act in enumerate(choices, 1):
                    if act.strip().lower() == "choose: play":
                        self.last_structured_choice = {
                            "index": idx,
                            "action": act,
                            "verified": True,
                            "trigger": trigger,
                        }
                        break
            narrator = get_voice_narrator()
            if narrator is not None:
                narrated = narrator(voice_mode, response)
                if narrated is not None:
                    response = narrated
            logger.info("[DECISION] choose_starting_player -> deterministic Play-first advice")
            self._notify_advice_hooks(game_state, response, trigger=trigger, question=question)
            return response

        # A question ("what are my outs?") gets the library inventory; advice
        # gets it when a search/scry/surveil/mill effect is in play.
        game_state = prepare_match_context(game_state, library=True if question else None)
        total_start = time.perf_counter()

        # Build context. _build_context honors MTGACOACH_PROMPT_VARIANT
        # (default | raw_json) — see _format_game_context_raw_json for the
        # compression-ablation rationale.
        context_start = time.perf_counter()
        context = self._build_context(game_state)
        context_time = (time.perf_counter() - context_start) * 1000

        # Get card name words to exclude from overuse tracking
        card_words = self._extract_card_name_words(game_state)

        # Check for overused words to avoid (excluding card names)
        blacklisted = [] if non_english else self._word_tracker.get_blacklisted(exclude_words=card_words)

        # Build dynamic system prompt
        system_prompt = self._system_prompt

        if blacklisted:
            avoid_list = ", ".join(blacklisted)
            system_prompt += (
                f"\n\nIMPORTANT: Avoid using these overused words: {avoid_list}. Use different phrasing."
            )
            logger.debug(f"Blacklisted words: {blacklisted}")

        # PHASE 2: Inject decision-specific guidance when a decision is pending
        decision_context = game_state.get("decision_context")
        if decision_context:
            dec_type = decision_context.get("type", "unknown")
            decision_guidance = DECISION_PROMPTS.get(dec_type)
            if decision_guidance:
                system_prompt += f"\n\n{decision_guidance}"
                logger.debug(f"Injected decision prompt for type: {dec_type}")

        # Build user message (style_key / is_verbose resolved above)

        if question:
            if is_verbose:
                user_message = (
                    f"{context}\n\nThe player asks: {question}\nProvide a thorough answer with reasoning."
                )
            else:
                user_message = f"{context}\n\nThe player asks: {question}"
        elif trigger:
            if is_verbose:
                trigger_descriptions = {
                    "new_turn": "Your turn just started (Main 1). What is the best play and why? Consider alternatives.",
                    "opponent_turn": (
                        "Opponent's turn just started. Analyze their board, strategy, and game plan. "
                        "What threats should we prepare for? "
                        "What should we do on our next turn to counter them? "
                        "Explain your reasoning."
                    ),
                    "land_played": "A land was just played. What is the best next play? Explain why.",
                    "spell_resolved": "A spell just resolved. What is the best next play? Explain why.",
                    "priority_gained": "You have priority. Should you respond or pass? Explain your reasoning.",
                    "combat_attackers": "Combat: Declare attackers. Which creatures should attack and why? Default: attack with ALL eligible creatures unless you have a specific reason to hold one back (e.g., need a blocker to survive crackback). Explain the combat math.",
                    "combat_blockers": 'Combat: Opponent is attacking. How should you block and why? Name the attacker each blocker blocks ("Block [attacker] with [blocker]") and explain the trade-offs.',
                    "low_life": "Your life is dangerously low! What's the survival plan? Explain the reasoning.",
                    "opponent_low_life": "Opponent's life is low — can you finish them? Explain the line.",
                    "stack_spell": "Something was just cast. Should you respond or let it resolve? Explain why.",
                    "stack_spell_yours": "Your spell is on the stack. Pass priority or hold? Explain your reasoning.",
                    "stack_spell_opponent": "Opponent just cast something. Should you respond or let it resolve? Explain why.",
                    "user_request": "Give detailed strategic advice for this moment with reasoning.",
                    "decision_required": "Decision required (scry, discard, target, mulligan, etc). What should the player choose and why?",
                    "threat_detected": "ALERT: A dangerous card just hit the battlefield! Explain the threat and how to deal with it.",
                    "losing_badly": "The board state looks very bad. Assess honestly: can we come back, or should we concede and save time?",
                }
            else:
                trigger_descriptions = {
                    "new_turn": "Your turn just started (Main 1). What is the ONE best play right now?",
                    "opponent_turn": (
                        "Opponent's turn just started. Briefly analyze their board and strategy. "
                        "What is their game plan? What threats should we prepare for? "
                        "What should we do on our next turn to counter them? "
                        "Keep it to 2-3 sentences focused on opponent's strategy and your plan."
                    ),
                    "land_played": "A land was just played. What is the ONE next play?",
                    "spell_resolved": "A spell just resolved. What is the ONE next play?",
                    "priority_gained": "You have priority. Respond or pass?",
                    "combat_attackers": "Combat: Declare attackers. Which creatures should attack? Default: attack with ALL eligible creatures unless you have a specific reason to hold one back (e.g., need a blocker to survive crackback).",
                    "combat_blockers": 'Combat: Opponent is attacking. How should you block? Name the attacker each blocker blocks ("Block [attacker] with [blocker]").',
                    "low_life": "Your life is dangerously low! What's the survival plan?",
                    "opponent_low_life": "Opponent's life is low — can you finish them?",
                    "stack_spell": "Something was just cast. Respond or let it resolve?",
                    "stack_spell_yours": "Your spell is on the stack. Pass priority or hold?",
                    "stack_spell_opponent": "Opponent just cast something. Respond or let it resolve?",
                    "user_request": "Give quick strategic advice for this moment.",
                    "decision_required": "Decision required (scry, discard, target, mulligan, etc). What should the player choose?",
                    "threat_detected": "ALERT: A dangerous card just hit the battlefield!",
                    "losing_badly": "Board looks dire. Can we come back or should we concede?",
                }
            if trigger == "threat_detected" and threat:
                trigger_desc = self._build_threat_trigger_description(
                    game_state,
                    threat,
                    is_verbose=is_verbose,
                )
            else:
                trigger_desc = trigger_descriptions.get(trigger, f"Trigger: {trigger}")
            user_message = f"{context}\n\n{trigger_desc}"
        else:
            if is_verbose:
                user_message = f"{context}\n\nWhat's the best play right now? Explain your reasoning."
            else:
                user_message = f"{context}\n\nWhat's the best play right now?"

        # Structured answer: number the legal actions and ask for
        # {"action": N, "say": ...} so the pick is legal by construction.
        # Questions stay free text.
        structured_choices: list[str] = []
        if not question and structured_advice_enabled():
            structured_choices = build_choices(game_state)
            if structured_choices:
                user_message += "\n\n" + format_choices(structured_choices)

        # Log backend diagnostics
        backend_info = self.get_backend_info()
        logger.info(
            f"[BACKEND] {backend_info['backend_name']} | model={backend_info['model']} | style={style_key}"
        )

        # style_key and is_verbose were already computed above for trigger descriptions

        # ── QUICK prompt ──────────────────────────────────────────────────
        # Single sentence, imperative, speakable in under 5 seconds.
        _quick_prompt = DEFAULT_SYSTEM_PROMPT.replace(
            "Keep responses concise (2-3 sentences max) since they'll be spoken aloud.\n"
            "Focus ONLY on the final strategic recommendation.\n"
            'Do NOT show your thinking process, "reasoning", or "corrections".\n'
            "Do NOT use internal monologue tags like [plan] or [thought].\n"
            'Do NOT second-guess yourself in the text (e.g., "Wait, I need to check...").\n'
            "Be authoritative and decisive. Start your response immediately with the command.",
            "QUICK MODE: respond in ONE short imperative sentence, under 15 words. "
            "Just the action — no reasoning, no alternatives, no hedging. "
            'Examples: "Play Forest." "Cast Lightning Bolt on the dragon." '
            '"Attack with all creatures." "Pass priority." '
            "If the play truly requires context, use 2 short sentences max — "
            "but prefer one. Never exceed 20 words total.",
        ).replace(
            "Output directly as the coach. No preamble, no meta-commentary.",
            "Output directly as the coach. No preamble. No meta-commentary. One sentence.",
        )

        # ── CHATTY prompt ─────────────────────────────────────────────────
        # Multiple sentences, explain the WHY, mention alternatives/tradeoffs,
        # feel conversational. Still capped so TTS doesn't run forever.
        _chatty_prompt = DEFAULT_SYSTEM_PROMPT.replace(
            "Keep responses concise (2-3 sentences max) since they'll be spoken aloud.\n"
            "Focus ONLY on the final strategic recommendation.\n"
            'Do NOT show your thinking process, "reasoning", or "corrections".\n'
            "Do NOT use internal monologue tags like [plan] or [thought].\n"
            'Do NOT second-guess yourself in the text (e.g., "Wait, I need to check...").\n'
            "Be authoritative and decisive. Start your response immediately with the command.",
            "CHATTY MODE: give a conversational, natural-sounding recommendation "
            "of 3 to 5 sentences. Lead with the recommended play, then explain "
            "WHY it's right: the game state reasoning, combat math, or the "
            "tradeoff vs the most obvious alternative. Mention any relevant "
            "threat you're playing around. Speak like a friend watching over "
            "your shoulder — warm but focused. Cap it at ~80 words so speech "
            "stays under ~25 seconds. Still no internal monologue tags or "
            "self-correction — just deliver the reasoning cleanly.",
        ).replace(
            "Output directly as the coach. No preamble, no meta-commentary.",
            "Output directly as the coach. No preamble or meta-commentary — "
            "just lead with the play and explain the thinking.",
        )

        prompts = {
            "quick": _quick_prompt,
            "chatty": _chatty_prompt,
            # Legacy aliases still work
            "concise": _quick_prompt,
            "verbose": _chatty_prompt,
            "normal": DEFAULT_SYSTEM_PROMPT,
            "explain": DEFAULT_SYSTEM_PROMPT.replace(
                "Keep responses concise (2-3 sentences max)",
                "Explain your reasoning clearly but briefly.",
            )
            + "\nInclude a short explanation of WHY this is the best line.",
            "pirate": "You are a ruthless pirate captain coaching a swabby! Speak like a pirate! Yarr! Keep it short!",
        }

        from arenamcp.coach_prompts import situational_coach_addendum, situational_coach_prompt
        from arenamcp.situational_rules import deck_subjects, dynamic_subjects

        # Match-immutable system prefix: keep situational rules for our own deck,
        # static deck reference head, and playbook core before any volatile state so
        # vLLM's prefix cache matches across turns even when the opponent introduces
        # new subjects (Equipment, SOS mechanics) or the game plan/RAG updates.
        match_subjects = deck_subjects(game_state)
        extra_subjects = dynamic_subjects(
            game_state,
            extra_text=game_state.get("legal_actions") or [],
            match_subjects=match_subjects,
        )
        base_prompt = prompts.get(style_key, _quick_prompt)
        effective_system_prompt = (
            situational_coach_prompt(base_prompt, match_subjects) + "\n" + strategic_policy(match_subjects)
        )
        effective_system_prompt += "\n\n" + narration_policy(voice_mode)

        ref_head, ref_rules = split_deck_reference(game_state.get("deck_reference") or "")
        if ref_head:
            effective_system_prompt += "\n\n" + ref_head

        playbook_core = ""
        playbook_tail = ""
        if self._deck_playbook is not None:
            playbook_full = self._deck_playbook.decision_context(game_state)
            try:
                from arenamcp.deck_strategy import DeckPlaybook

                if type(self._deck_playbook) is DeckPlaybook:
                    fields, core = DeckPlaybook._decision_context_lines(self._deck_playbook, game_state)
                    if (
                        type(fields) is list
                        and all(type(field) is str for field in fields)
                        and type(core) is set
                        and all(type(index) is int and 0 <= index < len(fields) for index in core)
                        and "\n".join(fields) == playbook_full
                    ):
                        playbook_core = "\n".join(
                            field for index, field in enumerate(fields) if index in core
                        )
                        playbook_tail = "\n".join(
                            field for index, field in enumerate(fields) if index not in core
                        )
                    else:
                        playbook_tail = playbook_full
                else:
                    playbook_tail = playbook_full
            except Exception:
                playbook_tail = playbook_full
        if playbook_core:
            effective_system_prompt += "\n\n" + playbook_core

        if non_english:
            lang_instruction = language_prompt_instruction(
                lang,
                json_prose_fields=("say",) if structured_choices else None,
            )
            if lang_instruction:
                effective_system_prompt += "\n\n" + lang_instruction

        dynamic_context = ""

        # Inject dynamic deck strategy when no structured playbook is active
        if self._deck_strategy and self._deck_playbook is None:
            dynamic_context += (
                f"\n\nDECK STRATEGY:\n{self._deck_strategy}"
                "\n\nALWAYS consider this strategy when advising. Prioritize plays that:"
                "\n- Set up or execute the combos/synergies listed above"
                "\n- Advance the deck's win condition"
                "\n- Follow the ideal play pattern for the current game phase"
                "\nBriefly explain WHY a play matters for the deck's plan "
                "(e.g. 'Cast X — triggers Kodama for a free land, setting up combo next turn')."
            )

        # Persistent GAME PLAN: refresh in the background, then frame the
        # advice as the next STEP in that plan. Fully guarded — a plan failure
        # must never break advice generation.
        #
        # Reciting the hierarchical plan/win aloud on EVERY turn is repetitive.
        # Speak it only on the opponent's turn (less to do — strategy recap is
        # useful) or when the win strategy just changed; on our own turn with an
        # unchanged plan, keep it as silent background and just give the play.
        # (When tactical coaching drives, advice goes through the planner, which narrates
        # the plan there.)
        try:
            mgr = self._ensure_game_plan_mgr()
            if mgr is not None:
                # Turn ownership controls spoken framing; refresh scheduling
                # separately yields to live-stack decisions and active workers.
                local_seat = None
                for p in game_state.get("players", []) or []:
                    if p.get("is_local"):
                        local_seat = p.get("seat_id")
                        break
                active_player = (game_state.get("turn", {}) or {}).get("active_player")
                our_turn = local_seat is None or active_player == local_seat
                mgr.observe(game_state)
                mgr.seed(self._deck_strategy)
                mgr.request_reform(game_state)
                intro_after = mgr.coach_intro()
                plan_changed = bool(intro_after) and intro_after != getattr(
                    self, "_last_advised_plan_intro", ""
                )
                self._last_advised_plan_intro = intro_after
                dynamic_context += self._plan_framing_instruction(
                    self._grounded_plan_text(mgr, game_state), our_turn=our_turn, plan_changed=plan_changed
                )
        except Exception as e:
            logger.debug(f"Game-plan injection failed (non-fatal): {e}")

        # Re-inject blacklisted words and decision guidance into effective prompt
        if blacklisted:
            avoid_list = ", ".join(blacklisted)
            dynamic_context += (
                f"\n\nIMPORTANT: Avoid using these overused words: {avoid_list}. Use different phrasing."
            )

        if decision_context:
            dec_type = decision_context.get("type", "unknown")
            decision_guidance = DECISION_PROMPTS.get(dec_type)
            if decision_guidance:
                dynamic_context += f"\n\n{decision_guidance}"

        # RAG: Inject relevant MTG rules for this situation
        try:
            if self._rules_db is None:
                from arenamcp.rules_db import RulesDB

                self._rules_db = RulesDB()
            rules = self._rules_db.get_rules_for_situation(game_state, trigger, limit=5)
            if rules:
                rules_lines = [f"- Rule {r['number']}: {r['text']}" for r in rules]
                dynamic_context += (
                    "\n\nRELEVANT MTG RULES (official — these override any conflicting assumptions):\n"
                    + "\n".join(rules_lines)
                )
                logger.debug(f"Injected {len(rules)} rules: {[r['number'] for r in rules]}")
        except Exception as e:
            logger.warning(f"Rules RAG error (non-fatal): {e}")

        # Stable system + deck prefix; dynamic rules/plans/board ride in user_message.
        extra_rules_parts = [
            situational_coach_addendum(base_prompt, extra_subjects),
            dynamic_strategic_policy(extra_subjects),
        ]
        extra_rules = "\n\n".join(part for part in extra_rules_parts if part)
        prefix_parts = [
            part for part in (ref_rules, playbook_tail, extra_rules, dynamic_context.strip()) if part
        ]
        if prefix_parts:
            user_message = "\n\n".join(prefix_parts) + "\n\n" + user_message

        # OPTIMIZATION: Log prompt size with token estimate
        prompt_chars = len(effective_system_prompt) + len(user_message)
        prompt_tokens_est = self._estimate_tokens(effective_system_prompt + user_message)
        context_lines = context.count("\n") + 1
        logger.info(
            f"[PROMPT] {context_lines} lines, {prompt_chars} chars, ~{prompt_tokens_est} tokens | context: {context_time:.1f}ms"
        )

        # Get response with timeout to prevent hanging on slow models.
        # IMPORTANT: The external timeout MUST be longer than the backend's
        # internal timeout (timeout_s) so the backend releases its lock first.
        # If the external timeout fires first, the backend thread still holds
        # the lock, causing cascading lock-busy failures on subsequent calls
        # which triggers unnecessary restarts.
        backend_timeout = getattr(self._backend, "timeout_s", 12.0)
        api_timeout = max(backend_timeout + 5, 15)
        api_start = time.perf_counter()
        import concurrent.futures

        executor = concurrent.futures.ThreadPoolExecutor(max_workers=1)
        complete_kwargs = (
            {"request_timeout_s": api_timeout} if isinstance(self._backend, ProxyBackend) else {}
        )
        # A saturated server sends no first token at all (18:52:59 on
        # 2026-10-06): give up then instead of after the whole budget.
        # Questions are coach.question.
        advice_dec_type = (decision_context or {}).get("type", "") if decision_context else ""
        if question:
            advice_call_class = "coach.question"
        elif advice_dec_type in ("mulligan", "mulligan_bottom"):
            advice_call_class = "decision.mulligan"
        else:
            advice_call_class = "coach.advice"
        complete_kwargs.update(
            accepted_call_kwargs(
                self._backend,
                call_class=advice_call_class,
                first_token_timeout_s=min(self._ADVICE_FIRST_TOKEN_TIMEOUT_S, max(1.0, api_timeout - 2.0)),
            )
        )
        future = executor.submit(
            self._backend.complete,
            effective_system_prompt,
            user_message,
            1000,
            **complete_kwargs,
        )
        try:
            response = future.result(timeout=api_timeout)
        except concurrent.futures.TimeoutError:
            logger.warning(
                f"LLM API call timed out after {api_timeout}s (model may be too slow for real-time coaching)"
            )
            # Return error string (not empty) to avoid triggering the
            # consecutive-empty-response restart counter in standalone.py
            response = f"{BACKEND_ERROR_PREFIX} LLM timed out after {api_timeout}s"
        # shutdown(wait=False) only abandons the thread; the SDK-level
        # request_timeout_s above is what actually unblocks it. Without
        # that, every hung backend call leaks a thread forever.
        executor.shutdown(wait=False)
        api_time = (time.perf_counter() - api_start) * 1000

        if is_unavailable_text(response):
            # The breaker opened while this call was being prepared.
            offline = self._offline_advice(game_state, trigger=trigger, threat=threat, question=question)
            self._notify_advice_hooks(game_state, offline, trigger=trigger, question=question)
            return offline

        if trigger == "threat_detected" and threat and (not response or is_backend_error_text(response)):
            response = self._build_threat_fallback(game_state, threat)

        # POST-PROCESSING: Validate and fix common LLM issues (especially for smaller models)
        verified_action: str | None = None
        self.last_structured_choice = None
        if structured_choices and response and not is_backend_error_text(response):
            parsed = parse_structured_advice(response, structured_choices)
            if parsed is not None:
                response = parsed.say
                if is_verified(parsed, game_state):
                    verified_action = parsed.action
                self.last_structured_choice = {
                    "index": parsed.index,
                    "action": parsed.action,
                    "verified": verified_action is not None,
                    "trigger": trigger,
                }
                logger.info(
                    f"[STRUCTURED] choice={parsed.index} action={parsed.action!r} "
                    f"verified={verified_action is not None}"
                )
            else:
                logger.info("[STRUCTURED] unparseable reply — free-text path")
                if response.lstrip().startswith("{"):
                    # Never speak raw JSON punctuation.
                    response = re.sub(r'[{}"]|\b(?:action|say)\b\s*:', " ", response)

        # Local fallback text is already the solver's answer, tagged and
        # speakable. Post-processing rewrote it: the legal-action replacement
        # turned the threat line into "Block with: Diviner of Victory" while
        # the computed optimal blocks were no blocks (18:51:49, 2026-10-06).
        if not is_local_fallback_text(response):
            response = self._postprocess_advice(
                response,
                game_state,
                style=style_key,
                verified_action=verified_action,
            )

        if trigger == "threat_detected" and threat:
            threat_name = str(threat.get("name", "") or "").strip()
            if threat_name and threat_name.lower() not in response.lower():
                if lang == "ru":
                    response = f"{threat_name} — главная угроза. {response}"
                else:
                    response = f"{threat_name} is the key threat. {response}"

        # Keep legal-action checks in their existing imperative vocabulary,
        # then frame only the resulting recommendation as an intended play.
        # Direct answers retain their model-written phrasing.
        if not question and not non_english:
            narrator = get_voice_narrator()
            if narrator is not None:
                narrated = narrator(voice_mode, response)
                if narrated is not None:
                    response = narrated

        if not non_english:
            self._word_tracker.record(response, exclude_words=card_words)

        total_time = (time.perf_counter() - total_start) * 1000
        logger.info(
            f"[TIMING] API call: {api_time:.0f}ms, total: {total_time:.0f}ms, response: {len(response)} chars"
        )

        self._notify_advice_hooks(game_state, response, trigger=trigger, question=question)
        return response
