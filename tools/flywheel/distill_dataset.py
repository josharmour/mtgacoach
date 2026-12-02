"""Stage 3B Same-State Counterfactual Distillation & Preference Dataset Builder.

Strictly Anti-MageZero by construction:
  1. Zero simulator dependency — operates exclusively on real harvested
     ``state_snapshot`` + ``pending_decision`` cases from MTGA Coach match bundles
     (rejects Forge/MageZero/synthetic simulator rollouts).
  2. Byte-identical production prompts — renders training prompts through
     ``arenamcp.action_planner.ActionPlanner`` (or verifies exact production
     system-prompt contract), eliminating prompt/schema drift.
  3. Hard Anti-MageZero quality filters — fails closed if batch fallback rate
     exceeds 10%, drops matches exceeding 10% fallback, excludes ``<2``-option
     non-decisions, rejects unprovenanced or weak-teacher records, caps
     pass-reflex / land-drop / no-block skew, detects hardcoded all-in combat
     reflexes, balances across MTGA formats and functional card roles, and
     forbids cross-game win/loss DPO pairs.
  4. Same-state counterfactual verification & fast-thinking distillation —
     verifies each candidate rollout on the exact same ``state_snapshot`` via
     symbolic legality, non-self-harm targeting, and board-fact consistency;
     compresses optimal teacher reasoning to ``<= 256`` reasoning tokens + exact
     strict JSON output for SFT; emits strictly same-state DPO and GRPO groups.
  5. Strict Match-ID split isolation & fail-closed PII/secret gate — guarantees
     disjoint ``train``/``val``/``test`` match IDs, excludes held-out benchmark
     case IDs (B3/B3-v2), hashes match IDs, and aborts on any detected secret,
     email, Arena handle, home path, or account/player identifier.
"""

from __future__ import annotations

import argparse
import collections
import copy
import dataclasses
import gzip
import hashlib
import json
import math
import re
import threading
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# Hard Anti-MageZero Policy Constants
# ---------------------------------------------------------------------------

MAX_BATCH_FALLBACK_RATE = 0.10
MAX_MATCH_FALLBACK_RATE = 0.10
MIN_DECISION_OPTIONS = 2
DEFAULT_MAX_REASONING_TOKENS = 256

# Skew ceilings to prevent pass/land-drop/no-block reflexes (docs/forge-selfplay-guidance.md §1, §M).
DEFAULT_MAX_PASS_SHARE = 0.35
DEFAULT_MAX_LAND_DROP_SHARE = 0.30
DEFAULT_MAX_NO_BLOCK_SHARE = 0.45
ALL_IN_ATTACK_REFLEX_THRESHOLD = 0.95
ALL_IN_ATTACK_MIN_SAMPLES = 10

# Formats valid for real MTGA production coaching (rejects Commander/Marvel/Forge distributions).
ALLOWED_MTGA_FORMATS = frozenset(
    {
        "brawl",
        "brawl ladder",
        "standard",
        "historic",
        "timeless",
        "alchemy",
        "explorer",
        "pioneer",
        "ladder",
        "draft",
        "sealed",
        "limited",
        "premierdraft",
        "quickdraft",
        "traditionaldraft",
        "play",
        "ranked",
    }
)

BANNED_SIMULATOR_SOURCES = frozenset(
    {
        "forge",
        "forge_shim",
        "forge-shim",
        "magezero",
        "mage_zero",
        "mage-zero",
        "synthetic_selfplay",
        "selfplay_sim",
    }
)

# Functional card/decision roles (Addendum 5 + B3-v2 hard strata).
FUNCTIONAL_ROLES = (
    "REMOVAL",
    "COUNTER",
    "COMBAT",
    "AURA",
    "STACK",
    "MULLIGAN",
    "TUTOR",
    "RAMP",
    "DRAW",
    "PROTECTION",
    "RECURSION",
    "OTHER",
)

# Fallback / deterministic policies that must never be mistaken for LLM decisions.
FALLBACK_POLICY_PREFIXES = (
    "fallback",
    "board_math",
    "targeting_fallback",
    "planner_combat_recovery",
    "planner_commander_identity",
    "planner_crackback_guard",
    "native_sole_pass",
    "single_option",
    "drain_loop",
    "select_from_groups_safe_default",
    "watchdog",
)

# ---------------------------------------------------------------------------
# Fail-Closed Exceptions
# ---------------------------------------------------------------------------


class AntiMageZeroError(ValueError):
    """Base error raised when a hard Anti-MageZero guardrail is violated."""


class FallbackRateExceededError(AntiMageZeroError):
    """Raised when a batch exceeds the maximum permitted fallback rate (>10%)."""


class CrossGameDPOError(AntiMageZeroError):
    """Raised when attempting to form a DPO preference pair across different states/games."""


class SimulatorDataRejectedError(AntiMageZeroError):
    """Raised when simulator/self-play records (Forge/MageZero) are passed in strict mode."""


class PromptContractError(AntiMageZeroError):
    """Raised when a prompt does not match the byte-identical ActionPlanner contract."""


class HardcodedReflexDetectedError(AntiMageZeroError):
    """Raised when an input corpus exhibits hardcoded reflex signatures (e.g., always_all_in)."""


class PIILeakDetectedError(AntiMageZeroError):
    """Raised fail-closed whenever PII, secrets, or private identifiers survive redaction."""


class SplitLeakageError(AntiMageZeroError):
    """Raised if any match_id or held-out benchmark case leaks across splits."""


# ---------------------------------------------------------------------------
# PII / Secret Scanning (Fail-Closed Gate)
# ---------------------------------------------------------------------------

PRIVATE_KEY_NAMES = frozenset(
    {
        "match_id",
        "arena_match_id",
        "event_id",
        "install_id",
        "account_id",
        "user_id",
        "player_id",
        "player_name",
        "player_names",
        "opponent_name",
        "opponent_names",
        "display_name",
        "email",
        "username",
        "usernames",
        "screen_name",
        "license_key",
        "api_key",
        "authorization",
        "auth_token",
        "access_token",
    }
)

_PII_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("email", re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")),
    ("openai_or_litellm_key", re.compile(r"\bsk-(?:or-v1-|proj-|live-|test-)?[A-Za-z0-9_-]{16,}\b")),
    ("github_token", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b")),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("bearer_token", re.compile(r"\bBearer\s+[A-Za-z0-9._-]{16,}\b", re.IGNORECASE)),
    ("arena_screen_name", re.compile(r"\b[A-Za-z][A-Za-z0-9_-]{2,24}#\d{4,6}\b")),
    (
        "local_home_path",
        re.compile(r"(?:/Users/[A-Za-z0-9._-]+/|/home/[A-Za-z0-9._-]+/|C:\\Users\\[A-Za-z0-9._-]+\\)"),
    ),
    (
        "account_id_literal",
        re.compile(r"\b(?:account_id|install_id|user_id)\s*[:=]\s*['\"]?[A-Za-z0-9_-]{6,}"),
    ),
)


def _norm_key(key: str) -> str:
    return str(key).lower().replace("_", "").replace("-", "")


_NORMALIZED_PRIVATE_KEYS = frozenset(_norm_key(k) for k in PRIVATE_KEY_NAMES)


def discover_private_identities(payload: Any) -> set[str]:
    """Extract private identifier strings from raw bundle/case dicts prior to scrubbing."""
    found: set[str] = set()

    def _walk(node: Any, in_players: bool = False) -> None:
        if isinstance(node, dict):
            for k, v in node.items():
                nk = _norm_key(str(k))
                is_priv = nk in _NORMALIZED_PRIVATE_KEYS or (in_players and nk in {"name", "id"})
                if is_priv:
                    _collect_scalars(v, found)
                else:
                    _walk(v, in_players=(nk == "players"))
        elif isinstance(node, list):
            for item in node:
                _walk(item, in_players=in_players)

    def _collect_scalars(node: Any, acc: set[str]) -> None:
        if isinstance(node, str):
            s = node.strip()
            if len(s) >= 3 and s.lower() not in {"you", "opponent", "player", "none", "unknown"}:
                acc.add(s)
        elif isinstance(node, dict):
            for val in node.values():
                _collect_scalars(val, acc)
        elif isinstance(node, list):
            for val in node:
                _collect_scalars(val, acc)

    _walk(payload)
    return found


def scrub_private_fields(value: Any, identities: set[str] | frozenset[str] = frozenset()) -> Any:
    """Strip private keys and redact discovered identity literals."""
    ordered = sorted((i for i in identities if i), key=len, reverse=True)

    def _clean(node: Any, in_players: bool = False) -> Any:
        if isinstance(node, dict):
            out: dict[str, Any] = {}
            for k, v in node.items():
                nk = _norm_key(str(k))
                if nk in _NORMALIZED_PRIVATE_KEYS or (in_players and nk in {"name", "id"}):
                    continue
                out[k] = _clean(v, in_players=(nk == "players"))
            return out
        if isinstance(node, list):
            return [_clean(item, in_players=in_players) for item in node]
        if isinstance(node, str) and ordered:
            text = node
            for ident in ordered:
                text = re.sub(re.escape(ident), "[redacted]", text, flags=re.IGNORECASE)
            return text
        return node

    return _clean(value)


def assert_no_pii_or_secrets(
    record: Any,
    *,
    forbidden_literals: set[str] | frozenset[str] = frozenset(),
) -> None:
    """Fail-closed scanner: raises ``PIILeakDetectedError`` if any secret or PII remains."""

    def _check_keys(node: Any, path: str = "") -> None:
        if isinstance(node, dict):
            for k, v in node.items():
                nk = _norm_key(str(k))
                if nk in _NORMALIZED_PRIVATE_KEYS:
                    raise PIILeakDetectedError(f"forbidden private key {k!r} present at {path or 'root'}")
                _check_keys(v, f"{path}.{k}" if path else str(k))
        elif isinstance(node, list):
            for idx, item in enumerate(node):
                _check_keys(item, f"{path}[{idx}]")

    _check_keys(record)

    blob = json.dumps(record, ensure_ascii=False, sort_keys=True)
    for label, pattern in _PII_PATTERNS:
        match = pattern.search(blob)
        if match is not None:
            raise PIILeakDetectedError(f"detected {label} leak in output record")

    for literal in forbidden_literals:
        if literal and len(literal) >= 4 and re.search(re.escape(literal), blob, flags=re.IGNORECASE):
            raise PIILeakDetectedError("detected unredacted source identity literal in output record")


# ---------------------------------------------------------------------------
# Functional Role & Action-Type Classification (Addendum 5)
# ---------------------------------------------------------------------------

_ROLE_REGEXES: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "COUNTER",
        re.compile(r"\bcounter target (?:spell|activated|triggered|noncreature|creature)\b", re.I),
    ),
    (
        "REMOVAL",
        re.compile(
            r"\b(?:destroy target|exile target|deals? \d+ damage to (?:any |target )|target creature gets -\d+/-\d+|"
            r"destroy all|exile all|fight target|sacrifices? a creature)\b",
            re.I,
        ),
    ),
    (
        "AURA",
        re.compile(
            r"\b(?:aura|enchant creature|enchant permanent|equipment|equip\b|attach(?:ed)? to)\b",
            re.I,
        ),
    ),
    (
        "PROTECTION",
        re.compile(
            r"\b(?:hexproof|shroud|indestructible|protection from|ward\b|phase out|phases out|"
            r"exile [^.\n]*then return)\b",
            re.I,
        ),
    ),
    ("TUTOR", re.compile(r"\bsearch your library\b", re.I)),
    (
        "RECURSION",
        re.compile(
            r"\breturn target [^.\n]* from your graveyard\b|\breanimate\b|\bescape\b|\bflashback\b", re.I
        ),
    ),
    (
        "RAMP",
        re.compile(
            r"\badd \{[wubrgc0-9]+\}|\bsearch your library for a (?:basic )?land|\bput a land card\b|\btreasure token\b",
            re.I,
        ),
    ),
    ("DRAW", re.compile(r"\bdraw (?:a|\d+|two|three|x) cards?\b|\bscry \d+\b|\bsurveil \d+\b", re.I)),
)

