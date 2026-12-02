"""Per-model call settings: thinking effort follows the model served, not the alias.

One table (:data:`MODEL_ROWS`) holds, per model family, the reasoning effort
used for decisions, plan calls, playbook builds and the announcer. The family
comes from the model the gateway actually served (the response's ``model``
field, logged by the proxy as ``served_model``); until the first response
arrives the configured alias is the best available guess. An unknown served
model leaves the caller's request untouched and logs one line naming it. A
developer can override any row per machine with ``ARENAMCP_THINKING_ROWS``
(JSON) to pit one thinking setting against another without a code change.
"""

from __future__ import annotations

import json
import logging
import os

logger = logging.getLogger(__name__)

# Call-class groups a row can set. Everything else (coach.*, draft.*, vision,
# auto.*, background.win_plan/set_primer/postmatch) is left as requested.
GROUPS = ("decision", "plan", "playbook", "announcer", "probe")

# Policy values inside a row:
#   "none"/"low"/"medium"/"high"/"max"  force this effort
#   "cap_low"                           high/max become low, anything else unchanged
#   None                                leave the caller's request unchanged
VALID_POLICIES = frozenset({"none", "low", "medium", "high", "max", "cap_low"})

# GLM (behind the "current" alias since 2026-11-03): routine decisions stay
# unthinking when requested as None/"none", while E4 pivotal or explicit "low"
# decision calls are capped at bounded low effort (NN2) so live clock stays safe;
# plan calls remain capped at low; playbook/announcer/probe without thinking.
GLM_ROW = {
    "decision": "cap_low",
    "plan": "cap_low",
    "playbook": "none",
    "announcer": "none",
    "probe": "none",
}
DEEPSEEK_ROW = {
    **GLM_ROW,
    "decision": "none",
}
# OpenRouter test models (or-*): never think, so a head-to-head run compares
# models and not thinking budgets. 2026-11-09 23:24 (match eedf1ae3): Gemma 4
# 26B at "low" spent 4,613 thinking tokens on a plan, 17 s at the median and
# 43 s at worst; five of ten plan calls were cancelled and no plan existed
# until turn 5. The served model spends about 320 tokens and 7 s on the same
# call.
OPENROUTER_TEST_ROW = {
    "decision": "none",
    "plan": "none",
    "playbook": "none",
    "announcer": "none",
    "probe": "none",
}

# Nemotron 3.5 (e.g., nemotron-3.5-super-vl on single Blackwell GPU):
# Same bounded-low tactical profile as GLM (routine decisions unthinking,
# stack/combat/mulligan/pivotal bounded low/medium, game_plan capped at low,
# playbook/announcer/probe unthinking).
NEMOTRON_ROW = {
    "decision": "cap_low",
    "plan": "cap_low",
    "playbook": "none",
    "announcer": "none",
    "probe": "none",
}
# Local Gemma 4 (e.g., gemma-4-26b-a4b-local / coach-champion / coach-canary on GPU 0):
# Base untuned Gemma 4 keeps thinking off unless fine-tuned coach-* LoRA is active.
GEMMA_LOCAL_ROW = {
    "decision": "none",
    "plan": "none",
    "playbook": "none",
    "announcer": "none",
    "probe": "none",
}
COACH_LORA_ROW = {
    "decision": "cap_low",
    "plan": "cap_low",
    "playbook": "none",
    "announcer": "none",
    "probe": "none",
}

MODEL_ROWS = {
    "glm": GLM_ROW,
    "deepseek": DEEPSEEK_ROW,
    "nemotron": NEMOTRON_ROW,
    "gemma": GEMMA_LOCAL_ROW,
    "coach-lora": COACH_LORA_ROW,
    "openrouter-test": OPENROUTER_TEST_ROW,
}

# Unknown models (no matching family): the conservative row leaves the
# caller's request untouched - forcing thinking off could silently degrade an
# uncalibrated model, forcing it on repeats the DeepSeek-week hangs. The row
# exists so ARENAMCP_THINKING_ROWS can pin an unknown model for experiments;
# overrides reach it like any other row.
UNKNOWN_FAMILY_ROW: dict = {}

# Families that get the hosted playbook settings (no thinking, bounded brief).
HOSTED_FAMILIES = frozenset({"glm", "deepseek", "nemotron", "gemma", "coach-lora", "openrouter-test"})

# Families the default-off selective-thinking experiment may run on.
SELECTIVE_FAMILIES = frozenset({"glm", "deepseek"})

# Call classes that receive bounded low thinking (~128 tokens, ~0.9 s at 138 tok/s)
# under a "cap_low" decision policy (stack responses, combat windows, mulligans).
# Routine decision.typed stays unthinking unless stack_active=True or pivotal=True.
BOUNDED_THINKING_CALL_CLASSES = frozenset({"decision.stack", "decision.combat", "decision.mulligan"})
BOUNDED_LOW_THINKING_BUDGET = 128
PIVOTAL_AMPLE_CLOCK_BUDGET = 384
AMPLE_CLOCK_THRESHOLD_S = 10.0


def _bounded_thinking_window(
    call_class: str,
    *,
    stack_active: bool = False,
    pivotal: bool = False,
    combat_active: bool = False,
) -> bool:
    """True when this decision call class warrants bounded low thinking under cap_low."""
    cc = str(call_class or "")
    if cc in BOUNDED_THINKING_CALL_CLASSES:
        return True
    if cc == "decision.plan" and bool(combat_active or pivotal):
        return True
    return cc == "decision.typed" and bool(stack_active or pivotal)


def _bounded_low_thinking_budget() -> int | None:
    """Default 128-token budget for bounded stack/combat/mulligan windows; env-overridable."""
    raw = os.environ.get("ARENAMCP_BOUNDED_THINKING_BUDGET")
    if raw is not None and raw.strip() != "":
        try:
            val = int(raw.strip())
        except ValueError:
            logger.warning("[SETTINGS] Invalid ARENAMCP_BOUNDED_THINKING_BUDGET=%r; using default", raw)
        else:
            return val if val > 0 else None
    return BOUNDED_LOW_THINKING_BUDGET


def group_for_call_class(call_class) -> str:
    """Map a proxy call class onto its row group; "" when the row does not govern it."""
    cc = str(call_class or "")
    if cc.startswith("decision."):
        return "decision"
    if cc == "background.game_plan":
        return "plan"
    if cc == "background.deck_playbook":
        return "playbook"
    if cc == "background.commentary":
        return "announcer"
    if cc == "probe":
        return "probe"
    return ""


def family_from_served(name) -> str:
    """Model family of a served model name; "" when unknown."""
    n = str(name or "").lower()
    if n.startswith("or-"):
        return "openrouter-test"
    if "glm" in n:
        return "glm"
    if "deepseek" in n or "dsv4" in n:
        return "deepseek"
    if "nemotron" in n:
        return "nemotron"
    if n.startswith("coach-"):
        return "coach-lora"
    if "gemma-4" in n:
        return "gemma"
    return ""


def family_from_alias(name) -> str:
    """Best-guess family from the configured alias, used only before the first response.

    Mirrors what the proxy keyed on before served models were tracked: the
    hosted alias behaved like GLM, deepseek/dsv4 aliases like DeepSeek and
    or-* aliases like OpenRouter test models. Any other alias (including a
    direct model name) stayed as requested.
    """
    n = str(name or "").lower()
    if n.startswith("or-"):
        return "openrouter-test"
    if n == "current":
        return "glm"
    if any(s in n for s in ("deepseek", "dsv4")):
        return "deepseek"
    if "nemotron" in n:
        return "nemotron"
    if n.startswith("coach-"):
        return "coach-lora"
    if "gemma-4" in n:
        return "gemma"
    return ""


_OVERRIDES_CACHE: tuple[str, dict] | None = None


def _overrides() -> dict:
    """ARENAMCP_THINKING_ROWS parsed once per distinct value: {family or "*": {group: policy}}."""
    global _OVERRIDES_CACHE
    raw = os.environ.get("ARENAMCP_THINKING_ROWS", "")
    if _OVERRIDES_CACHE is not None and _OVERRIDES_CACHE[0] == raw:
        return _OVERRIDES_CACHE[1]
    parsed: dict[str, dict] = {}
    if raw.strip():
        try:
            data = json.loads(raw)
        except ValueError:
            logger.warning("[SETTINGS] ARENAMCP_THINKING_ROWS is not valid JSON; ignoring it")
            data = None
        if isinstance(data, dict):
            for family, row in data.items():
                if not isinstance(row, dict):
                    continue
                clean = {}
                for group, policy in row.items():
                    # JSON values can be any type; a list or dict policy is
                    # malformed, not an error (TypeError on `in` otherwise).
                    if (
                        isinstance(group, str)
                        and group in GROUPS
                        and isinstance(policy, str)
                        and policy in VALID_POLICIES
                    ):
                        clean[group] = policy
                    else:
                        logger.warning(
                            "[SETTINGS] ARENAMCP_THINKING_ROWS entry %r/%r ignored (unknown group or policy)",
                            family,
                            group,
                        )
                if clean:
                    parsed[str(family)] = clean
    _OVERRIDES_CACHE = (raw, parsed)
    return parsed