_COMBAT_REQUEST_TYPES = frozenset(
    {
        "DeclareAttackers",
        "DeclareBlockers",
        "AssignDamage",
        "OrderCombatDamage",
        "declare_attackers",
        "declare_blockers",
    }
)

_COMBAT_STEPS = frozenset(
    {
        "begincombat",
        "declareattack",
        "declareattackers",
        "declareblock",
        "declareblockers",
        "firststrikedamage",
        "combatdamage",
        "endcombat",
    }
)

_HARMFUL_SPELL_RE = re.compile(
    r"\b(?:destroy target|exile target|deals? (?:\d+|x) damage to (?:any |target )|"
    r"gets -\d+/-\d+|sacrifice|tap target|counter target)\b",
    re.I,
)

_BENEFICIAL_SELF_TARGET_RE = re.compile(
    r"\b(?:death trigger|dies trigger|sacrifice payoff|fight|indestructible|enrage|"
    r"redirect|flicker|blink|return [^.\n]* to (?:hand|battlefield)|protect|save my|own creature)\b",
    re.I,
)

_PASS_OPTION_IDS = frozenset({"pass", "action:pass", "pass_priority", "done"})


def classify_functional_roles(decision: dict[str, Any], state: dict[str, Any]) -> list[str]:
    """Classify a decision into canonical MTG functional roles for corpus balancing."""
    roles: list[str] = []
    req_type = str(decision.get("request_type") or "")
    source_label = str(decision.get("source_label") or "")

    if "mulligan" in req_type.lower() or "mulligan" in source_label.lower():
        roles.append("MULLIGAN")

    step = str((state.get("turn") or {}).get("step") or "").lower().replace("step_", "").replace("_", "")
    if req_type in _COMBAT_REQUEST_TYPES or step in _COMBAT_STEPS:
        roles.append("COMBAT")

    stack = state.get("stack") or []
    if stack:
        roles.append("STACK")

    # Gather oracle / type text from options, hand, stack, and decision source.
    blobs: list[str] = [source_label]
    for opt in decision.get("options") or ():
        if isinstance(opt, dict):
            blobs.append(str(opt.get("label") or ""))
            meta = opt.get("meta") if isinstance(opt.get("meta"), dict) else {}
            for k in ("ability_text", "source_oracle_text", "source_card_oracle_text", "alternativeCostText"):
                if meta.get(k):
                    blobs.append(str(meta[k]))

    for zone in ("hand", "stack", "battlefield"):
        for card in state.get(zone) or ():
            if isinstance(card, dict):
                blobs.append(str(card.get("type_line") or ""))
                blobs.append(str(card.get("oracle_text") or ""))

    combined = "\n".join(b for b in blobs if b)
    for role_name, regex in _ROLE_REGEXES:
        if regex.search(combined) and role_name not in roles:
            roles.append(role_name)

    if not roles:
        roles.append("OTHER")
    return roles


def classify_action_kind(decision: dict[str, Any], option_ids: list[str]) -> str:
    """Classify chosen option_ids into a reflex-monitoring bucket (PASS, LAND_DROP, NO_BLOCK, etc.)."""
    req_type = str(decision.get("request_type") or "")
    if "mulligan" in req_type.lower() or "mulligan" in str(decision.get("source_label") or "").lower():
        return "MULLIGAN"

    if req_type in {"DeclareBlockers", "declare_blockers"}:
        if not option_ids or option_ids == ["pass"] or option_ids == ["no_blocks"]:
            return "NO_BLOCK"
        return "COMBAT_BLOCK"

    if req_type in {"DeclareAttackers", "declare_attackers"}:
        return "COMBAT_ATTACK"

    if not option_ids:
        return "PASS"

    opt_map = {
        str(opt.get("option_id") or ""): opt
        for opt in (decision.get("options") or ())
        if isinstance(opt, dict)
    }

    if len(option_ids) == 1:
        oid = str(option_ids[0]).strip()
        if oid.lower() in _PASS_OPTION_IDS:
            return "PASS"
        opt = opt_map.get(oid) or {}
        label = str(opt.get("label") or "").strip().lower()
        meta = opt.get("meta") if isinstance(opt.get("meta"), dict) else {}
        action_type = str(meta.get("actionType") or "").lower()
        if action_type == "actiontype_pass" or label in {"pass", "pass priority", "done", "decline"}:
            return "PASS"
        if (
            action_type == "actiontype_play"
            or label.startswith("play land:")
            or label.startswith("play ")
            and "land" in str(meta.get("type_line") or "").lower()
        ):
            return "LAND_DROP"
        if label.startswith("cast "):
            return "CAST_SPELL"
        if label.startswith("activate "):
            return "ACTIVATE_ABILITY"

    if req_type == "SelectTargets":
        return "SELECT_TARGETS"
    if req_type in {"Search", "SearchFromGroups"}:
        return "SEARCH_TUTOR"
    if req_type == "CastingTimeOptions":
        return "MODAL_CHOICE"
    return "OTHER"


# ---------------------------------------------------------------------------
# Byte-Identical Production Prompt Rendering via ActionPlanner
# ---------------------------------------------------------------------------


class _PromptCaptureStop(Exception):
    """Internal short-circuit once ActionPlanner passes the exact prompt to the backend."""


class _PromptCaptureBackend:
    """Backend shim that captures the exact (system_prompt, user_message) built by ActionPlanner."""

    model = "distill-prompt-capture"
    last_served_model = None
    last_served_alias = None
    last_request_metrics = None

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.captured: list[dict[str, Any]] = []

    def available(self) -> bool:
        return True

    def degraded(self) -> bool:
        return False

    def complete(
        self,
        system_prompt: str,
        user_message: str,
        max_tokens: int = 2048,
        **kwargs: Any,
    ) -> str:
        with self._lock:
            self.captured.append(
                {
                    "system_prompt": str(system_prompt),
                    "user_message": str(user_message),
                    "max_tokens": int(max_tokens),
                    "call_class": str(kwargs.get("call_class") or ""),
                }
            )
        raise _PromptCaptureStop()