def effective_row(family: str, *, idle_playbook: bool = False) -> dict:
    """Base row for a family merged with ARENAMCP_THINKING_ROWS overrides.

    A family-specific override wins over a "*" override; an unknown family has
    no base row (:data:`UNKNOWN_FAMILY_ROW`), so only overrides apply.
    """
    merged = dict(MODEL_ROWS.get(family, UNKNOWN_FAMILY_ROW))
    if idle_playbook and family in {"glm", "deepseek"}:
        merged.pop("playbook", None)  # Allow idle discovery effort before applying machine overrides.
    overrides = _overrides()
    merged.update(overrides.get("*", {}))
    merged.update(overrides.get(family, {}))
    return merged


def apply_policy(row: dict, group: str, reasoning_effort, *, promote_bounded_low: bool = False):
    """Return the effort a row dictates for a group; unchanged when it does not govern it.

    Under ``cap_low``, high/max are capped to ``low``; when ``promote_bounded_low``
    is True (stack/combat/mulligan or stack-active/pivotal typed decisions), an
    unthinking request (None/"none") is promoted to ``low`` while explicit ``none``
    row policies (e.g. DeepSeek, OpenRouter, or an ``ARENAMCP_THINKING_ROWS``
    kill-switch) still force ``none``.
    """
    policy = row.get(group)
    if policy is None:
        return reasoning_effort
    if policy == "cap_low":
        if reasoning_effort in {"high", "max"}:
            return "low"
        if promote_bounded_low and reasoning_effort in (None, "none"):
            return "low"
        return reasoning_effort
    return policy


def alias_effort(
    model,
    call_class: str,
    reasoning_effort,
    *,
    stack_active: bool = False,
    pivotal: bool = False,
):
    """Effort decided from the alias string alone (the pre-response fallback)."""
    promote = _bounded_thinking_window(call_class, stack_active=stack_active, pivotal=pivotal)
    return apply_policy(
        effective_row(family_from_alias(model)),
        group_for_call_class(call_class),
        reasoning_effort,
        promote_bounded_low=promote,
    )


def _served_under_current_alias(backend) -> str | None:
    """The served model name when it was noted for the alias currently configured.

    A gateway response names the model that request's alias ran. When the
    caller switches ``backend.model`` afterwards (standalone ``set_backend``
    and the coach's backend switch both mutate the live instance), the
    previously noted name describes the old routing and must not classify the
    new one - so it is trusted only when its provenance matches.
    """
    served = getattr(backend, "last_served_model", None)
    if not isinstance(served, str) or not served:
        return None
    noted_alias = getattr(backend, "last_served_alias", None)
    if not isinstance(noted_alias, str) or not noted_alias:
        return None  # no provenance recorded: cannot prove it matches
    alias = getattr(backend, "model", "")
    if not isinstance(alias, str):
        alias = ""
    return served if noted_alias == alias else None


def _resolve_family(backend) -> tuple[str, str]:
    """(family, name-used) for a backend; served model wins over the alias.

    The served name counts only when it was noted for the alias currently
    configured (see :func:`_served_under_current_alias`); otherwise the alias
    is the best available guess until the next response arrives.
    """
    served = _served_under_current_alias(backend)
    alias = getattr(backend, "model", "")
    if not isinstance(alias, str):
        alias = ""
    if served:
        family = family_from_served(served)
        # Some gateways echo the alias back as the served name ("current");
        # classify that through the alias table instead of calling it unknown.
        if not family and served == alias:
            family = family_from_alias(alias)
        return family, str(served)
    return family_from_alias(alias), str(alias or "")


def served_name_for_backend(backend) -> str:
    """Model name for family gates: the provenance-checked served name, else the alias.

    Gates that only need a name to classify (selective thinking) must not read
    ``last_served_model`` raw: after an explicit switch the stale name was
    noted under the old alias and describes the model that is no longer
    configured. :func:`_served_under_current_alias` enforces that provenance;
    before any response (or on mismatch) the configured alias is the best
    available guess, exactly as for effort.
    """
    served = _served_under_current_alias(backend)
    if served:
        return served
    alias = getattr(backend, "model", "")
    return alias if isinstance(alias, str) else ""


def family_for_backend(backend) -> str:
    """Family of the model this backend talks to, cached per session.

    Recomputed when the configured alias or the provenance-checked served name
    changes, so each session pays one classification until either moves - an
    explicit model switch rebinds immediately, without waiting for a response.
    """
    served = _served_under_current_alias(backend)
    alias = getattr(backend, "model", "")
    if not isinstance(alias, str):
        alias = ""
    cache = getattr(backend, "_call_settings_family", None)
    if isinstance(cache, tuple) and len(cache) == 3 and cache[:2] == (alias, served):
        return cache[2]
    family, _ = _resolve_family(backend)
    try:
        backend._call_settings_family = (alias, served, family)
    except Exception:  # pragma: no cover - exotic backend objects
        pass
    return family