def build_pending_decision(decision_dict: dict[str, Any]) -> Any:
    """Build a real ``arenamcp.decisions.PendingDecision`` from a raw decision dict."""
    from arenamcp.decisions import DecisionOption, PendingDecision, TargetSlot

    options = tuple(
        DecisionOption(
            option_id=str(opt["option_id"]),
            label=str(opt.get("label") or opt["option_id"]),
            payable=opt.get("payable", True),
            meta=dict(opt.get("meta") or {}),
        )
        for opt in (decision_dict.get("options") or ())
        if isinstance(opt, dict) and opt.get("option_id") is not None
    )
    slots = tuple(
        TargetSlot(
            target_idx=int(slot.get("target_idx", 0)),
            min_targets=int(slot.get("min_targets", 0)),
            max_targets=int(slot.get("max_targets", 0)),
            selected=int(slot.get("selected", 0)),
            candidate_ids=tuple(int(cid) for cid in (slot.get("candidate_ids") or ())),
        )
        for slot in (decision_dict.get("slots") or ())
        if isinstance(slot, dict)
    )
    raw_rid = decision_dict.get("request_id")
    if isinstance(raw_rid, (list, tuple)):
        request_id: tuple[Any, ...] = tuple(raw_rid)
    elif raw_rid is not None:
        request_id = (raw_rid,)
    else:
        request_id = ("distill", 0)
    return PendingDecision(
        request_type=str(decision_dict.get("request_type") or "ActionsAvailable"),
        request_id=request_id,
        options=options,
        min_select=int(decision_dict.get("min_select", 1)),
        max_select=int(decision_dict.get("max_select", 1)),
        can_pass=bool(decision_dict.get("can_pass", False)),
        can_cancel=bool(decision_dict.get("can_cancel", False)),
        source_label=str(decision_dict.get("source_label") or ""),
        slots=slots,
        min_weight=decision_dict.get("min_weight"),
        max_weight=decision_dict.get("max_weight"),
    )


def _restore_game_state(snapshot: dict[str, Any]) -> dict[str, Any]:
    from arenamcp.decision_snapshot import game_state_from_snapshot

    if isinstance(snapshot, dict) and "state" in snapshot:
        return game_state_from_snapshot(snapshot)
    if isinstance(snapshot, dict):
        return game_state_from_snapshot({"version": 1, "state": snapshot})
    return {}


@dataclasses.dataclass(frozen=True)
class RenderedPrompt:
    """Byte-identical production prompt rendered via ActionPlanner."""

    system_prompt: str
    user_message: str
    prompt_sha256: str
    renderer: str
    code_settled: bool = False
    code_settled_ids: tuple[str, ...] = ()


def _prompt_digest(system_prompt: str, user_message: str) -> str:
    payload = json.dumps(
        {"system": system_prompt, "user": user_message},
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def render_production_prompt(
    decision_dict: dict[str, Any],
    snapshot: dict[str, Any],
    *,
    allow_code_settled: bool = False,
) -> RenderedPrompt:
    """Render the exact byte-identical production prompt via ``ActionPlanner``.

    Never hand-rolls prompts. Calls ``ActionPlanner.plan_decision_options`` with a
    prompt-capturing backend; if the deterministic code layer settles the decision
    without querying an LLM, marks ``code_settled=True`` (unless ``allow_code_settled``
    requests the direct ``_llm_decision_options`` prompt).
    """
    from arenamcp.action_planner import ActionPlanner

    decision = build_pending_decision(decision_dict)
    game_state = _restore_game_state(snapshot)

    capture = _PromptCaptureBackend()
    planner = ActionPlanner(capture, timeout=5.0)

    try:
        chosen = planner.plan_decision_options(decision, copy.deepcopy(game_state))
    except _PromptCaptureStop:
        chosen = []

    if capture.captured:
        rec = capture.captured[0]
        sys_p = rec["system_prompt"]
        usr_p = rec["user_message"]
        return RenderedPrompt(
            system_prompt=sys_p,
            user_message=usr_p,
            prompt_sha256=_prompt_digest(sys_p, usr_p),
            renderer="ActionPlanner.plan_decision_options",
            code_settled=False,
        )

    if not allow_code_settled:
        return RenderedPrompt(
            system_prompt="",
            user_message="",
            prompt_sha256="",
            renderer="ActionPlanner.code_settled",
            code_settled=True,
            code_settled_ids=tuple(str(x) for x in (chosen or ())),
        )

    # Caller explicitly requested the LLM prompt even when code guards settle it.
    capture2 = _PromptCaptureBackend()
    planner2 = ActionPlanner(capture2, timeout=5.0)
    try:
        planner2._llm_decision_options(decision, copy.deepcopy(game_state))
    except _PromptCaptureStop:
        pass
    if not capture2.captured:
        raise PromptContractError("ActionPlanner._llm_decision_options did not invoke backend.complete()")
    rec = capture2.captured[0]
    sys_p = rec["system_prompt"]
    usr_p = rec["user_message"]
    return RenderedPrompt(
        system_prompt=sys_p,
        user_message=usr_p,
        prompt_sha256=_prompt_digest(sys_p, usr_p),
        renderer="ActionPlanner._llm_decision_options",
        code_settled=True,
        code_settled_ids=tuple(str(x) for x in (chosen or ())),
    )


def render_action_mode_prompt(
    game_state: dict[str, Any],
    *,
    trigger: str,
    legal_actions: list[str] | None = None,
    decision_context: dict[str, Any] | None = None,
) -> RenderedPrompt:
    """Render an action-mode (e.g. combat declaration) prompt via ``ActionPlanner._build_action_prompt``."""
    from arenamcp.action_planner import ActionPlanner
    from arenamcp.action_types import autopilot_system_prompt

    capture = _PromptCaptureBackend()
    planner = ActionPlanner(capture, timeout=5.0)
    sys_p = autopilot_system_prompt()
    usr_p = planner._build_action_prompt(
        copy.deepcopy(game_state),
        trigger=trigger,
        legal_actions=legal_actions,
        decision_context=decision_context,
    )
    return RenderedPrompt(
        system_prompt=sys_p,
        user_message=usr_p,
        prompt_sha256=_prompt_digest(sys_p, usr_p),
        renderer="ActionPlanner._build_action_prompt",
        code_settled=False,
    )


def verify_prompt_matches_production(system_prompt: str, user_message: str = "") -> bool:
    """Verify a pre-rendered prompt matches ActionPlanner's canonical E2/E3 prefix contract."""
    from arenamcp.action_planner import ActionPlanner
    from arenamcp.action_types import AUTOPILOT_SYSTEM_PROMPT
    from arenamcp.match_context import STRATEGIC_POLICY_CORE

    if not system_prompt or not isinstance(system_prompt, str):
        return False
    has_shared_policy = system_prompt.startswith(STRATEGIC_POLICY_CORE[:120])
    has_autopilot = (
        "You are an MTG Arena autopilot." in system_prompt or AUTOPILOT_SYSTEM_PROMPT[:120] in system_prompt
    )
    has_decision_fmt = (
        ActionPlanner._DECISION_OUTPUT_FORMAT in system_prompt
        or ActionPlanner._DECISION_OUTPUT_FORMAT in str(user_message or "")
    )
    if has_autopilot:
        return True
    if has_shared_policy:
        return has_decision_fmt if user_message else True
    return ActionPlanner._DECISION_OUTPUT_FORMAT in system_prompt


# ---------------------------------------------------------------------------
# Fast-Thinking Token Budget & Compression (<= 256 reasoning tokens + strict JSON)
# ---------------------------------------------------------------------------

_TOKEN_RE = re.compile(r"\w+|[^\w\s]", re.UNICODE)
_THINK_TAG_RE = re.compile(r"</?think(?:ing)?\s*>", re.IGNORECASE)
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+|\n+")


def estimate_token_count(text: str) -> int:
    """Deterministic tokenizer-free approximation (~1.05–1.15x BPE tokens; conservative upper bound)."""
    if not text:
        return 0
    return len(_TOKEN_RE.findall(text))


def compress_reasoning_trace(
    raw_reasoning: str,
    *,
    max_reasoning_tokens: int = DEFAULT_MAX_REASONING_TOKENS,
) -> tuple[str, int]:
    """Compress teacher reasoning into a concise trace strictly ``<= max_reasoning_tokens``."""
    if max_reasoning_tokens < 1:
        raise ValueError("max_reasoning_tokens must be >= 1")
    cleaned = _THINK_TAG_RE.sub("", str(raw_reasoning or "")).strip()
    cleaned = re.sub(r"[ \t]+", " ", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    if not cleaned:
        return "", 0

    tok_count = estimate_token_count(cleaned)
    if tok_count <= max_reasoning_tokens:
        return cleaned, tok_count

    # Prefer keeping the opening threat assessment + final decision conclusion
    # while trimming verbose middle branches (Gemma 4's 4,613-token rambling problem).
    sentences = [s.strip() for s in _SENTENCE_SPLIT_RE.split(cleaned) if s.strip()]
    if len(sentences) >= 3:
        kept_head: list[str] = []
        kept_tail: list[str] = []
        budget = max_reasoning_tokens
        # Reserve up to half the budget for the concluding justification.
        tail_budget = max(32, budget // 2)
        tail_used = 0
        for sent in reversed(sentences):
            stoks = estimate_token_count(sent)
            if tail_used + stoks <= tail_budget:
                kept_tail.append(sent)
                tail_used += stoks
            elif not kept_tail:
                break
            else:
                break
        kept_tail.reverse()
        head_budget = budget - tail_used
        head_used = 0
        tail_set = set(kept_tail)
        for sent in sentences:
            if sent in tail_set:
                continue
            stoks = estimate_token_count(sent)
            if head_used + stoks <= head_budget:
                kept_head.append(sent)
                head_used += stoks
            else:
                break
        merged = " ".join([*kept_head, *kept_tail]).strip()
        if merged and estimate_token_count(merged) <= max_reasoning_tokens:
            return merged, estimate_token_count(merged)

    # Hard word/token truncation fallback guaranteeing strict <= max_reasoning_tokens.
    tokens = _TOKEN_RE.findall(cleaned)[:max_reasoning_tokens]
    # Reconstruct readable text from tokens without exceeding budget.
    words = cleaned.split()
    acc: list[str] = []
    for w in words:
        trial = " ".join([*acc, w])
        if estimate_token_count(trial) > max_reasoning_tokens:
            break
        acc.append(w)
    if acc:
        final = " ".join(acc).rstrip(",;:") + "."
        if estimate_token_count(final) <= max_reasoning_tokens:
            return final, estimate_token_count(final)
    hard = " ".join(tokens[: max(1, max_reasoning_tokens - 1)])
    return hard, estimate_token_count(hard)


def format_strict_decision_json(option_ids: list[str], short_reasoning: str) -> str:
    """Format exact strict JSON matching ``ActionPlanner._DECISION_OUTPUT_FORMAT``."""
    summary = re.sub(r"\s+", " ", str(short_reasoning or "")).strip()
    if len(summary) > 220:
        summary = summary[:217].rstrip() + "..."
    if not summary:
        summary = "Best legal play on current board."
    payload = {
        "option_ids": [str(oid) for oid in option_ids],
        "reasoning": summary,
    }
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


# ---------------------------------------------------------------------------
# Symbolic Candidate Verification (Legality + Non-Self-Harm + Board Consistency)
# ---------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class CandidateVerification:
    """Result of verifying a single candidate rollout on a state_snapshot."""

    is_valid: bool
    reasons: tuple[str, ...]
    failure_kind: str  # "none", "illegal", "self_harm", "board_contradiction", "fallback", "format_error"


def _card_lookup(state: dict[str, Any]) -> dict[int, dict[str, Any]]:
    by_iid: dict[int, dict[str, Any]] = {}
    for zone in ("battlefield", "hand", "stack", "graveyard", "exile", "command"):
        for card in state.get(zone) or ():
            if isinstance(card, dict) and isinstance(card.get("instance_id"), int):
                by_iid[int(card["instance_id"])] = card
    return by_iid


def _is_fallback_candidate(candidate: dict[str, Any]) -> bool:
    if candidate.get("fallback") is True:
        return True
    if candidate.get("fallback_reason"):
        return True
    policy = str(candidate.get("policy") or "").strip().lower()
    if policy and any(policy.startswith(p) for p in FALLBACK_POLICY_PREFIXES):
        return True
    llm_failure = str(candidate.get("llm_failure") or "").strip().lower()
    return llm_failure in {"unavailable", "bad_answer", "set_aside", "timeout"}


def verify_candidate_rollout(
    decision_dict: dict[str, Any],
    snapshot: dict[str, Any],
    candidate: dict[str, Any],
) -> CandidateVerification:
    """Symbolically verify candidate legality, non-self-harm, and board-fact consistency."""
    reasons: list[str] = []

    if _is_fallback_candidate(candidate):
        return CandidateVerification(False, ("candidate_is_fallback_or_llm_failure",), "fallback")

    raw_response = candidate.get("raw_response")
    if isinstance(raw_response, str) and raw_response.strip():
        if "<think" in raw_response.lower() and "</think" not in raw_response.lower():
            return CandidateVerification(False, ("unclosed_think_block",), "format_error")

    raw_ids = candidate.get("option_ids")
    if not isinstance(raw_ids, list):
        return CandidateVerification(False, ("missing_option_ids_list",), "format_error")
    option_ids = [str(x) for x in raw_ids]

    decision = build_pending_decision(decision_dict)
    option_map = {opt.option_id: opt for opt in decision.options}

    # 1. Symbolic legality + payability check.
    for oid in option_ids:
        if oid not in option_map:
            reasons.append(f"illegal_option_id:{oid}")
        elif option_map[oid].payable is False:
            reasons.append(f"unpayable_option_id:{oid}")

    if not reasons and not decision.selection_is_valid(option_ids):
        reasons.append("selection_invalid_for_decision_constraints")

    if reasons:
        return CandidateVerification(False, tuple(reasons), "illegal")

    state = _restore_game_state(snapshot)
    local_seat = state.get("local_seat_id")
    by_iid = _card_lookup(state)
    reasoning_text = str(candidate.get("reasoning") or "") + " " + str(candidate.get("thinking") or "")

    # 2. Non-self-harm targeting check (blocks Slickshot + Burst Lightning class blunders).
    if decision.request_type == "SelectTargets":
        source_text = str(decision.source_label or "")
        dctx = state.get("decision_context") if isinstance(state.get("decision_context"), dict) else {}
        src_iid = dctx.get("source_id")
        if isinstance(src_iid, int) and src_iid in by_iid:
            source_text += " " + str(by_iid[src_iid].get("oracle_text") or "")
        for opt in decision.options:
            if opt.meta.get("source_oracle_text"):
                source_text += " " + str(opt.meta["source_oracle_text"])
        is_harmful_source = bool(_HARMFUL_SPELL_RE.search(source_text))

        for oid in option_ids:
            opt = option_map[oid]
            meta = opt.meta or {}
            arena_bad = str(meta.get("arena_marks") or "").lower() == "bad target for you"
            is_own_permanent = False
            if oid.startswith("tgt:"):
                try:
                    tid = int(oid[4:])
                except ValueError:
                    tid = -1
                target_card = by_iid.get(tid)
                if target_card is not None and local_seat is not None:
                    is_own_permanent = target_card.get("controller_seat_id") == local_seat
                elif local_seat is not None and tid == local_seat:
                    is_own_permanent = True
            if meta.get("controller_seat_id") is not None and local_seat is not None:
                if meta.get("controller_seat_id") == local_seat:
                    is_own_permanent = True

            # Check if there is any legal opponent target available.
            has_enemy_target = any(
                (
                    o.option_id.startswith("tgt:")
                    and o.option_id != oid
                    and (
                        (
                            o.option_id[4:].isdigit()
                            and int(o.option_id[4:]) in by_iid
                            and by_iid[int(o.option_id[4:])].get("controller_seat_id")
                            not in (None, local_seat)
                        )
                        or (
                            o.meta.get("controller_seat_id") is not None
                            and local_seat is not None
                            and o.meta.get("controller_seat_id") != local_seat
                        )
                    )
                )
                for o in decision.options
            )

            if is_own_permanent and (is_harmful_source or arena_bad):
                # Reject false survival claims (e.g. claiming damage spell "pumps" own creature).
                if re.search(r"\bpumps?\b|\bsurvives?\b", reasoning_text, re.I) and re.search(
                    r"\bdamage\b|\bdestroy\b|\bexile\b", source_text, re.I
                ):
                    return CandidateVerification(
                        False,
                        (f"self_harm_false_benefit_on_{oid}",),
                        "self_harm",
                    )
                if has_enemy_target and not _BENEFICIAL_SELF_TARGET_RE.search(reasoning_text):
                    return CandidateVerification(
                        False,
                        (f"self_harm_friendly_target_{oid}",),
                        "self_harm",
                    )

    # 3. Board-fact consistency checks.
    # 3a. X-cost tutor CMC violation (e.g., Finale of Devastation X=4 naming a CMC 5 card).
    if decision.request_type in {"Search", "SearchFromGroups"}:
        dctx = state.get("decision_context") if isinstance(state.get("decision_context"), dict) else {}
        max_cmc = dctx.get("max_cmc")
        if max_cmc is None and dctx.get("x_value") is not None:
            max_cmc = dctx.get("x_value")
        if isinstance(max_cmc, int):
            for oid in option_ids:
                meta = option_map[oid].meta or {}
                cmc = meta.get("cmc")
                if cmc is None and isinstance(meta.get("instanceId"), int) and meta["instanceId"] in by_iid:
                    cmc = by_iid[meta["instanceId"]].get("cmc")
                if isinstance(cmc, (int, float)) and cmc > max_cmc:
                    return CandidateVerification(
                        False,
                        (f"tutor_cmc_exceeds_x:{cmc}>{max_cmc}",),
                        "board_contradiction",
                    )

    # 3b. Reasoning-vs-choice contradiction: reasoning explicitly says "pass priority" while
    # selecting a non-pass spell, or claims "cannot afford" an [OK] payable pick.
    if decision.request_type == "ActionsAvailable" and len(option_ids) == 1:
        chosen_id = option_ids[0]
        if chosen_id.lower() not in _PASS_OPTION_IDS and re.search(
            r"\b(?:just pass|pass priority instead|better to pass)\b",
            str(candidate.get("reasoning") or ""),
            re.I,
        ):
            return CandidateVerification(
                False,
                ("reasoning_choice_conflict_pass_vs_action",),
                "board_contradiction",
            )

    # 3c. Explicit contradiction flag attached by offline grader / hindsight verifier.
    if candidate.get("board_contradiction") is True or candidate.get("is_blunder") is True:
        return CandidateVerification(False, ("flagged_blunder_or_contradiction",), "board_contradiction")

    return CandidateVerification(True, (), "none")


# ---------------------------------------------------------------------------
# Case Normalization, State Fingerprinting, and Match-ID Splitting
# ---------------------------------------------------------------------------


def state_fingerprint(decision_dict: dict[str, Any], snapshot: dict[str, Any]) -> str:
    """Compute a deterministic SHA-256 fingerprint of the exact decision + game state."""
    clean_decision = copy.deepcopy(decision_dict)
    clean_decision.pop("request_id", None)
    clean_state = scrub_private_fields(copy.deepcopy(_restore_game_state(snapshot)))
    clean_state.pop("game_state_id", None)
    clean_state.pop("timestamp", None)
    payload = json.dumps(
        {"decision": clean_decision, "state": clean_state},
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def hash_match_id(match_id: str, *, salt: str = "mtgacoach-stage3b-split-v1") -> str:
    """Deterministic salted one-way hash for match_id anonymization and split assignment."""
    return hashlib.sha256(f"{salt}:{match_id}".encode()).hexdigest()


def assign_match_split(
    match_id: str,
    *,
    train_ratio: float = 0.80,
    val_ratio: float = 0.10,
    salt: str = "mtgacoach-stage3b-split-v1",
) -> str:
    """Deterministically assign a match_id to ``train``, ``val``, or ``test``."""
    if not (0.0 < train_ratio < 1.0) or not (0.0 <= val_ratio < 1.0) or (train_ratio + val_ratio) >= 1.0:
        raise ValueError("train_ratio and val_ratio must satisfy 0 < train_ratio, val_ratio >= 0, sum < 1")
    digest = hash_match_id(match_id, salt=salt)
    bucket = int(digest[:12], 16) / float(16**12)
    if bucket < train_ratio:
        return "train"
    if bucket < train_ratio + val_ratio:
        return "val"
    return "test"


# ---------------------------------------------------------------------------
# Main Stage 3B Dataset Builder Configuration & Report
# ---------------------------------------------------------------------------


@dataclasses.dataclass
class DistillConfig:
    """Configuration and Anti-MageZero thresholds for Stage 3B distillation."""

    max_batch_fallback_rate: float = MAX_BATCH_FALLBACK_RATE
    max_match_fallback_rate: float = MAX_MATCH_FALLBACK_RATE
    min_options: int = MIN_DECISION_OPTIONS
    max_reasoning_tokens: int = DEFAULT_MAX_REASONING_TOKENS
    max_pass_share: float = DEFAULT_MAX_PASS_SHARE
    max_land_drop_share: float = DEFAULT_MAX_LAND_DROP_SHARE
    max_no_block_share: float = DEFAULT_MAX_NO_BLOCK_SHARE
    enforce_mtga_formats: bool = True
    reject_simulator_sources: bool = True
    require_provenance: bool = True
    banned_teacher_models: frozenset[str] = frozenset({"gemma4:e2b", "gemma-4-e2b"})
    allowed_teacher_models: frozenset[str] = frozenset()
    held_out_case_ids: frozenset[str] = frozenset()
    held_out_match_ids: frozenset[str] = frozenset()
    train_ratio: float = 0.80
    val_ratio: float = 0.10
    split_salt: str = "mtgacoach-stage3b-split-v1"
    min_dpo_score_margin: float = 0.25
    include_thinking_in_sft: bool = True
    allow_code_settled: bool = False
    max_single_role_share: float = 0.60
    enforce_role_balance: bool = False


@dataclasses.dataclass
class DistillResult:
    """Built SFT, Same-State DPO, and GRPO splits plus full audit statistics."""

    sft_splits: dict[str, list[dict[str, Any]]]
    dpo_splits: dict[str, list[dict[str, Any]]]
    grpo_splits: dict[str, list[dict[str, Any]]]
    report: dict[str, Any]


# ---------------------------------------------------------------------------
# Same-State DPO Pair Construction (Hard Cross-Game Guard)
# ---------------------------------------------------------------------------


def build_same_state_dpo_pair(
    *,
    prompt_messages: list[dict[str, str]],
    chosen_record: dict[str, Any],
    rejected_record: dict[str, Any],
    min_score_margin: float = 0.25,
    max_reasoning_tokens: int = DEFAULT_MAX_REASONING_TOKENS,
    include_thinking: bool = True,
) -> dict[str, Any]:
    """Build ONE verified same-state DPO pair.

    Raises ``CrossGameDPOError`` if ``chosen_record`` and ``rejected_record`` do not
    originate from the EXACT same ``case_id``, ``state_sha256``, ``prompt_sha256``,
    and ``match_id_hash``. Never constructs cross-game win/loss DPO pairs.
    """
    required_identity_keys = ("case_id", "state_sha256", "prompt_sha256", "match_id_hash")
    for key in required_identity_keys:
        c_val = chosen_record.get(key)
        r_val = rejected_record.get(key)
        if not c_val or not r_val or c_val != r_val:
            raise CrossGameDPOError(
                f"cross-game / cross-state DPO rejected: {key} mismatch ({c_val!r} != {r_val!r})"
            )

    c_ids = sorted(str(x) for x in (chosen_record.get("option_ids") or ()))
    r_ids = sorted(str(x) for x in (rejected_record.get("option_ids") or ()))
    if c_ids == r_ids:
        raise CrossGameDPOError("DPO chosen and rejected have identical option_ids")

    if not chosen_record.get("verified", False):
        raise AntiMageZeroError("DPO chosen candidate must pass symbolic verification")

    c_score = float(chosen_record.get("score", 1.0))
    r_score = float(rejected_record.get("score", 0.0))
    if (c_score - r_score) < min_score_margin:
        raise AntiMageZeroError(
            f"DPO score margin too small ({c_score:.3f} - {r_score:.3f} < {min_score_margin:.3f})"
        )

    chosen_content = _render_assistant_completion(
        option_ids=list(chosen_record["option_ids"]),
        reasoning=str(chosen_record.get("reasoning") or ""),
        thinking=str(chosen_record.get("thinking") or ""),
        max_reasoning_tokens=max_reasoning_tokens,
        include_thinking=include_thinking,
    )
    rejected_content = _render_assistant_completion(
        option_ids=list(rejected_record["option_ids"]),
        reasoning=str(rejected_record.get("reasoning") or ""),
        thinking=str(rejected_record.get("thinking") or ""),
        max_reasoning_tokens=max_reasoning_tokens,
        include_thinking=include_thinking,
    )

    return {
        "prompt": copy.deepcopy(prompt_messages),
        "chosen": [{"role": "assistant", "content": chosen_content}],
        "rejected": [{"role": "assistant", "content": rejected_content}],
        "meta": {
            "case_id": chosen_record["case_id"],
            "match_id_hash": chosen_record["match_id_hash"],
            "state_sha256": chosen_record["state_sha256"],
            "prompt_sha256": chosen_record["prompt_sha256"],
            "same_state_verified": True,
            "chosen_option_ids": list(chosen_record["option_ids"]),
            "rejected_option_ids": list(rejected_record["option_ids"]),
            "chosen_model": str(chosen_record.get("model_id") or ""),
            "rejected_model": str(rejected_record.get("model_id") or ""),
            "chosen_score": round(c_score, 4),
            "rejected_score": round(r_score, 4),
            "rejected_failure_kind": str(rejected_record.get("failure_kind") or "suboptimal"),
            "format": str(chosen_record.get("format") or ""),
            "functional_roles": list(chosen_record.get("functional_roles") or ()),
        },
    }


def _render_assistant_completion(
    *,
    option_ids: list[str],
    reasoning: str,
    thinking: str,
    max_reasoning_tokens: int,
    include_thinking: bool,
) -> str:
    strict_json = format_strict_decision_json(option_ids, reasoning)
    if not include_thinking:
        return strict_json
    compressed_thought, _ = compress_reasoning_trace(
        thinking or reasoning,
        max_reasoning_tokens=max_reasoning_tokens,
    )
    if compressed_thought:
        return f"<thought>\n{compressed_thought}\n</thought>\n{strict_json}"
    return strict_json


# ---------------------------------------------------------------------------
# Core Pipeline: build_distillation_datasets
# ---------------------------------------------------------------------------


def _score_candidate(cand: dict[str, Any], ver: CandidateVerification) -> float:
    """Compute a consistent scalar quality score for ranking same-state candidates."""
    if "score" in cand and isinstance(cand["score"], (int, float)):
        base = float(cand["score"])
        return base if ver.is_valid else min(base, -0.5)
    label = str(cand.get("label") or "").strip().lower()
    if not ver.is_valid:
        return -1.0
    if label in {"optimal", "human_override", "teacher_consensus", "acceptable"}:
        return 1.0 if label != "acceptable" else 0.85
    if label == "blunder":
        return -1.0
    if label == "suboptimal":
        return 0.25
    return 0.6


def _apply_skew_caps(
    rows: list[dict[str, Any]],
    *,
    max_pass_share: float,
    max_land_drop_share: float,
    max_no_block_share: float,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Deterministically cap PASS / LAND_DROP / NO_BLOCK shares to avoid training reflexes."""
    if not rows:
        return [], {"pass_trimmed": 0, "land_drop_trimmed": 0, "no_block_trimmed": 0}

    non_reflex = [r for r in rows if r["meta"]["action_kind"] not in {"PASS", "LAND_DROP", "NO_BLOCK"}]
    buckets = {
        "PASS": [r for r in rows if r["meta"]["action_kind"] == "PASS"],
        "LAND_DROP": [r for r in rows if r["meta"]["action_kind"] == "LAND_DROP"],
        "NO_BLOCK": [r for r in rows if r["meta"]["action_kind"] == "NO_BLOCK"],
    }
    caps = {
        "PASS": max_pass_share,
        "LAND_DROP": max_land_drop_share,
        "NO_BLOCK": max_no_block_share,
    }

    # Solve maximum count per capped bucket relative to non-reflex anchor count.
    # For N_base non-reflex rows and shares s_i with sum(s_i) < 1, keeping at most
    # floor(N_base * s_i / (1 - sum_active_s)) guarantees final share <= s_i.
    n_base = len(non_reflex)
    trimmed = {"pass_trimmed": 0, "land_drop_trimmed": 0, "no_block_trimmed": 0}
    if n_base == 0:
        # Cannot balance a corpus consisting 100% of reflex actions; drop all reflex rows.
        trimmed["pass_trimmed"] = len(buckets["PASS"])
        trimmed["land_drop_trimmed"] = len(buckets["LAND_DROP"])
        trimmed["no_block_trimmed"] = len(buckets["NO_BLOCK"])
        return [], trimmed

    kept_buckets: dict[str, list[dict[str, Any]]] = {k: list(v) for k, v in buckets.items()}
    # Iterate to fixed point (max 4 passes) so every capped bucket satisfies share <= cap.
    for _ in range(4):
        total = n_base + sum(len(v) for v in kept_buckets.values())
        changed = False
        for kind, cap in caps.items():
            cur = kept_buckets[kind]
            if not cur:
                continue
            others = total - len(cur)
            max_allowed = int(math.floor((cap * others) / max(1e-9, 1.0 - cap)))
            if len(cur) > max_allowed:
                # Deterministic selection by case_id hash to remain reproducible.
                cur_sorted = sorted(cur, key=lambda r: r["meta"]["case_id"])
                kept_buckets[kind] = cur_sorted[:max_allowed]
                changed = True
        if not changed:
            break

    trimmed["pass_trimmed"] = len(buckets["PASS"]) - len(kept_buckets["PASS"])
    trimmed["land_drop_trimmed"] = len(buckets["LAND_DROP"]) - len(kept_buckets["LAND_DROP"])
    trimmed["no_block_trimmed"] = len(buckets["NO_BLOCK"]) - len(kept_buckets["NO_BLOCK"])

    merged = [*non_reflex, *kept_buckets["PASS"], *kept_buckets["LAND_DROP"], *kept_buckets["NO_BLOCK"]]
    merged.sort(key=lambda r: r["meta"]["case_id"])
    return merged, trimmed


def _apply_role_balance(
    rows: list[dict[str, Any]],
    *,
    max_single_role_share: float,
) -> tuple[list[dict[str, Any]], int]:
    """Optionally cap any single primary functional role to ``max_single_role_share``."""
    if not rows or max_single_role_share >= 1.0:
        return rows, 0
    by_primary: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    for r in rows:
        primary = (r["meta"].get("functional_roles") or ["OTHER"])[0]
        by_primary[primary].append(r)
    if len(by_primary) < 2:
        return rows, 0

    kept = {k: sorted(v, key=lambda r: r["meta"]["case_id"]) for k, v in by_primary.items()}
    for _ in range(4):
        total = sum(len(v) for v in kept.values())
        changed = False
        for role, items in list(kept.items()):
            others = total - len(items)
            max_allowed = max(
                1, int(math.floor((max_single_role_share * others) / max(1e-9, 1.0 - max_single_role_share)))
            )
            if len(items) > max_allowed:
                kept[role] = items[:max_allowed]
                changed = True
        if not changed:
            break

    merged = [r for items in kept.values() for r in items]
    merged.sort(key=lambda r: r["meta"]["case_id"])
    return merged, len(rows) - len(merged)


def build_distillation_datasets(
    cases: list[dict[str, Any]],
    *,
    config: DistillConfig | None = None,
) -> DistillResult:
    """Build Stage 3B SFT, Same-State DPO, and GRPO datasets from harvested cases.

    Each input ``case`` dict represents ONE harvested real-MTGA decision point:
    - ``case_id`` (str): unique decision identifier
    - ``match_id`` (str): source match identifier (hashed in outputs, used for split isolation)
    - ``format`` (str, optional): MTGA format (defaults from ``snapshot.state.format_name``)
    - ``source`` (str, optional): provenance source (e.g. ``match_bundle``; simulator sources rejected)
    - ``fallback`` (bool, optional): whether the live match decision fell back to heuristic
    - ``decision`` (dict): ``PendingDecision`` dict (``request_type``, ``options``, ``min_select``, ...)
    - ``snapshot`` (dict): ``state_snapshot`` v1/v2 dict (``{"version": 1, "state": {...}}``)
    - ``candidates`` (list[dict]): K >= 1 candidate rollouts on this EXACT state, each with
      ``model_id``, ``option_ids``, ``reasoning``, optional ``thinking``, ``score``, ``label``,
      ``fallback``, ``quantization``, ``reasoning_effort``, ``temperature``, ``raw_response``.
    - Optional ``rendered_prompt`` (dict): pre-rendered ``{"system_prompt", "user_message"}`` ONLY
      accepted if it passes ``verify_prompt_matches_production`` (otherwise ActionPlanner renders live).
    """
    cfg = config or DistillConfig()
    stats: dict[str, Any] = {
        "input_cases": len(cases),
        "rejected_reasons": collections.Counter(),
        "fallback_decisions_total": 0,
        "batch_fallback_rate": 0.0,
        "rejected_high_fallback_matches": [],
        "code_settled_skipped": 0,
        "format_counts": collections.Counter(),
        "role_counts": collections.Counter(),
        "action_kind_counts": collections.Counter(),
        "sft_counts": {"train": 0, "val": 0, "test": 0},
        "dpo_counts": {"train": 0, "val": 0, "test": 0},
        "grpo_counts": {"train": 0, "val": 0, "test": 0},
    }

    if not cases:
        return DistillResult(
            sft_splits={"train": [], "val": [], "test": []},
            dpo_splits={"train": [], "val": [], "test": []},
            grpo_splits={"train": [], "val": [], "test": []},
            report={
                **stats,
                "rejected_reasons": {},
                "format_counts": {},
                "role_counts": {},
                "action_kind_counts": {},
            },
        )

    # 1. Hard Simulator & Batch/Match Fallback Gate (Addendum 7 §Q).
    match_totals: dict[str, int] = collections.Counter()
    match_fallbacks: dict[str, int] = collections.Counter()
    total_fallbacks = 0
    combat_attack_rows = 0
    combat_attack_all_in = 0

    for case in cases:
        src = str(case.get("source") or "match_bundle").strip().lower()
        if cfg.reject_simulator_sources and src in BANNED_SIMULATOR_SOURCES:
            raise SimulatorDataRejectedError(
                f"simulator source {src!r} is forbidden in Stage 3B real-MTGA distillation"
            )
        mid = str(case.get("match_id") or case.get("match_group") or "")
        match_totals[mid] += 1
        is_fb = bool(case.get("fallback") is True or case.get("fallback_reason"))
        if is_fb:
            total_fallbacks += 1
            match_fallbacks[mid] += 1

        # Detect MageZero/Forge hardcoded always_all_in attack reflex across the batch.
        dec = (
            case.get("decision")
            if isinstance(case.get("decision"), dict)
            else (case.get("pending_decision") or {})
        )
        if str(dec.get("request_type") or "") in {"DeclareAttackers", "declare_attackers"}:
            combat_attack_rows += 1
            cands = case.get("candidates") or []
            legal_attackers = {
                str(o.get("option_id"))
                for o in (dec.get("options") or ())
                if isinstance(o, dict) and str(o.get("option_id") or "").lower() not in _PASS_OPTION_IDS
            }
            if cands:
                picked = {str(x) for x in (cands[0].get("option_ids") or ())}
                if picked == {"all"} or (legal_attackers and picked == legal_attackers):
                    combat_attack_all_in += 1

    batch_fb_rate = total_fallbacks / len(cases)
    stats["fallback_decisions_total"] = total_fallbacks
    stats["batch_fallback_rate"] = round(batch_fb_rate, 4)
    if batch_fb_rate > cfg.max_batch_fallback_rate:
        raise FallbackRateExceededError(
            f"batch fallback rate {batch_fb_rate:.1%} exceeds hard ceiling "
            f"{cfg.max_batch_fallback_rate:.1%} ({total_fallbacks}/{len(cases)})"
        )

    if (
        combat_attack_rows >= ALL_IN_ATTACK_MIN_SAMPLES
        and (combat_attack_all_in / combat_attack_rows) >= ALL_IN_ATTACK_REFLEX_THRESHOLD
    ):
        raise HardcodedReflexDetectedError(
            f"hardcoded always_all_in combat reflex detected: "
            f"{combat_attack_all_in}/{combat_attack_rows} attack windows declare all attackers"
        )

    bad_matches: set[str] = set()
    for mid, total in match_totals.items():
        if total > 0 and (match_fallbacks[mid] / total) > cfg.max_match_fallback_rate:
            bad_matches.add(mid)
    stats["rejected_high_fallback_matches"] = [
        hash_match_id(m, salt=cfg.split_salt) for m in sorted(bad_matches)
    ]

    # 2. Process each case cleanly with byte-identical prompt rendering & candidate verification.
    raw_sft_rows: list[dict[str, Any]] = []
    raw_dpo_rows: list[dict[str, Any]] = []
    raw_grpo_rows: list[dict[str, Any]] = []

    for case in cases:
        case_id = str(case.get("case_id") or "")
        match_id = str(case.get("match_id") or case.get("match_group") or "")
        if not case_id or not match_id:
            stats["rejected_reasons"]["missing_case_or_match_id"] += 1
            continue

        if case_id in cfg.held_out_case_ids or match_id in cfg.held_out_match_ids:
            stats["rejected_reasons"]["held_out_benchmark_excluded"] += 1
            continue

        if match_id in bad_matches:
            stats["rejected_reasons"]["match_fallback_rate_exceeded"] += 1
            continue

        if case.get("fallback") is True or case.get("fallback_reason"):
            stats["rejected_reasons"]["decision_is_fallback"] += 1
            continue

        decision = (
            case.get("decision") if isinstance(case.get("decision"), dict) else case.get("pending_decision")
        )
        snapshot = (
            case.get("snapshot") if isinstance(case.get("snapshot"), dict) else case.get("state_snapshot")
        )
        if not isinstance(decision, dict) or not isinstance(snapshot, dict):
            stats["rejected_reasons"]["missing_decision_or_snapshot"] += 1
            continue

        # Discover source identities BEFORE scrubbing so we can assert zero leakage later.
        source_identities = discover_private_identities(case)
        clean_snapshot = scrub_private_fields(snapshot, source_identities)
        clean_decision = scrub_private_fields(decision, source_identities)
        state = _restore_game_state(clean_snapshot)

        # Format gate (prevent off-distribution Commander/Marvel/Forge formats).
        fmt = str(case.get("format") or case.get("format_name") or state.get("format_name") or "").strip()
        if cfg.enforce_mtga_formats and fmt and fmt.lower() not in ALLOWED_MTGA_FORMATS:
            stats["rejected_reasons"][f"disallowed_format:{fmt}"] += 1
            continue

        # Non-decision filter: require >= min_options payable options (eliminates 57% noise).
        payable_options = [
            opt
            for opt in (clean_decision.get("options") or ())
            if isinstance(opt, dict) and opt.get("payable", True) is not False
        ]
        if len(payable_options) < cfg.min_options:
            stats["rejected_reasons"]["fewer_than_two_options"] += 1
            continue

        # Render byte-identical production prompt via ActionPlanner.
        pre_rendered = case.get("rendered_prompt")
        if isinstance(pre_rendered, dict):
            sys_p = str(pre_rendered.get("system_prompt") or "")
            usr_p = str(pre_rendered.get("user_message") or "")
            if not verify_prompt_matches_production(sys_p, usr_p) or not usr_p.strip():
                raise PromptContractError(
                    f"case {case_id}: pre-rendered prompt failed production ActionPlanner contract check"
                )
            sys_p = scrub_private_fields(sys_p, source_identities)
            usr_p = scrub_private_fields(usr_p, source_identities)
            rendered = RenderedPrompt(
                system_prompt=sys_p,
                user_message=usr_p,
                prompt_sha256=_prompt_digest(sys_p, usr_p),
                renderer="verified_pre_rendered",
                code_settled=False,
            )
        else:
            rendered = render_production_prompt(
                clean_decision,
                clean_snapshot,
                allow_code_settled=cfg.allow_code_settled,
            )
            if rendered.code_settled and not cfg.allow_code_settled:
                stats["code_settled_skipped"] += 1
                stats["rejected_reasons"]["code_settled_no_llm_needed"] += 1
                continue

        state_sha = state_fingerprint(clean_decision, clean_snapshot)
        match_hash = hash_match_id(match_id, salt=cfg.split_salt)
        roles = classify_functional_roles(clean_decision, state)

        # Evaluate all K same-state candidate rollouts.
        candidates = case.get("candidates") or []
        if not isinstance(candidates, list) or not candidates:
            stats["rejected_reasons"]["no_candidates"] += 1
            continue

        evaluated: list[dict[str, Any]] = []
        for cand in candidates:
            if not isinstance(cand, dict):
                continue
            model_id = str(cand.get("model_id") or "").strip()
            if cfg.require_provenance and not model_id:
                stats["rejected_reasons"]["candidate_missing_provenance"] += 1
                continue
            if model_id.lower() in {m.lower() for m in cfg.banned_teacher_models}:
                stats["rejected_reasons"]["candidate_banned_weak_teacher"] += 1
                continue

            ver = verify_candidate_rollout(clean_decision, clean_snapshot, cand)
            score = _score_candidate(cand, ver)
            evaluated.append(
                {
                    "case_id": case_id,
                    "match_id": match_id,
                    "match_id_hash": match_hash,
                    "state_sha256": state_sha,
                    "prompt_sha256": rendered.prompt_sha256,
                    "model_id": model_id,
                    "adapter_version": str(cand.get("adapter_version") or ""),
                    "quantization": str(cand.get("quantization") or ""),
                    "reasoning_effort": str(cand.get("reasoning_effort") or ""),
                    "option_ids": [str(x) for x in (cand.get("option_ids") or ())],
                    "reasoning": scrub_private_fields(str(cand.get("reasoning") or ""), source_identities),
                    "thinking": scrub_private_fields(str(cand.get("thinking") or ""), source_identities),
                    "verified": ver.is_valid,
                    "verification_reasons": list(ver.reasons),
                    "failure_kind": ver.failure_kind,
                    "score": score,
                    "format": fmt or "Unknown",
                    "functional_roles": roles,
                }
            )

        if not evaluated:
            stats["rejected_reasons"]["no_provenanced_candidates"] += 1
            continue

        # Select best verified candidate for SFT (respecting allowed_teacher_models if set).
        valid_cands = [
            c
            for c in evaluated
            if c["verified"]
            and (
                not cfg.allowed_teacher_models
                or c["model_id"].lower() in {m.lower() for m in cfg.allowed_teacher_models}
            )
        ]
        if not valid_cands:
            stats["rejected_reasons"]["no_verified_candidate"] += 1
            continue

        valid_cands.sort(key=lambda c: (-c["score"], c["model_id"]))
        best = valid_cands[0]

        prompt_messages = [
            {"role": "system", "content": rendered.system_prompt},
            {"role": "user", "content": rendered.user_message},
        ]
        compressed_thought, thought_tokens = compress_reasoning_trace(
            best["thinking"] or best["reasoning"],
            max_reasoning_tokens=cfg.max_reasoning_tokens,
        )
        strict_json = format_strict_decision_json(best["option_ids"], best["reasoning"])
        # Validate emitted JSON strictly parses & passes decision legality.
        parsed_check = json.loads(strict_json)
        if set(parsed_check.keys()) != {"option_ids", "reasoning"}:
            raise PromptContractError("emitted SFT JSON violated exact schema contract")
        if not build_pending_decision(clean_decision).selection_is_valid(parsed_check["option_ids"]):
            raise PromptContractError("emitted SFT JSON option_ids failed PendingDecision legality")

        assistant_content = _render_assistant_completion(
            option_ids=best["option_ids"],
            reasoning=best["reasoning"],
            thinking=compressed_thought,
            max_reasoning_tokens=cfg.max_reasoning_tokens,
            include_thinking=cfg.include_thinking_in_sft,
        )

        action_kind = classify_action_kind(clean_decision, best["option_ids"])
        sft_row = {
            "messages": [
                *prompt_messages,
                {"role": "assistant", "content": assistant_content},
            ],
            "strict_json": strict_json,
            "compressed_thinking": compressed_thought,
            "meta": {
                "case_id": case_id,
                "match_id_hash": match_hash,
                "state_sha256": state_sha,
                "prompt_sha256": rendered.prompt_sha256,
                "renderer": rendered.renderer,
                "format": best["format"],
                "functional_roles": list(roles),
                "action_kind": action_kind,
                "teacher_model": best["model_id"],
                "teacher_effort": best["reasoning_effort"],
                "teacher_quantization": best["quantization"],
                "reasoning_tokens": thought_tokens,
                "max_reasoning_tokens": cfg.max_reasoning_tokens,
                "verified": True,
                "score": round(best["score"], 4),
            },
            "_split_match_id": match_id,
            "_source_identities": source_identities,
        }
        raw_sft_rows.append(sft_row)

        # Build Same-State DPO pairs against confirmed blunders or strictly lower-scored distinct actions.
        best_ids_sorted = sorted(best["option_ids"])
        rejected_pool = [
            c
            for c in evaluated
            if sorted(c["option_ids"]) != best_ids_sorted
            and (best["score"] - c["score"]) >= cfg.min_dpo_score_margin
        ]
        if rejected_pool:
            # Prefer verified-bad blunders / self-harm / board contradictions first, then lowest score.
            rejected_pool.sort(key=lambda c: (c["verified"], c["score"], c["model_id"]))
            worst = rejected_pool[0]
            pair = build_same_state_dpo_pair(
                prompt_messages=prompt_messages,
                chosen_record=best,
                rejected_record=worst,
                min_score_margin=cfg.min_dpo_score_margin,
                max_reasoning_tokens=cfg.max_reasoning_tokens,
                include_thinking=cfg.include_thinking_in_sft,
            )
            pair["_split_match_id"] = match_id
            pair["_source_identities"] = source_identities
            raw_dpo_rows.append(pair)

        # Build Same-State GRPO candidate group when >= 2 distinct candidate actions exist.
        distinct_actions: dict[tuple[str, ...], dict[str, Any]] = {}
        for c in evaluated:
            key = tuple(sorted(c["option_ids"]))
            if key not in distinct_actions or c["score"] > distinct_actions[key]["score"]:
                distinct_actions[key] = c
        if len(distinct_actions) >= 2:
            grpo_completions = []
            for c in sorted(distinct_actions.values(), key=lambda x: (-x["score"], x["model_id"])):
                grpo_completions.append(
                    {
                        "content": _render_assistant_completion(
                            option_ids=c["option_ids"],
                            reasoning=c["reasoning"],
                            thinking=c["thinking"],
                            max_reasoning_tokens=cfg.max_reasoning_tokens,
                            include_thinking=cfg.include_thinking_in_sft,
                        ),
                        "option_ids": c["option_ids"],
                        "reward": round(float(c["score"]), 4),
                        "verified": bool(c["verified"]),
                        "failure_kind": c["failure_kind"],
                        "model_id": c["model_id"],
                    }
                )
            raw_grpo_rows.append(
                {
                    "prompt": prompt_messages,
                    "completions": grpo_completions,
                    "meta": {
                        "case_id": case_id,
                        "match_id_hash": match_hash,
                        "state_sha256": state_sha,
                        "prompt_sha256": rendered.prompt_sha256,
                        "same_state_verified": True,
                        "format": best["format"],
                        "functional_roles": list(roles),
                    },
                    "_split_match_id": match_id,
                    "_source_identities": source_identities,
                }
            )

    # 3. Apply pass/land-drop/no-block skew caps & optional role balancing on SFT rows.
    balanced_sft, skew_trimmed = _apply_skew_caps(
        raw_sft_rows,
        max_pass_share=cfg.max_pass_share,
        max_land_drop_share=cfg.max_land_drop_share,
        max_no_block_share=cfg.max_no_block_share,
    )
    role_trimmed = 0
    if cfg.enforce_role_balance:
        balanced_sft, role_trimmed = _apply_role_balance(
            balanced_sft,
            max_single_role_share=cfg.max_single_role_share,
        )
    stats["skew_trimmed"] = skew_trimmed
    stats["role_trimmed"] = role_trimmed

    # 4. Split strictly by match_id + run fail-closed PII/secret gate on every emitted row.
    sft_splits: dict[str, list[dict[str, Any]]] = {"train": [], "val": [], "test": []}
    dpo_splits: dict[str, list[dict[str, Any]]] = {"train": [], "val": [], "test": []}
    grpo_splits: dict[str, list[dict[str, Any]]] = {"train": [], "val": [], "test": []}
    split_matches: dict[str, set[str]] = {"train": set(), "val": set(), "test": set()}

    def _finalize_into(rows: list[dict[str, Any]], target: dict[str, list[dict[str, Any]]]) -> None:
        for row in rows:
            mid = row.pop("_split_match_id")
            identities = row.pop("_source_identities", frozenset())
            split_name = assign_match_split(
                mid,
                train_ratio=cfg.train_ratio,
                val_ratio=cfg.val_ratio,
                salt=cfg.split_salt,
            )
            # Fail-closed PII & secret check on the exact final serialized object!
            assert_no_pii_or_secrets(row, forbidden_literals=identities)
            target[split_name].append(row)
            split_matches[split_name].add(row["meta"]["match_id_hash"])

    _finalize_into(balanced_sft, sft_splits)
    _finalize_into(raw_dpo_rows, dpo_splits)
    _finalize_into(raw_grpo_rows, grpo_splits)

    # Assert strict pairwise match-ID disjointness across train/val/test.
    for a, b in (("train", "val"), ("train", "test"), ("val", "test")):
        overlap = split_matches[a] & split_matches[b]
        if overlap:
            raise SplitLeakageError(f"match_id leakage detected between {a} and {b}: {len(overlap)} matches")

    # Populate final distribution stats.
    for split_name, rows in sft_splits.items():
        stats["sft_counts"][split_name] = len(rows)
        for r in rows:
            stats["format_counts"][r["meta"]["format"]] += 1
            stats["action_kind_counts"][r["meta"]["action_kind"]] += 1
            for role in r["meta"]["functional_roles"]:
                stats["role_counts"][role] += 1
    for split_name, rows in dpo_splits.items():
        stats["dpo_counts"][split_name] = len(rows)
    for split_name, rows in grpo_splits.items():
        stats["grpo_counts"][split_name] = len(rows)

    report = {
        **stats,
        "rejected_reasons": dict(stats["rejected_reasons"]),
        "format_counts": dict(stats["format_counts"]),
        "role_counts": dict(stats["role_counts"]),
        "action_kind_counts": dict(stats["action_kind_counts"]),
        "distinct_matches_by_split": {k: len(v) for k, v in split_matches.items()},
    }
    return DistillResult(
        sft_splits=sft_splits,
        dpo_splits=dpo_splits,
        grpo_splits=grpo_splits,
        report=report,
    )


# ---------------------------------------------------------------------------
# I/O Helpers & CLI Entrypoint
# ---------------------------------------------------------------------------


def load_cases_from_path(path: Path) -> list[dict[str, Any]]:
    """Load harvested cases from ``.json``, ``.json.gz``, or ``.jsonl`` (or directory thereof)."""
    if path.is_dir():
        loaded: list[dict[str, Any]] = []
        for child in sorted(path.iterdir()):
            if child.name.endswith((".json", ".json.gz", ".jsonl")):
                loaded.extend(load_cases_from_path(child))
        return loaded

    if path.name.endswith(".json.gz"):
        with gzip.open(path, "rt", encoding="utf-8") as fh:
            data = json.load(fh)
    elif path.name.endswith(".jsonl"):
        rows: list[dict[str, Any]] = []
        with path.open("r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if line:
                    rows.append(json.loads(line))
        return rows
    else:
        data = json.loads(path.read_text(encoding="utf-8"))

    if isinstance(data, list):
        return [item for item in data if isinstance(item, dict)]
    if isinstance(data, dict) and isinstance(data.get("cases"), list):
        return [item for item in data["cases"] if isinstance(item, dict)]
    raise ValueError(f"unsupported case payload structure in {path}")


def write_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")


def write_distill_result(out_dir: Path, result: DistillResult) -> dict[str, Path]:
    """Write SFT, Same-State DPO, GRPO splits, and audit report to ``out_dir``."""
    out_dir.mkdir(parents=True, exist_ok=True)
    written: dict[str, Path] = {}
    for split in ("train", "val", "test"):
        sft_path = out_dir / f"sft_{split}.jsonl"
        dpo_path = out_dir / f"dpo_{split}.jsonl"
        grpo_path = out_dir / f"grpo_{split}.jsonl"
        write_jsonl(sft_path, result.sft_splits[split])
        write_jsonl(dpo_path, result.dpo_splits[split])
        write_jsonl(grpo_path, result.grpo_splits[split])
        written[f"sft_{split}"] = sft_path
        written[f"dpo_{split}"] = dpo_path
        written[f"grpo_{split}"] = grpo_path

    report_path = out_dir / "distill_report.json"
    report_path.write_text(json.dumps(result.report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    written["report"] = report_path
    return written


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, required=True, help="Harvested cases file or directory")
    parser.add_argument("--out-dir", type=Path, required=True, help="Output directory for JSONL splits")
    parser.add_argument(
        "--max-reasoning-tokens",
        type=int,
        default=DEFAULT_MAX_REASONING_TOKENS,
        help="Hard ceiling for distilled thinking tokens (default: 256)",
    )
    parser.add_argument(
        "--max-fallback-rate",
        type=float,
        default=MAX_BATCH_FALLBACK_RATE,
        help="Abort if batch fallback rate exceeds this ceiling (default: 0.10)",
    )
    parser.add_argument(
        "--held-out-cases",
        type=Path,
        default=None,
        help="Optional JSON file containing B3/B3-v2 case_ids to exclude from training",
    )
    parser.add_argument(
        "--no-thinking",
        action="store_true",
        help="Emit pure strict JSON assistant completions without <thought> prefix",
    )
    args = parser.parse_args(argv)

    held_out: set[str] = set()
    if args.held_out_cases is not None:
        raw = json.loads(args.held_out_cases.read_text(encoding="utf-8"))
        if isinstance(raw, list):
            for item in raw:
                if isinstance(item, str):
                    held_out.add(item)
                elif isinstance(item, dict) and item.get("case_id"):
                    held_out.add(str(item["case_id"]))
        elif isinstance(raw, dict) and isinstance(raw.get("cases"), list):
            for item in raw["cases"]:
                if isinstance(item, dict) and item.get("case_id"):
                    held_out.add(str(item["case_id"]))

    cfg = DistillConfig(
        max_batch_fallback_rate=args.max_fallback_rate,
        max_match_fallback_rate=args.max_fallback_rate,
        max_reasoning_tokens=args.max_reasoning_tokens,
        held_out_case_ids=frozenset(held_out),
        include_thinking_in_sft=not args.no_thinking,
    )
    cases = load_cases_from_path(args.input)
    result = build_distillation_datasets(cases, config=cfg)
    written = write_distill_result(args.out_dir, result)
    print(json.dumps({"written": {k: str(v) for k, v in written.items()}, "report": result.report}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