def effort_for_backend(
    backend,
    call_class: str,
    reasoning_effort,
    *,
    idle_playbook: bool = False,
    stack_active: bool = False,
    pivotal: bool = False,
    combat_active: bool = False,
):
    """Effort for a call on ``backend``, decided from the model actually served."""
    promote = _bounded_thinking_window(
        call_class, stack_active=stack_active, pivotal=pivotal, combat_active=combat_active
    )
    family, name = _resolve_family(backend)
    if not family:
        seen = getattr(backend, "_call_settings_unknown_logged", None)
        if seen != name:
            try:
                backend._call_settings_unknown_logged = name
            except Exception:  # pragma: no cover - exotic backend objects
                pass
            logger.info(
                "[SETTINGS] no call-settings row for model '%s'; leaving thinking settings as requested",
                name,
            )
        # Conservative unknown policy (UNKNOWN_FAMILY_ROW): leave the request
        # as asked - but overrides still reach it so an experiment can pin an
        # unknown model's row.
        return apply_policy(
            effective_row(""),
            group_for_call_class(call_class),
            reasoning_effort,
            promote_bounded_low=promote,
        )
    return apply_policy(
        effective_row(family, idle_playbook=idle_playbook),
        group_for_call_class(call_class),
        reasoning_effort,
        promote_bounded_low=promote,
    )


def decision_thinking_budget(
    backend,
    call_class: str,
    *,
    requested_effort,
    effective_effort,
    explicit_budget: int | None = None,
    stack_active: bool = False,
    pivotal: bool = False,
    combat_active: bool = False,
    remaining_clock_s: float | None = None,
) -> int | None:
    """Explicit thinking-token cap for bounded live decisions on GLM/DeepSeek, else None.

    - Pivotal windows (``requested_effort`` in ``{"high", "max"}`` or ``pivotal=True``)
      use ``pivotal_thinking_token_budget()`` (default 256), expanding up to
      :data:`PIVOTAL_AMPLE_CLOCK_BUDGET` (384) when ``remaining_clock_s`` indicates
      ample clock (``>= 10.0`` s) and ``ARENAMCP_PIVOTAL_THINKING_BUDGET`` is unset.
    - Bounded stack / combat / mulligan / stack-active windows use
      :data:`BOUNDED_LOW_THINKING_BUDGET` (128).
    - ``background.game_plan`` and kill-switched ``effective_effort == "none"`` calls
      always return ``None``.
    """
    if group_for_call_class(call_class) != "decision":
        return None
    if effective_effort in (None, "none"):
        return None
    if family_for_backend(backend) not in {"glm", "deepseek", "nemotron", "coach-lora"}:
        return None
    raw_env = os.environ.get("ARENAMCP_DECISION_THINKING_BUDGET")
    if raw_env is not None and raw_env.strip() != "":
        try:
            env_val = int(raw_env.strip())
        except ValueError:
            logger.warning("[SETTINGS] Invalid ARENAMCP_DECISION_THINKING_BUDGET=%r; ignoring it", raw_env)
        else:
            if env_val <= 0:
                if env_val < 0:
                    logger.warning(
                        "[SETTINGS] Negative ARENAMCP_DECISION_THINKING_BUDGET=%r disables token budget",
                        raw_env,
                    )
                return None
            return env_val
    if explicit_budget is not None:
        return explicit_budget if explicit_budget > 0 else None
    is_pivotal = requested_effort in {"high", "max"} or bool(pivotal)
    if is_pivotal and effective_effort == "low":
        from arenamcp.selective_thinking import pivotal_thinking_token_budget

        capped = pivotal_thinking_token_budget()
        if capped <= 0:
            return None
        pivotal_env_pinned = bool(os.environ.get("ARENAMCP_PIVOTAL_THINKING_BUDGET", "").strip())
        if (
            not pivotal_env_pinned
            and remaining_clock_s is not None
            and remaining_clock_s >= AMPLE_CLOCK_THRESHOLD_S
        ):
            return max(capped, PIVOTAL_AMPLE_CLOCK_BUDGET)
        return capped
    if effective_effort == "low" and _bounded_thinking_window(
        call_class, stack_active=stack_active, pivotal=False, combat_active=combat_active
    ):
        return _bounded_low_thinking_budget()
    return None
