"""Typed PendingDecision pipeline (fable-improvements.md item 1).

One structured object flows from the bridge poll to the planner to the
executor. The planner chooses among ``option_id``s; submission happens by
id; display strings are rendered *from* the structure and never parsed
back *into* it.

Option-id scheme (family-agnostic; the executor dispatches on prefix):

    idx:<n>        — ActionsAvailable action at index n (submit_action_by_index)
    tgt:<iid>      — SelectTargets candidate instance id (submit_targets)
    sel:<id>       — SelectN / Search id (submit_selection, multi-select)
    mull:keep|mull — Mulligan decision (submit_mulligan)
    grp:<iid>      — London-mulligan card to bottom (submit_group)
    grp:<iid>:<to> — scry/surveil/split: send card <iid> to destination <to>
                     (one per card; submit_group answers every GroupSpec)
    pass           — pass priority (submit_pass)
"""

from __future__ import annotations

import dataclasses
import itertools
import logging
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from typing import Any

from arenamcp.action_types import NO_TARGETS_DECISION
from arenamcp.card_db import is_unknown_card_name
from arenamcp.mana import LAND_PLAY_ACTION_TYPES, SPELL_CAST_TYPES, face_payment, has_autotap_solution
from arenamcp.target_effects import target_highlight

logger = logging.getLogger(__name__)

SELECT_N_DECLINE = "select_n:decline"


def _normalize_allow_cancel(value: Any) -> str:
    """Normalize AllowCancel strings/enums to ``AllowCancel_*`` (or '')."""
    if isinstance(value, dict):
        if "$none" in value:
            return ""
        value = value.get("e", "")
    text = str(value or "").strip()
    if not text or text in ("AllowCancel_None", "None", "0"):
        return ""
    if not text.startswith("AllowCancel_") and text in ("Continue", "Abort", "No"):
        return f"AllowCancel_{text}"
    return text


@dataclass(frozen=True)
class DecisionOption:
    option_id: str
    label: str  # display only — NEVER parsed for semantics
    # Casts: autotap solution exists. Activations: True with an autotap
    # solution, False when the log's mana check proved the cost unpayable,
    # else None (free or unknown).
    payable: bool | None = None
    meta: dict = field(default_factory=dict)  # prompt enrichment only


@dataclass(frozen=True)
class TargetSlot:
    """One TargetSelection slot of a SelectTargetsRequest.

    MTGA target requests can carry MULTIPLE slots (e.g. an Aura that
    enchants your creature AND exiles an opponent's permanent on enter).
    Each slot has its own legal-candidate set; a submit that fills only
    one slot when several are required is silently rejected and the
    request re-presents — the multi-target wedge (Sheltered by Ghosts,
    Ethereal Armor). Submission must cover every unsatisfied slot.
    """

    target_idx: int
    min_targets: int
    max_targets: int
    selected: int
    candidate_ids: tuple[int, ...]

    @property
    def needs(self) -> int:
        """How many more targets this slot still requires (>=0)."""
        return max(0, self.min_targets - self.selected)


@dataclass(frozen=True)
class PendingDecision:
    request_id: tuple[int, int]  # (gameStateId, msgId); zeros when unknown
    request_type: str  # bridge enum/class name ("SelectTargets", ...)
    options: tuple[DecisionOption, ...]
    min_select: int = 1
    max_select: int = 1
    can_pass: bool = False
    can_cancel: bool = False
    source_label: str = ""
    # SelectTargets only: per-slot structure (empty for other families and
    # for single-slot requests built from older plugin builds).
    slots: tuple[TargetSlot, ...] = ()
    min_weight: int | None = None
    max_weight: int | None = None
    # Arena's own text for the request (its prompt id in the card DB's Prompts
    # table, e.g. "Exile a card."); '' when unknown. SelectN/Search only.
    prompt_text: str = ""
    # A prompt's CardId may name the permanent while sourceId names a
    # transient ability object (Peacekeeper: CardId226, sourceId9005).
    source_instance_id: int = 0
    source_oracle_text: str = ""
    # Arena's declared semantics for a SelectN (GRE SelectionContext /
    # OptionContext); None when the request declares none.
    selection_context: str | None = None
    option_context: str | None = None
    allow_cancel: str = ""
    is_payment_selection: bool = False

    def option_ids(self) -> set[str]:
        return {o.option_id for o in self.options}

    def find(self, option_id: str) -> DecisionOption | None:
        for o in self.options:
            if o.option_id == option_id:
                return o
        return None

    def _select_from_groups_items(self) -> dict[int, list[DecisionOption]]:
        """Options keyed by their SelectFromGroups group index (bug #203)."""
        groups: dict[int, list[DecisionOption]] = {}
        for o in self.options:
            if "group" in o.meta:
                groups.setdefault(int(o.meta["group"]), []).append(o)
        return groups

    def selection_is_valid(self, chosen: list[str]) -> bool:
        """Validate distinct selection ids and the engine's count/weight bounds."""
        if SELECT_N_DECLINE in chosen:
            return chosen == [SELECT_N_DECLINE] and SELECT_N_DECLINE in self.option_ids()
        if not set(chosen).issubset(self.option_ids()):
            return False
        if len(set(chosen)) != len(chosen):
            if self.request_type != "CastingTimeOptions" or not all(
                self.find(oid).meta.get("choiceKind") == "modal"
                and self.find(oid).meta.get("repeatedSelectAllowed") is True
                for oid in chosen
            ):
                return False
        if not self.min_select <= len(chosen) <= self.max_select:
            return False
        if self.request_type == "CastingTimeOptions":
            selected = [self.find(option_id) for option_id in chosen]
            if not selected:
                return False
            first = selected[0].meta
            group = (first.get("childIndex"), first.get("choiceKind"))
            if any(
                (option.meta.get("childIndex"), option.meta.get("choiceKind")) != group for option in selected
            ):
                return False
            minimum, maximum = casting_selection_bounds(first)
            if not minimum <= len(selected) <= maximum:
                return False
        if self.request_type == "Group" and any("spec_index" in o.meta for o in self.options):
            return destination_groups(self, chosen) is not None
        if self.request_type in _GROUPED_TYPES:
            # Each group has its own min/max (bug #203): one keep per type in
            # the Liliana edict, so a single pick from one group is invalid
            # even when the overall total bounds are satisfied.
            counts: dict[int, int] = {}
            for option_id in chosen:
                option = self.find(option_id)
                if option is None:
                    return False
                group = int(option.meta.get("group", 0))
                counts[group] = counts.get(group, 0) + 1
            for group, options in self._select_from_groups_items().items():
                first = options[0]
                lo = int(first.meta.get("group_min", 0))
                hi = int(first.meta.get("group_max", len(options)))
                if not lo <= counts.get(group, 0) <= hi:
                    return False
        weight = sum(int(self.find(option_id).meta.get("weight", 1)) for option_id in chosen)
        return (self.min_weight is None or weight >= self.min_weight) and (
            self.max_weight is None or weight <= self.max_weight
        )


def casting_selection_bounds(meta: dict[str, Any]) -> tuple[int, int]:
    """Counts belong to one casting child, not the flattened parent menu."""
    if meta.get("choiceKind") not in {"modal", "choose_or_cost"}:
        return 1, 1
    minimum = int(meta.get("min", 1))
    maximum = int(meta.get("max", max(1, minimum)))
    return minimum, maximum


def _default_card_resolver(grp_id: int) -> dict:
    try:
        from arenamcp import server

        return server.get_card_info(grp_id)
    except Exception:
        return {}


def _default_name_resolver(grp_id: int) -> str:
    return str(_default_card_resolver(grp_id).get("name") or "")


# --- Log-derived identity of bridge instance ids ------------------------------
# The bridge poll carries bare instance ids. Player.log (the source of truth
# for observation) already revealed what they are — e.g. the surveilled card
# is a Visibility_Private library object in the same GRE event as the
# GroupReq — so labels resolve them from this process's log-fed GameState.


def _live_game_state() -> Any:
    try:
        from arenamcp import server

        return server.game_state
    except Exception:
        return None


def _live_object(instance_id: int) -> Any:
    state = _live_game_state()
    try:
        return state.game_objects.get(int(instance_id)) if state is not None else None
    except Exception:
        return None


def _default_instance_zone(instance_id: int) -> str:
    """'Hand' / 'Battlefield' / ... for an instance, or '' when unknown."""
    obj = _live_object(instance_id)
    if obj is None:
        return ""
    try:
        zone = _live_game_state().zones.get(obj.zone_id)
        return _zone_name(getattr(zone.zone_type, "value", "")) if zone is not None else ""
    except Exception:
        return ""


def _default_instance_card(instance_id: int) -> dict[str, Any]:
    """{grp_id, name, type_line, mana_cost, cmc} for an instance, or {}."""
    grp_id = int(getattr(_live_object(instance_id), "grp_id", 0) or 0)
    if not grp_id:
        return {}
    info = _default_card_resolver(grp_id) or {}
    card: dict[str, Any] = {"grp_id": grp_id}
    if not info.get("error"):
        card.update(
            {
                k: info[k]
                for k in ("name", "type_line", "mana_cost", "cmc", "oracle_text")
                if info.get(k) not in (None, "")
            }
        )
    return card


def _default_activation_unaffordable(action: dict[str, Any]) -> bool:
    """The log's mana check proved this activation unpayable now.

    Player.log's ActionsAvailableReq carries the same actions as the bridge
    poll. When Arena attaches no autotap solution to an activation,
    gamestate_decisions checks the ability's mana cost against our untapped
    sources and flags the action ``_unaffordable`` (the coach's
    "[NEED:{2}{G}]" tag). False when the log has no verdict for it.
    """
    instance_id = int(action.get("instanceId") or 0)
    if not instance_id:
        return False
    ability_id = int(action.get("abilityGrpId") or 0)
    state = _live_game_state()
    try:
        raw_actions = list(getattr(state, "legal_actions_raw", None) or [])
    except Exception:
        return False
    for raw in raw_actions:
        if (
            isinstance(raw, dict)
            and str(raw.get("actionType") or "").removeprefix("ActionType_") == "Activate"
            and int(raw.get("instanceId") or 0) == instance_id
            and int(raw.get("abilityGrpId") or 0) == ability_id
        ):
            return bool(raw.get("_unaffordable"))
    return False


_ZONE_NAMES = {
    "battlefield",
    "hand",
    "graveyard",
    "exile",
    "library",
    "stack",
    "command",
    "limbo",
    "pending",
    "revealed",
}


def _enum_text(raw: Any) -> str:
    if isinstance(raw, dict):  # mac adapter enum dump {"e": name, "v": value}
        raw = raw.get("e") or ""
    return str(raw or "").strip()


def _zone_name(raw: Any) -> str:
    """'ZoneType_Library' / 'Library' -> 'Library'; '' when unrecognized."""
    text = _enum_text(raw).removeprefix("ZoneType_")
    return text.capitalize() if text.lower() in _ZONE_NAMES else ""


def _sub_zone_name(raw: Any) -> str:
    """'SubZoneType_Top' / 'Top' -> 'Top'; None/absent -> ''."""
    text = _enum_text(raw).removeprefix("SubZoneType_")
    return "" if text.lower() in ("", "none") else text.capitalize()


# --- Rules text -------------------------------------------------------------

_ARENA_MANA = re.compile(r"\{(o[^{}]*)\}")


def _arena_symbols(group: str) -> str:
    """Arena's '{o1o(U/R)o(U/R)}' -> '{1}{U/R}{U/R}'."""
    symbols = re.findall(r"o(\([^)]*\)|\d+|[A-Za-z])", group)
    return "".join("{" + s.strip("()") + "}" for s in symbols) if symbols else "{" + group + "}"


def clean_rules_text(text: str, name: str = "") -> str:
    """Arena localization text as players read it: no markup, {2} not {o2}."""
    text = re.sub(r"<[^>]*>", "", text or "")
    text = _ARENA_MANA.sub(lambda m: _arena_symbols(m.group(1)), text)
    text = text.replace("CARDNAME", name or "this card")
    return " ".join(text.split())


def label_sibling_activations(decision: Any, describe: Any = None) -> Any:
    """Name each ability when one permanent offers several activations.

    Every activation was labelled "Activate: <source>", so a planeswalker's
    loyalty abilities were identical options: the model asked for Jace's
    draw and picked his surveil (bug_20261006_140351). Each sibling gets
    its loyalty cost and rules text in brackets (label parsers stop at
    "["); one that can't be told apart from its siblings is withheld.
    """
    from arenamcp.gre_action_matcher import ability_label, describe_ability, sibling_activation_groups

    groups = sibling_activation_groups(option.meta for option in decision.options)
    if not groups:
        return decision
    describe = describe or describe_ability
    options = list(decision.options)
    withheld: set[int] = set()
    for indices in groups.values():
        abilities = {int(options[i].meta.get("abilityGrpId") or 0) for i in indices}
        texts = {aid: ability_label(*describe(aid)) if aid else "" for aid in abilities}
        for i in indices:
            text = texts[int(options[i].meta.get("abilityGrpId") or 0)]
            if not text or sum(other.lower() == text.lower() for other in texts.values()) > 1:
                withheld.add(i)
            else:
                options[i] = replace(options[i], label=f"{options[i].label} [{text}]")
    if withheld:
        logger.warning(
            "Ambiguous activations: withholding %s — their abilities can't be told apart",
            [(options[i].label, options[i].meta.get("abilityGrpId")) for i in sorted(withheld)],
        )
    return replace(decision, options=tuple(option for i, option in enumerate(options) if i not in withheld))


def _default_ability_description(ability_grp_id: int) -> tuple[str, str]:
    """(loyalty cost, rules text) — the same lookup the sibling-activation
    labels in autopilot use, so both label paths agree."""
    if not ability_grp_id:
        return "", ""
    try:
        from arenamcp import gre_action_matcher

        cost, text = gre_action_matcher.describe_ability(int(ability_grp_id))
        return str(cost or ""), str(text or "")
    except Exception:
        pass
    try:
        from arenamcp.card_db import get_card_database

        return "", get_card_database().get_ability_text(int(ability_grp_id)) or ""
    except Exception:
        return "", ""


# Keyword abilities activated away from the battlefield. The model read
# "Activate: Undulating Witness" (Basic landcycling, from hand) as a pump, as
# impossible "since it's still in hand", or as a graveyard ability
# (2026-10-06). The zone is implied when the log can't place the card.
_KEYWORD_ACTIVATIONS: tuple[tuple[str, str, str], ...] = (
    (r"basic landcycling", "discard it to search for a basic land card and put it into your hand", "Hand"),
    (r"(\w+)cycling", "discard it to search for a {0} card and put it into your hand", "Hand"),
    (r"cycling", "discard it to draw a card", "Hand"),
    (r"channel", "", "Hand"),
    (r"forecast", "", "Hand"),
    (
        r"(?:commander )?ninjutsu",
        "return an unblocked attacker you control to hand to put this onto the battlefield tapped and attacking",
        "Hand",
    ),
    (r"transmute", "discard it to search for a card with the same mana value; sorcery speed", "Hand"),
    (
        r"bloodrush",
        "discard it: target attacking creature gets this card's power, toughness and abilities",
        "Hand",
    ),
    (r"reinforce", "discard it to put +1/+1 counters on target creature", "Hand"),
    (
        r"unearth",
        "return it to the battlefield with haste; it's exiled at end of turn; sorcery speed",
        "Graveyard",
    ),
    (r"embalm", "exile it to create a token copy of it; sorcery speed", "Graveyard"),
    (r"eternalize", "exile it to create a 4/4 black Zombie token copy of it; sorcery speed", "Graveyard"),
    (
        r"scavenge",
        "exile it to put +1/+1 counters equal to its power on target creature; sorcery speed",
        "Graveyard",
    ),
    (r"encore", "exile it to create token copies that attack this turn; sorcery speed", "Graveyard"),
)

_FROM_ZONE = {
    "Hand": "from hand",
    "Graveyard": "from graveyard",
    "Exile": "from exile",
    "Command": "from command zone",
    "Library": "from library",
}


def _keyword_activation(text: str) -> tuple[str, str]:
    """(short reminder, implied source zone) for a keyword ability's text."""
    lowered = text.lower()
    for pattern, reminder, zone in _KEYWORD_ACTIVATIONS:
        match = re.match(pattern + r"\b", lowered)
        if match:
            kind = match.group(1).capitalize() if match.groups() else ""
            return reminder.format(kind), zone
    return "", ""


def _activation_label(name: str, ability_grp_id: int, zone: str, *, describe: bool) -> str:
    """'Activate: <Name> [from hand: <cost>: <ability text> — <reminder>]'.

    The source name stays right after "Activate:" and everything else is in
    one bracket, so autopilot's _activation_source_name (which stops at "[")
    and the coach's bracket stripping keep reading the bare name. ``describe``
    is False for a permanent offering several abilities: autopilot's
    _label_sibling_activations appends their "[cost: text]" itself.
    """
    cost, raw_text = _default_ability_description(ability_grp_id) if ability_grp_id else ("", "")
    text = clean_rules_text(raw_text, name).replace("[", "(").replace("]", ")")
    reminder, implied_zone = _keyword_activation(text)
    where = _FROM_ZONE.get(_zone_name(zone) or implied_zone, "")
    detail = ""
    if describe and text:
        detail = text if len(text) <= 160 else text[:157].rstrip() + "…"
        if cost:
            detail = f"{cost}: {detail}"
        if reminder and "(" not in text:
            detail += f" — {reminder}"
    inner = ": ".join(part for part in (where, detail) if part)
    base = f"Activate: {name or 'ability'}"
    return f"{base} [{inner}]" if inner else base


_ACTIONS_AVAILABLE_TYPES = {
    "ActionsAvailable",
    "ActionsAvailableReq",
    "ActionsAvailableRequest",
}
_SELECT_TARGETS_TYPES = {"SelectTargets", "SelectTargetsRequest"}
_SELECT_N_TYPES = {"SelectN", "SelectNRequest", "Search", "SearchRequest"}
_MULLIGAN_TYPES = {"Mulligan", "MulliganReq", "MulliganRequest"}
_GROUP_TYPES = {"Group", "GroupReq", "GroupRequest"}
_SELECT_FROM_GROUPS_TYPES = {
    "SelectFromGroups",
    "SelectFromGroupsReq",
    "SelectFromGroupsRequest",
    "select_from_groups",
}
# A library search whose candidates come pre-grouped (Fblthp, Knows the Way:
# "search for up to X basic lands" sends one SearchFromGroupsReq per land with
# the matching library cards in a group). 2026-10-21 21:07 and 21:17: untyped,
# the planner answered "Done" and the bridge refused it — MANUAL REQUIRED on
# an ETB that only wanted a Forest.
_SEARCH_FROM_GROUPS_TYPES = {
    "SearchFromGroups",
    "SearchFromGroupsReq",
    "SearchFromGroupsRequest",
    "search_from_groups",
}
_GROUPED_TYPES = frozenset({"SelectFromGroups", "SearchFromGroups"})
_CASTING_TYPES = {
    "CastingTimeOptions",
    "CastingTimeOptionsReq",
    "CastingTimeOptionRequest",
    "CastingTimeOptionsRequest",
}
_OPTIONAL_TYPES = {
    "OptionalAction",
    "OptionalActionReq",
    "OptionalActionRequest",
    "OptionalActionMessage",
    "OptionalActionMessageReq",
    "OptionalActionMessageRequest",
}


def _prompt_card_ids(poll: dict[str, Any]) -> list[int]:
    """Instance ids in the request prompt's CardId parameters (log or reflected bridge shape)."""
    containers = (poll, poll.get("request_payload"), poll.get("decision_context"))
    for container in containers:
        prompt = container.get("prompt") if isinstance(container, dict) else None
        if not isinstance(prompt, dict):
            continue
        ids: list[int] = []
        for param in prompt.get("parameters") or prompt.get("Parameters") or []:
            if not isinstance(param, dict):
                continue
            if str(param.get("parameterName") or param.get("ParameterName") or "") != "CardId":
                continue
            try:
                raw_val = param.get(
                    "numberValue",
                    param.get("NumberValue", param.get("value", param.get("Value"))),
                )
                value = int(raw_val or 0)
            except (TypeError, ValueError):
                continue
            if value > 0 and value not in ids:
                ids.append(value)
        if ids:
            return ids
    return []


# --- SelectN choices named by prompt ids ---------------------------------------
# Perforating Artist's raid trigger asks "sacrifice a nonland permanent / discard
# a card / lose 3 life" as a SelectN of IdType_PromptParameterIndex: its ids
# (8, 9, 11) are not cards, and each one's meaning is the prompt id at the same
# position of the request's own prompt parameters (unfilteredIds pair with
# prompt.parameters; ids is the subset still legal). 2026-10-19 10:14:56
# (match 1e4ccb0c T14) the model chose between "Option 9" and "Option 11" blind.


def _param_prompt_id(param: Any) -> int:
    """The PromptId value of one prompt parameter (log or reflected bridge shape), or 0."""
    if not isinstance(param, dict):
        return 0
    kind = " ".join(
        str(_enum_text(param.get(key)) or "") for key in ("type", "Type", "valueCase", "ValueCase")
    ).lower()
    value = param.get("promptId", param.get("PromptId"))
    if value is None and "promptid" in kind:
        value = param.get("value", param.get("Value"))
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def prompt_choice_ids(request: Any) -> dict[int, int]:
    """{selection id: prompt id} for a SelectN whose ids index its prompt parameters, else {}.

    ``request`` is the log's selectNReq or the bridge's reflected request
    payload (UnfilteredIds / Ids / ReqPrompt). When Arena omits ``unfilteredIds``
    because every choice is legal (e.g. Crucias's ambitious/expedient), ``ids``
    pairs 1-to-1 with the prompt's ``ParameterType_PromptId`` entries.
    """
    if not isinstance(request, dict):
        return {}
    option_ids = (
        request.get("unfilteredIds")
        or request.get("UnfilteredIds")
        or request.get("select_n_unfiltered_ids")
        or request.get("ids")
        or request.get("Ids")
        or request.get("select_n_ids")
        or []
    )
    for key in ("reqPrompt", "ReqPrompt", "prompt", "Prompt"):
        prompt = request.get(key)
        params = (prompt.get("parameters") or prompt.get("Parameters")) if isinstance(prompt, dict) else None
        prompt_ids = [_param_prompt_id(param) for param in params or []]
        if prompt_ids and all(prompt_ids) and len(prompt_ids) == len(option_ids):
            try:
                return {int(oid): pid for oid, pid in zip(option_ids, prompt_ids, strict=True)}
            except (TypeError, ValueError):
                return {}
    return {}


def prompt_text(prompt_id: int) -> str:
    """Arena's English text for a prompt id ("Lose 3 life"), or ''.

    The card DB's text can be an ICU template ("{1, plural, =1 {Discard a
    card.} ...}"); it comes back rendered without parameters (the singular),
    never as the raw template. ``arena_prompts.prompt_text`` renders a whole
    request prompt with its parameters.
    """
    try:
        from arenamcp.arena_prompts import render_prompt
        from arenamcp.card_db import get_card_database

        raw = get_card_database().get_raw_mtgadb()
        template = str(raw.get_prompt_text(int(prompt_id)) or "") if raw is not None else ""
        if not template or template.lstrip().startswith("#"):  # "#Deprecated ..." says nothing
            return ""
        return render_prompt(template, {})
    except Exception:
        return ""


def _is_prompt_index_type(id_type: Any) -> bool:
    return "promptparameterindex" in _enum_text(id_type).lower().replace("_", "")


_ZONE_DISPLAY_NAMES = {
    "BATTLEFIELD": "Battlefield",
    "HAND": "Hand",
    "GRAVEYARD": "Graveyard",
    "EXILE": "Exile",
    "LIBRARY": "Library",
    "STACK": "Stack",
    "LIMBO": "Limbo",
    "COMMAND": "Command Zone",
    "PENDING": "Pending",
    "REVEALED": "Revealed",
}


def is_zone_id_type(id_type: Any) -> bool:
    """True when a SelectN's IdType names zones (IdType_ZoneInstanceId / ZoneInstanceId)."""
    return "zoneinstanceid" in _enum_text(id_type).lower().replace("_", "")


def format_zone_label(
    zone_type: Any,
    owner_seat_id: int | None = None,
    local_seat_id: int | None = None,
) -> str:
    """Human/model-readable label for a zone instance ('Your Library', 'Your Graveyard', 'Exile', ...)."""
    raw = getattr(zone_type, "name", None) or _enum_text(zone_type)
    normalized = str(raw or "").strip().upper().removeprefix("ZONETYPE_")
    if not normalized or normalized == "UNKNOWN":
        return ""
    base = _ZONE_DISPLAY_NAMES.get(normalized, normalized.replace("_", " ").title())
    if owner_seat_id is not None and owner_seat_id > 0:
        if local_seat_id is not None:
            owner_prefix = "Your" if owner_seat_id == local_seat_id else "Opponent's"
        else:
            owner_prefix = f"Player {owner_seat_id}'s"
        return f"{owner_prefix} {base}"
    return base


def _context_request_conflicts(request_id: tuple[int, int], context: dict[str, Any]) -> bool:
    """True when both request_id and context['request_id'] are non-zero and disagree."""
    if not any(request_id):
        return False
    raw = context.get("request_id")
    if not isinstance(raw, (list, tuple)) or len(raw) != 2:
        return False
    try:
        ctx_rid = (int(raw[0] or 0), int(raw[1] or 0))
    except (TypeError, ValueError):
        return False
    return any(ctx_rid) and ctx_rid != request_id


def _log_zone_choices(
    ids: list[int],
    poll_context: dict[str, Any] | None = None,
    request_id: tuple[int, int] = (0, 0),
) -> dict[int, dict[str, Any]]:
    """Resolved zone choices ({zone_id: {id, zone_type, owner_seat_id, label}}) from decision context."""
    if not ids:
        return {}
    state = _live_game_state()
    state_ctx = getattr(state, "decision_context", None) if state is not None else None
    contexts = []
    if isinstance(poll_context, dict):
        contexts.append(poll_context)
    if isinstance(state_ctx, dict) and not _context_request_conflicts(request_id, state_ctx):
        contexts.append(state_ctx)
    for context in contexts:
        choices = {
            int(choice.get("id") or 0): choice
            for choice in context.get("zone_choices") or []
            if isinstance(choice, dict) and int(choice.get("id") or 0) > 0
        }
        if choices and all(i in choices for i in ids):
            return choices
    return {}


def is_zone_selection_request(poll: dict[str, Any] | None) -> bool:
    """True when a SelectN poll asks the player to choose zone instance IDs (e.g. Finale of Devastation)."""
    if not isinstance(poll, dict):
        return False
    if poll.get("select_n_is_zone"):
        return True
    payload = poll.get("request_payload") if isinstance(poll.get("request_payload"), dict) else {}
    id_type = poll.get("select_n_id_type") or payload.get("idType")
    if id_type:
        return is_zone_id_type(id_type)
    try:
        ids = [int(raw) for raw in poll.get("select_n_ids") or []]
    except (TypeError, ValueError):
        return False
    if not ids:
        return False
    request_id = (int(poll.get("game_state_id") or 0), int(poll.get("msg_id") or 0))
    poll_ctx = poll.get("decision_context") if isinstance(poll.get("decision_context"), dict) else None
    if _log_zone_choices(ids, poll_ctx, request_id):
        return True
    state = _live_game_state()
    state_ctx = getattr(state, "decision_context", None) if state is not None else None
    contexts = [poll_ctx] if isinstance(poll_ctx, dict) else []
    if isinstance(state_ctx, dict) and not _context_request_conflicts(request_id, state_ctx):
        contexts.append(state_ctx)
    for ctx in contexts:
        if is_zone_id_type(ctx.get("id_type")):
            ctx_ids = ctx.get("option_ids") or []
            if ctx_ids and list(ctx_ids) == ids:
                return True
    return False


def _log_prompt_choices(ids: list[int]) -> dict[int, dict[str, Any]]:
    """The log's prompt-choice context for these ids ({id: {prompt_id, text}}), or {}.

    Player.log carries the full SelectNReq; gamestate_decisions keeps its
    resolved choices on the live decision context.
    """
    state = _live_game_state()
    context = getattr(state, "decision_context", None) or {}
    choices = {
        int(choice.get("id") or 0): choice
        for choice in context.get("prompt_choices") or []
        if isinstance(choice, dict)
    }
    return choices if ids and all(i in choices for i in ids) else {}


def _player_label(seat: int) -> str:
    """'You (seat 2, 13 life)' / 'Opponent Jurema (15 life)' for a player target, or ''."""
    state = _live_game_state()
    player = (getattr(state, "players", None) or {}).get(seat) if state is not None else None
    if player is None:
        return ""
    life = getattr(player, "life_total", None)
    life_text = f"{life} life" if isinstance(life, int) else "life unknown"
    if seat == getattr(state, "local_seat_id", None):
        return f"You (seat {seat}, {life_text})"
    name = str(getattr(state, "opponent_name", "") or "").strip()
    return f"Opponent {name} ({life_text})" if name else f"Opponent (seat {seat}, {life_text})"


def native_sole_pass_request(poll: dict[str, Any]) -> tuple[int, int] | None:
    """Bind a forced Pass to a complete, current bridge menu before any filtering."""
    if (
        poll.get("bridge_runtime") != "il2cpp-macos"
        or poll.get("native_sole_pass_verified") is not True
        or poll.get("ok") is not True
        or poll.get("has_pending") is not True
        or poll.get("request_type") != "ActionsAvailable"
        or poll.get("request_class") != "ActionsAvailableRequest"
        or poll.get("can_pass") is not True
        or poll.get("can_cancel") is not False
        or poll.get("allow_undo") is not False
    ):
        return None
    game_id, message_id = poll.get("game_state_id"), poll.get("msg_id")
    if (
        type(game_id) is not int
        or type(message_id) is not int
        or not (1 <= game_id <= 0xFFFFFFFF and 1 <= message_id <= 0xFFFFFFFF)
    ):
        return None
    actions = poll.get("actions")
    if not isinstance(actions, list) or len(actions) != 1 or not isinstance(actions[0], dict):
        return None
    action = actions[0]
    if (
        set(action) != {"actionType", "grpId", "instanceId", "assumeCanBePaidFor"}
        or action["actionType"] not in ("Pass", "ActionType_Pass")
        or type(action["grpId"]) is not int
        or action["grpId"] != 0
        or type(action["instanceId"]) is not int
        or action["instanceId"] != 0
        or action["assumeCanBePaidFor"] is not False
    ):
        return None
    return game_id, message_id


def build_pending_decision(
    poll: dict[str, Any] | None,
    *,
    resolve_name: Callable[[int], str] = _default_name_resolver,
    resolve_instance: Callable[[int], str] | None = None,
    resolve_zone: Callable[[int], str] | None = None,
    resolve_card: Callable[[int], dict[str, Any]] | None = None,
    activation_unaffordable: Callable[[dict[str, Any]], bool] | None = None,
    resolve_prompt: Callable[[int], str] | None = None,
    resolve_player: Callable[[int], str] | None = None,
    mana_source_ids: frozenset[int] = frozenset(),
    game_state: dict[str, Any] | None = None,
) -> PendingDecision | None:
    """Build a PendingDecision from a raw get_pending_actions() response.

    Returns None when nothing is pending or the request family isn't
    structurally mapped yet (callers keep their legacy path as fallback —
    fable-improvements.md migration note).

    ``resolve_zone`` / ``resolve_card`` map a bridge instance id to its zone
    and card identity for labels; both default to the log-fed GameState.
    ``activation_unaffordable`` answers whether an activation Arena gave no
    autotap solution failed the mana check (default: the log's verdict).
    ``resolve_prompt`` maps a GRE prompt id to its text (default: the card
    database); ``resolve_player`` labels a player target by seat (default:
    the log-fed GameState). ``mana_source_ids`` opts in only the current
    haste-relay wearer; ordinary mana sources remain hidden for auto-pay.
    """
    resolve_zone = resolve_zone or _default_instance_zone
    resolve_card = resolve_card or _default_instance_card
    activation_unaffordable = activation_unaffordable or _default_activation_unaffordable
    resolve_prompt = resolve_prompt or prompt_text
    resolve_player = resolve_player or _player_label
    if not poll or not poll.get("has_pending"):
        return None

    request_type = str(poll.get("request_type") or "")
    request_class = str(poll.get("request_class") or "")
    rtype = request_type or request_class
    request_id = (
        int(poll.get("game_state_id") or 0),
        int(poll.get("msg_id") or 0),
    )
    can_pass = bool(poll.get("can_pass"))
    can_cancel = bool(poll.get("can_cancel"))
    prompt_label = poll.get("prompt")
    # A structured prompt ({promptId, parameters}) is not a label.
    source_label = str(
        poll.get("source_card") or (prompt_label if isinstance(prompt_label, str) else "") or ""
    )

    if rtype in _CASTING_TYPES or request_class in _CASTING_TYPES:
        options_list = [
            DecisionOption(f"idx:{index}", _casting_label(action, resolve_instance), meta=dict(action))
            for index, action in enumerate(poll.get("actions") or [])
            if action.get("actionType") == "CastingTimeOption"
        ]
        if game_state and options_list:
            from arenamcp.casting_options import extra_choose_x_for_actions

            template_meta, extras = extra_choose_x_for_actions(
                game_state,
                (opt.meta for opt in options_list),
                default_min=poll.get("numeric_min"),
                default_max=poll.get("numeric_max"),
                step=poll.get("numeric_step") or 1,
                disallowed=poll.get("numeric_disallowed") or (),
                disallow_even=bool(poll.get("numeric_disallow_even")),
                disallow_odd=bool(poll.get("numeric_disallow_odd")),
                default_source_id=int(poll.get("source_instance_id") or 0),
                default_grp_id=int(poll.get("grp_id") or 0),
                resolve_card=resolve_card,
            )
            if template_meta is not None:
                for val in extras:
                    options_list.append(
                        DecisionOption(
                            f"x:{val}",
                            f"X = {val}",
                            meta={
                                **template_meta,
                                "numericValue": val,
                                "label": f"X = {val}",
                                "submitVia": "submit_x",
                            },
                        )
                    )
        options = tuple(options_list)
        return (
            PendingDecision(
                request_id,
                "CastingTimeOptions",
                options,
                min_select=min(casting_selection_bounds(option.meta)[0] for option in options),
                max_select=max(casting_selection_bounds(option.meta)[1] for option in options),
                can_cancel=can_cancel,
                source_label=source_label,
            )
            if options
            else None
        )
    if rtype in _OPTIONAL_TYPES or request_class in _OPTIONAL_TYPES:
        from arenamcp import arena_prompts

        source_id = int(poll.get("source_instance_id") or 0)
        if not source_label and resolve_instance and source_id:
            source_label = resolve_instance(source_id)
        # The source id is often a trigger object that names nothing; the
        # prompt's CardId parameters name the card asking (2026-10-11:
        # Witch-Blessed Meadow's "pay 3 life?" reached the model unnamed).
        prompt_ids = _prompt_card_ids(poll)
        prompt_names = (
            [name for name in (resolve_instance(i) for i in prompt_ids) if name] if resolve_instance else []
        )
        if not source_label and prompt_names:
            source_label = prompt_names[0]
        recipient_ids = [int(i) for i in (poll.get("optional_recipients") or []) if int(i or 0) > 0]
        recipient_names = (
            [name for name in (resolve_instance(i) for i in recipient_ids) if name]
            if resolve_instance
            else []
        )
        prompt_obj = arena_prompts.request_prompt(
            poll, poll.get("request_payload"), poll.get("decision_context")
        )
        text = arena_prompts.prompt_text(prompt_obj, resolve_instance)
        if (
            not text
            and int((prompt_obj or {}).get("promptId") or 0) == 144
            and recipient_names
            and any("ZoneTransfer" in str(m) for m in (poll.get("optional_mechanics") or []))
        ):
            text = f"Return {', '.join(recipient_names)} to the command zone?"
        details = {
            "sourceId": source_id,
            "mechanics": poll.get("optional_mechanics") or [],
            "recipients": poll.get("optional_recipients") or [],
        }
        if prompt_ids:
            details["promptCardIds"] = prompt_ids
            details["promptCards"] = prompt_names
        if recipient_names:
            details["recipientCards"] = recipient_names
        if text:
            details["promptText"] = text
        return PendingDecision(
            request_id,
            "OptionalAction",
            (
                DecisionOption("optional:accept", "Accept the optional effect", meta=details),
                DecisionOption("optional:decline", "Decline the optional effect", meta=details),
            ),
            source_label=source_label,
            prompt_text=text,
        )

    if rtype in _ACTIONS_AVAILABLE_TYPES or (not rtype and poll.get("actions")):
        return _build_actions_available(
            poll,
            request_id,
            can_pass,
            can_cancel,
            source_label,
            resolve_name,
            resolve_zone,
            activation_unaffordable,
            resolve_instance,
            mana_source_ids,
        )
    if rtype in _SELECT_TARGETS_TYPES or request_class in _SELECT_TARGETS_TYPES:
        source_id = int(
            poll.get("source_instance_id") or (poll.get("request_payload") or {}).get("sourceId") or 0
        )
        if not source_label and resolve_instance and source_id:
            source_label = resolve_instance(source_id)
        return _build_select_targets(
            poll, request_id, can_cancel, source_label, resolve_name, resolve_instance, resolve_player
        )
    if rtype in _SELECT_N_TYPES or request_class in _SELECT_N_TYPES:
        # Say what Arena asks (ledger #79, 2026-10-19 11:35:23: Unscrupulous
        # Agent's "Exile a card." from our hand reached the model as a bare
        # list, and it exiled Shock as if casting it). The card asking a hand
        # choice is named in the prompt note (select_n_note), not in
        # source_label: that label is part of the request fingerprint, which
        # must not depend on a resolver.
        decision = _build_select_n(
            poll,
            request_id,
            rtype,
            can_cancel,
            source_label,
            resolve_name,
            resolve_instance,
            resolve_prompt,
            resolve_card,
        )
        if decision is None:
            return None
        # The module's own prompt_text (one prompt id, no parameters) stays
        # importable and patchable; this renders the request's prompt whole.
        from arenamcp import arena_prompts

        text = arena_prompts.prompt_text(
            arena_prompts.request_prompt(poll, poll.get("request_payload"), poll.get("decision_context")),
            resolve_instance,
        )
        return dataclasses.replace(decision, prompt_text=text) if text else decision
    if rtype in _SELECT_FROM_GROUPS_TYPES or request_class in _SELECT_FROM_GROUPS_TYPES:
        source_id = int(
            poll.get("source_instance_id") or (poll.get("request_payload") or {}).get("sourceId") or 0
        )
        if not source_label and resolve_instance and source_id:
            source_label = resolve_instance(source_id)
        return _build_select_from_groups(
            poll, request_id, can_cancel, source_label, resolve_name, resolve_instance
        )
    if rtype in _SEARCH_FROM_GROUPS_TYPES or request_class in _SEARCH_FROM_GROUPS_TYPES:
        source_id = int(
            poll.get("source_instance_id") or (poll.get("request_payload") or {}).get("sourceId") or 0
        ) or _prompt_card_instance(poll)
        if not source_label and resolve_instance and source_id:
            source_label = resolve_instance(source_id)
        return _build_select_from_groups(
            poll,
            request_id,
            can_cancel,
            source_label,
            resolve_name,
            resolve_instance,
            request_type="SearchFromGroups",
        )
    if rtype in _GROUP_TYPES or request_class in _GROUP_TYPES:
        return _build_group(poll, request_id, can_cancel, source_label, resolve_instance, resolve_card)
    if rtype in _MULLIGAN_TYPES or request_class in _MULLIGAN_TYPES:
        return PendingDecision(
            request_id=request_id,
            request_type="Mulligan",
            options=(
                DecisionOption("mull:keep", "Keep this hand"),
                DecisionOption("mull:mull", "Mulligan"),
            ),
            can_pass=False,
            can_cancel=False,
        )
    return None


def _casting_label(action: dict, resolve_instance: Callable[[int], str] | None = None) -> str:
    label = str(action.get("label") or action.get("choiceKind") or "Casting choice")
    if action.get("choiceKind") == "selection":
        ids = action.get("selectionIds") or []
        if not ids:
            return "Choose no creature for this casting-cost selection"
        names = [
            ((resolve_instance(iid) if resolve_instance else "") or f"creature #{iid}") + f" [id:{iid}]"
            for iid in ids
        ]
        return "Casting-cost selection: " + ", ".join(names)
    if action.get("choiceKind") == "modal" and action.get("grpId"):
        from arenamcp.card_db import get_card_database

        rules = get_card_database().get_ability_text(int(action["grpId"]))
        if rules:
            import re

            label += ": " + re.sub(r"<[^>]*>", "", rules)
    return label


def _alternative_cost_kind(action: dict) -> str:
    """The keyword of the alternative cost a cast action uses ("Sneak"), '' for a normal cast.

    Arena marks such a cast with ``alternativeGrpId``, the ability id of the
    cost ("Sneak {oW}", grp 203047 on Leonardo, Big Brother). Before 2026-10-19
    the label read a plain "Cast Leonardo, Big Brother" in the declare-blockers
    step and the model took it for an ordinary cast ("puts a 4/3 body down",
    match be1a945f T6; ledger #156).
    """
    alternative = int(action.get("alternativeGrpId") or 0)
    if not alternative:
        return ""
    _cost, text = _default_ability_description(alternative)
    from arenamcp.sneak import is_sneak_ability

    if is_sneak_ability(text):
        return "Sneak"
    word = re.match(r"\s*([A-Za-z]+)", str(text or ""))
    return word.group(1).title() if word else "alternative cost"


def _sneak_note(name: str, action: dict) -> str:
    """'via Sneak {2}{W} (Sneak {W} + commander tax): return an unblocked attacker you control to
    its owner's hand; Leonardo, Big Brother enters tapped and attacking'."""
    from arenamcp.sneak import braced, sneak_cost

    try:
        from arenamcp.board_model import _action_cost

        paid = braced(_action_cost(action.get("manaCost")))
    except Exception:
        paid = ""
    _ability_cost, text = _default_ability_description(int(action.get("alternativeGrpId") or 0))
    printed = sneak_cost({"oracle_text": text})
    paid = paid or printed
    extra = f" (Sneak {printed} + commander tax)" if printed and paid and paid != printed else ""
    return (
        f"via Sneak {paid}{extra}: return an unblocked attacker you control to its owner's hand; "
        f"{name} enters tapped and attacking"
    )


def _build_actions_available(
    poll: dict[str, Any],
    request_id: tuple[int, int],
    can_pass: bool,
    can_cancel: bool,
    source_label: str,
    resolve_name: Callable[[int], str],
    resolve_zone: Callable[[int], str] | None = None,
    activation_unaffordable: Callable[[dict[str, Any]], bool] | None = None,
    resolve_instance: Callable[[int], str] | None = None,
    mana_source_ids: frozenset[int] = frozenset(),
) -> PendingDecision | None:
    options: list[DecisionOption] = []
    saw_pass = False
    actions = poll.get("actions") or []
    # Permanents offering several different abilities (Jace's loyalty
    # abilities): autopilot's _label_sibling_activations names those.
    abilities_by_source: dict[int, set[int]] = {}
    for action in actions:
        if str(action.get("actionType") or "").removeprefix("ActionType_") == "Activate":
            abilities_by_source.setdefault(int(action.get("instanceId") or 0), set()).add(
                int(action.get("abilityGrpId") or 0)
            )
    siblings = {iid for iid, ids in abilities_by_source.items() if iid and len(ids) > 1}
    for i, action in enumerate(actions):
        atype = str(action.get("actionType") or "")
        if atype and not atype.startswith("ActionType_"):
            atype = f"ActionType_{atype}"
        grp_id = int(action.get("grpId") or 0)
        name = resolve_name(grp_id) if grp_id else ""
        if (not name or is_unknown_card_name(name)) and resolve_instance is not None:
            name = resolve_instance(int(action.get("instanceId") or 0)) or name
        payable: bool | None = None
        ability_text = ""
        if atype == "ActionType_Pass":
            saw_pass = True
            options.append(DecisionOption("pass", "Pass"))
            continue
        if atype in (
            "ActionType_Activate_Mana",
            "ActionType_ActivateMana",
            "ActionType_FloatMana",
        ):
            if int(action.get("instanceId") or 0) in mana_source_ids:
                options.append(
                    DecisionOption(
                        f"idx:{i}",
                        f"Bank mana: {name or 'equipped creature'} [haste relay; name the spell to pay for]",
                        meta={**action, "actionType": atype, "hasteRelayMana": True},
                    )
                )
            # Mana abilities tap sources to float mana; MTGA automatically taps
            # mana when casting spells or paying costs. Exposing them in
            # ActionsAvailable causes autopilot to tap lands one by one for no spell.
            continue
        alternative = ""
        alternative_text = ""
        if atype.removeprefix("ActionType_") in SPELL_CAST_TYPES:
            payable = has_autotap_solution(action) if atype == "ActionType_Cast" else face_payment(action)
            # A spell that costs no mana has nothing to tap, so Arena sends it
            # with neither manaCost nor an AutoTap solution; it is free, not
            # unpayable. 2026-11-08 21:26 (match b55e160b): Chrome Mox was
            # offered every turn as {"actionType": "ActionType_Cast", "grpId":
            # 19831, "instanceId": 352, "shouldStop": true}, was withheld as
            # "cannot auto-pay" and never cast in any logged game, while the
            # mulligan policy kept two-land hands because of it.
            if payable is False and face_payment(action) is None:
                payable = None
            alternative = _alternative_cost_kind(action)
            if alternative:
                _, alternative_text = _default_ability_description(int(action["alternativeGrpId"]))
                # Non-mana alternative costs have no AutoTap solution. They
                # still need their sacrifice/exile choice, not a mana veto.
                if not payable and not action.get("manaCost"):
                    payable = None
            label = f"Cast {name or 'spell'}" + (" (cannot auto-pay)" if payable is False else "")
            if alternative == "Sneak":
                # A trailing [tag]: every "Cast X" name parser strips it as decoration.
                label += f" [{_sneak_note(name or 'it', action)}]"
            elif alternative:
                label += f" [alternative cost: {alternative_text or alternative}]"
        elif atype == "ActionType_Special":
            # A special action is not a land play. Arena exposes plot here,
            # with its own manaCost rather than the creature's casting cost.
            label = f"Special action: {name or 'card'}"
            payable = True if has_autotap_solution(action) else None
        elif atype in LAND_PLAY_ACTION_TYPES:
            if atype == "ActionType_Play":
                label = f"Play land: {name or 'land'}"
            else:
                label = f"Play land: {name or 'land'} (MDFC land face — not the spell)"
        elif atype == "ActionType_Activate":
            # Arena offers an activation whenever it is legal to announce; it
            # does not promise the cost is payable. No autotap solution plus a
            # failed mana check means announcing it only reaches a PayCosts
            # nothing can pay (2026-10-07 18:03:46: Kami of Bamboo Groves'
            # {2}{G} channel with every land tapped, picked and cancelled
            # twice). Free activations (tap/sacrifice only) stay None.
            payable = True if has_autotap_solution(action) else None
            if payable is None and activation_unaffordable is not None:
                try:
                    if activation_unaffordable(action):
                        payable = False
                except Exception:
                    logger.debug("activation affordability lookup failed", exc_info=True)
            # Keep the selected ability's untruncated rules separate from its
            # display label. Flattened card text can combine mana and non-mana
            # abilities, hiding the activation's tap/sacrifice reservation.
            ability_cost, ability_rules = _default_ability_description(int(action.get("abilityGrpId") or 0))
            ability_text = f"{ability_cost}: {ability_rules}" if ability_cost else ability_rules
            source_id = int(action.get("instanceId") or 0)
            zone = ""
            if source_id and resolve_zone is not None:
                try:
                    zone = resolve_zone(source_id) or ""
                except Exception:
                    zone = ""
            label = _activation_label(
                name,
                int(action.get("abilityGrpId") or 0),
                zone,
                describe=source_id not in siblings,
            )
        else:
            label = atype.replace("ActionType_", "") or f"Action {i}"
        payments = action.get("autoTapActions")
        solution = action.get("autoTapSolution")
        if payments is None and isinstance(solution, dict):
            payments = solution.get("autoTapActions")
        options.append(
            DecisionOption(
                option_id=f"idx:{i}",
                label=label,
                payable=payable,
                meta={
                    "actionType": atype,
                    "grpId": grp_id,
                    "instanceId": int(action.get("instanceId") or 0),
                    "abilityGrpId": int(action.get("abilityGrpId") or 0),
                    "manaCost": action.get("manaCost"),
                    "autoTapActions": payments if isinstance(payments, list) else [],
                    "hasAutoTap": has_autotap_solution(action),
                    **({"ability_text": ability_text} if ability_text else {}),
                    **({"targets": action["targets"]} if action.get("targets") else {}),
                    # The alternative cost Arena offers this cast through (Sneak: ledger #156).
                    **(
                        {"alternativeGrpId": int(action.get("alternativeGrpId") or 0)}
                        if action.get("alternativeGrpId")
                        else {}
                    ),
                    **({"alternative": alternative} if alternative else {}),
                    **({"alternativeCostText": alternative_text} if alternative_text else {}),
                },
            )
        )
    if can_pass and not saw_pass:
        options.append(DecisionOption("pass", "Pass"))
    if not options:
        return None
    return PendingDecision(
        request_id=request_id,
        request_type="ActionsAvailable",
        options=tuple(options),
        can_pass=can_pass or saw_pass,
        can_cancel=can_cancel,
        source_label=source_label,
    )


def _build_select_targets(
    poll: dict[str, Any],
    request_id: tuple[int, int],
    can_cancel: bool,
    source_label: str,
    resolve_name: Callable[[int], str],
    resolve_instance: Callable[[int], str] | None = None,
    resolve_player: Callable[[int], str] | None = None,
) -> PendingDecision | None:
    options: list[DecisionOption] = []
    seen: set[int] = set()
    for cand in poll.get("target_candidates") or []:
        if cand.get("legalAction", "Select") not in ("Select", "SelectAction_Select", 1):
            continue
        iid = int(cand.get("targetInstanceId") or cand.get("instanceId") or 0)
        if not iid or iid in seen:
            continue
        seen.add(iid)
        grp_id = int(cand.get("grpId") or 0)
        name = resolve_instance(iid) if resolve_instance else ""
        name = name or (resolve_name(grp_id) if grp_id else "")
        meta = {"instanceId": iid, "grpId": grp_id, "targetIdx": cand.get("targetIdx")}
        # A player target's id is its seat: "Target #1 / Target #2" left the
        # model to guess which one was its own face (a9cd5a2e).
        player = "" if name or grp_id or resolve_player is None else resolve_player(iid)
        if player:
            name = player
            meta["player_seat"] = iid
        # Arena's own good/bad verdict on this target (target_effects.target_highlight).
        highlight = target_highlight(cand.get("highlight"))
        if highlight:
            meta["highlight"] = highlight
        options.append(DecisionOption(option_id=f"tgt:{iid}", label=name or f"Target #{iid}", meta=meta))
    if not options:
        return None

    # Reconstruct per-slot structure so submission can cover EVERY slot a
    # multi-target request requires (not just the first). The flat
    # ``options`` list above stays for prompt/LLM presentation.
    slots: list[TargetSlot] = []
    for sel in poll.get("target_selections") or []:
        sel = sel or {}
        cand_ids: list[int] = []
        cseen: set[int] = set()
        slot_targets = sel.get("targets")
        if slot_targets is None:
            slot_targets = [
                candidate
                for candidate in poll.get("target_candidates") or []
                if candidate.get("targetIdx", sel.get("targetIdx")) == sel.get("targetIdx")
            ]
        for t in slot_targets:
            if t.get("legalAction", "Select") not in ("Select", "SelectAction_Select", 1):
                continue
            iid = int(t.get("targetInstanceId") or t.get("instanceId") or 0)
            if iid and iid not in cseen:
                cseen.add(iid)
                cand_ids.append(iid)
        slots.append(
            TargetSlot(
                target_idx=int(sel.get("targetIdx") or 0),
                min_targets=int(sel.get("minTargets", 1)),
                max_targets=int(sel.get("maxTargets", 1)),
                selected=int(sel.get("selectedTargets") or 0),
                candidate_ids=tuple(cand_ids),
            )
        )

    if slots:
        min_sel = sum(slot.needs for slot in slots)
        max_sel = sum(max(0, slot.max_targets - slot.selected) for slot in slots)
    else:
        min_sel, max_sel = 1, 1
    return PendingDecision(
        request_id=request_id,
        request_type="SelectTargets",
        options=tuple(options),
        min_select=min_sel,
        max_select=max_sel,
        can_cancel=can_cancel,
        source_label=source_label,
        slots=tuple(slots),
    )


def _build_select_n(
    poll: dict[str, Any],
    request_id: tuple[int, int],
    rtype: str,
    can_cancel: bool,
    source_label: str,
    resolve_name: Callable[[int], str],
    resolve_instance: Callable[[int], str] | None = None,
    resolve_prompt: Callable[[int], str] | None = None,
    resolve_card: Callable[[int], dict[str, Any]] | None = None,
) -> PendingDecision | None:
    ids = poll.get("select_n_ids") or poll.get("search_candidates") or []
    is_search = "Search" in rtype or "Search" in str(poll.get("request_class") or "")
    if not is_search:
        land_decision = _build_basic_land_choice(poll, request_id, can_cancel, source_label, resolve_instance)
        if land_decision is not None:
            return land_decision
        name_decision = _build_card_name_choice(
            poll, request_id, can_cancel, source_label, resolve_instance, resolve_card
        )
        from arenamcp.card_name_choice import is_card_name_request

        if name_decision is not None or is_card_name_request(poll):
            # Missing name identities must never become generic instance IDs.
            return name_decision
        color_decision = _build_color_choice(poll, request_id, can_cancel, source_label, resolve_instance)
        if color_decision is not None:
            return color_decision
        type_decision = _build_subtype_choice(poll, request_id, can_cancel, source_label, resolve_instance)
        if type_decision is not None:
            return type_decision
        prompt_decision = _build_prompt_choice(
            poll, request_id, can_cancel, source_label, resolve_instance, resolve_prompt, resolve_card
        )
        if prompt_decision is not None:
            return prompt_decision
        zone_decision = _build_zone_choice(poll, request_id, can_cancel, source_label)
        if zone_decision is not None or is_zone_selection_request(poll):
            # Zone-ID requests must never fall through to card-instance resolution.
            return zone_decision
    weights = poll.get("select_n_weights") or []
    if weights and len(weights) != len(ids):
        return None
    options: list[DecisionOption] = []
    for index, raw in enumerate(ids):
        if isinstance(raw, dict):
            oid = int(raw.get("id") or raw.get("instanceId") or raw.get("grpId") or 0)
            grp_id = int(raw.get("grpId") or 0)
        else:
            try:
                oid = int(raw)
            except (TypeError, ValueError):
                continue
            grp_id = 0
        if not oid:
            continue
        card_info = _default_card_resolver(grp_id) if is_search and grp_id else {}
        if not is_search and resolve_card:
            obj = _live_object(oid) if resolve_card is _default_instance_card else None
            state = _live_game_state() if obj is not None else None
            # Only the current request's explicitly public object or our own
            # visible card can enrich an opaque instance-ID selection (#332).
            permitted = resolve_card is not _default_instance_card or (
                obj is not None
                and (
                    getattr(obj, "visibility", None) == "Visibility_Public"
                    or getattr(obj, "owner_seat_id", None) == getattr(state, "local_seat_id", -1)
                )
            )
            if permitted:
                card_info = resolve_card(oid) or {}
                grp_id = int(card_info.get("grp_id") or card_info.get("grpId") or grp_id)
        if is_search and isinstance(raw, dict):
            card_info = {**card_info, **raw}
        name = str(card_info.get("name") or "") or (resolve_name(grp_id) if grp_id else "")
        if not name and resolve_instance is not None:
            name = resolve_instance(oid)
        metadata: dict[str, Any] = {"grpId": grp_id}
        # A SelectN choice is usually one of our own hand cards (a loot's
        # discard); the log can trail the bridge by the card just drawn, so an
        # unnamed "Option N" is a transient the typed path waits out.
        metadata["identity_known"] = bool(name) and not is_unknown_card_name(name)
        if not metadata["identity_known"]:
            # An unnamed option still has a home. Recording the zone keeps a
            # hidden-library selection (eedf1ae3 2026-11-09 23:26:45: 85
            # "Option NNN" choices offered right after Etali's Favor resolved)
            # legible in logs and manual hand-offs instead of bare instance
            # IDs the reader cannot place.
            try:
                zone = _default_instance_zone(oid)
            except Exception:
                zone = ""
            if zone:
                metadata["zone"] = zone
        if card_info:
            metadata["card"] = {
                key: card_info[key]
                for key in ("name", "oracle_text", "type_line", "mana_cost", "cmc", "power", "toughness")
                if key in card_info
            }
        if weights:
            metadata["weight"] = int(weights[index])
        options.append(
            DecisionOption(
                option_id=f"sel:{oid}",
                label=name or f"Option {oid}",
                meta=metadata,
            )
        )
    min_select = int(poll.get("select_n_min", 1))
    max_select = int(poll.get("select_n_max", 0 if is_search else 1))
    payload = poll.get("request_payload") or {}
    selection_context = poll.get("select_n_context") or payload.get("context")
    option_context = poll.get("select_n_option_context") or payload.get("optionContext")
    allow_cancel = _normalize_allow_cancel(
        poll.get("allow_cancel")
        or payload.get("allowCancel")
        or (poll.get("decision_context") or {}).get("allow_cancel")
    )
    decline_allowed = (
        not is_search
        and can_cancel
        and allow_cancel == "AllowCancel_Continue"
        and not _is_trigger_stacking_selection(selection_context, option_context)
    )
    if (
        not options
        and not (is_search and min_select == 0)
        and not (not is_search and (min_select == 0 or decline_allowed))
    ):
        return None
    min_weight, max_weight = None, None
    if weights:
        min_weight = int(poll.get("select_n_min_weight", -(2**31)))
        max_weight = int(poll.get("select_n_max_weight", 2**31 - 1))
        if min_weight == -(2**31) and max_weight == 2**31 - 1:
            min_weight, max_weight = min_select, max_select
            min_select, max_select = 0, len(options)
    if decline_allowed:
        options.append(
            DecisionOption(
                option_id=SELECT_N_DECLINE,
                label="Decline (take no selection and continue)",
                meta={"identity_known": True, "choice": "decline"},
            )
        )
    stacking_prompt = ""
    if not is_search and _is_trigger_stacking_selection(selection_context, option_context):
        stacking_prompt = (
            "Choose triggered abilities to put on the stack, following the selection limits. "
            "These are already-triggered abilities, not new spells or optional card plays. "
            "An unresolved option ID does not identify its effect; do not invent its benefits."
        )
    return PendingDecision(
        request_id=request_id,
        request_type="Search" if is_search else "SelectN",
        options=tuple(options),
        min_select=min_select,
        max_select=max_select,
        can_cancel=can_cancel,
        source_label=source_label,
        min_weight=min_weight,
        max_weight=max_weight,
        prompt_text=stacking_prompt,
        selection_context=selection_context or None,
        option_context=option_context or None,
        allow_cancel=allow_cancel,
        is_payment_selection=bool(poll.get("payment_selection")),
    )


def _is_trigger_stacking_selection(selection_context: str | None, option_context: str | None) -> bool:
    """A SelectN over already-triggered abilities awaiting stack order.

    Arena declares this shape itself (scry_transition_341: the follow-up
    selection of revealed card 231 arrives as SelectionContext_TriggeredAbility
    with OptionContext_Stacking). Such menus have their own established
    policy — a dedicated prompt that already tells the model how to treat an
    unresolved option id — so they are governed by it, not by the
    blind-menu default. A TriggeredAbility selection that declares no option
    context at all counts too: its established behaviour is the legacy path,
    and the default must never take over a menu Arena labelled as triggered
    abilities.
    """
    return selection_context == "SelectionContext_TriggeredAbility" and option_context in (
        None,
        "OptionContext_Stacking",
    )


def _select_from_group_specs(poll: dict[str, Any]) -> list[dict[str, Any]]:
    """The per-group constraints of a SelectFromGroups request, or [].

    Reads the Mac adapter's shaped ``select_from_groups`` field first, then
    falls back to the raw payload's ``groups`` (tolerant to the several
    spellings the GRE message and its client wrapper have used).
    """
    shaped = poll.get("select_from_groups")
    if isinstance(shaped, list) and shaped:
        return [spec for spec in shaped if isinstance(spec, dict)]
    payload = poll.get("request_payload") or {}
    raw_groups = payload.get("groups")
    if not isinstance(raw_groups, list):
        return []

    def _int(value: Any) -> int:
        if isinstance(value, dict):  # enum/boxed dump form {"v": n}
            value = value.get("v")
        try:
            return int(value)
        except (TypeError, ValueError):
            return 0

    specs: list[dict[str, Any]] = []
    for raw in raw_groups:
        if not isinstance(raw, dict):
            continue
        ids = raw.get("ids")
        if not isinstance(ids, list):
            ids = raw.get("Ids") or []
        ids = [_int(i) for i in ids if _int(i)]
        spec = {
            "group_id": _int(raw.get("groupId") or raw.get("groupIdx") or raw.get("group_id")),
            "ids": ids,
            "min": _int(raw.get("minSelections") or raw.get("minSelect") or raw.get("min") or 0),
            "max": _int(raw.get("maxSelections") or raw.get("maxSelect") or raw.get("max") or len(ids) or 0),
        }
        specs.append(spec)
    return specs


def _build_select_from_groups(
    poll: dict[str, Any],
    request_id: tuple[int, int],
    can_cancel: bool,
    source_label: str,
    resolve_name: Callable[[int], str],
    resolve_instance: Callable[[int], str] | None = None,
    request_type: str = "SelectFromGroups",
) -> PendingDecision | None:
    """Build the typed decision for a SelectFromGroupsRequest (bug #203).

    Edict-style prompts ("choose a permanent of each type and sacrifice the
    rest") carry one group per type, each with its own min/max selection
    bounds plus overall totals. The option id encodes both: one labelled
    option PER GROUP, ``sfg:<group>:<instance_id>``, so the model sees the
    actual choices and the answer parses back per group mechanically.

    A SearchFromGroupsRequest has the same shape (groups of library ids, a
    per-group ``maxSelect``) with ``minFind``/``maxFind`` as the totals; it
    is built here with ``request_type="SearchFromGroups"`` and submitted
    through ``submit_search_from_groups``.
    """
    specs = _select_from_group_specs(poll)
    if not specs:
        return None
    is_search = request_type == "SearchFromGroups"
    options: list[DecisionOption] = []
    for index, spec in enumerate(specs):
        for instance_id in spec["ids"]:
            # Resolve BEFORE any display fallback: identity_known must reflect
            # what the resolver actually returned, not the synthesized
            # "Permanent <id>" label (which is_unknown_card_name never flags).
            resolved_name = str(resolve_instance(instance_id) or "") if resolve_instance is not None else ""
            name = resolved_name or (f"Card {instance_id}" if is_search else f"Permanent {instance_id}")
            options.append(
                DecisionOption(
                    option_id=f"sfg:{index}:{instance_id}",
                    label=name,
                    meta={
                        "group": index,
                        "group_id": spec["group_id"],
                        "instance_id": instance_id,
                        "group_min": spec["min"],
                        "group_max": spec["max"],
                        "identity_known": bool(resolved_name) and not is_unknown_card_name(resolved_name),
                    },
                )
            )
    if not options:
        return None
    total_min = sum(spec["min"] for spec in specs)
    total_max = sum(spec["max"] for spec in specs if spec["max"] > 0) or len(options)
    payload = poll.get("request_payload") or {}
    if is_search:
        # "up to X": minFind is usually 0 (AllowFailToFind), maxFind the X.
        min_total = int(poll.get("search_min_find") or payload.get("minFind") or 0)
        max_total = int(poll.get("search_max_find") or payload.get("maxFind") or total_max)
    else:
        min_total = int(
            poll.get("select_from_groups_min_total")
            or payload.get("minTotalSelections")
            or payload.get("minTotalSel")
            or total_min
        )
        max_total = int(
            poll.get("select_from_groups_max_total")
            or payload.get("maxTotalSelections")
            or payload.get("maxTotalSel")
            or total_max
        )
    return PendingDecision(
        request_id=request_id,
        request_type=request_type,
        options=tuple(options),
        min_select=min_total,
        max_select=max(max_total, min_total),
        can_cancel=can_cancel,
        source_label=source_label,
    )


def select_from_groups_note(decision: PendingDecision) -> str:
    """The per-group requirement line for the planner prompt (bug #203).

    The generic "choose between min and max" line alone let the model pick a
    single permanent from one group of an edict and leave the other group
    unanswered (match 5834a68d T13).
    """
    groups: dict[int, list[DecisionOption]] = {}
    for option in decision.options:
        groups.setdefault(int(option.meta.get("group", 0)), []).append(option)
    if not groups:
        return ""
    parts = []
    for index in sorted(groups):
        first = groups[index][0]
        lo = int(first.meta.get("group_min", 0))
        hi = int(first.meta.get("group_max", len(groups[index])))
        parts.append(f"group {index + 1} needs {lo}-{hi} of sfg:{index}:*")
    if decision.request_type == "SearchFromGroups":
        return (
            f"LIBRARY SEARCH — find {decision.min_select}-{decision.max_select} card(s) in total: "
            + "; ".join(parts)
            + ". Pick the card(s) to find; an empty answer fails to find (only when nothing offered helps)."
        )
    return (
        "SEPARATE GROUPS — answer EVERY group: "
        + "; ".join(parts)
        + ". Pick the permanent(s) to KEEP in each group; the rest are sacrificed."
    )


def _permanent_keep_rank(card: dict[str, Any]) -> tuple[int, int]:
    """Higher keeps rank first: commander > power > everything else."""
    power = 0
    try:
        power = int(float(str(card.get("power") or 0)))
    except (TypeError, ValueError):
        power = 0
    commander = 1 if card.get("is_commander") or card.get("commander") else 0
    return commander, power


def select_from_groups_safe_default(
    decision: PendingDecision | None, game_state: dict[str, Any] | None
) -> list[str] | None:
    """Deterministic legal answer for a SelectFromGroups request (bug #203).

    Keeps the most valuable permanent per group — creature: commander then
    highest power; land: untapped then most colours; anything else: the first
    named option. Returns [] only when EVERY group's minimum is 0 (an empty
    submit is otherwise illegal — match 5834a68d sent {} four times and Arena
    answered IllegalRequest each time). Returns None when no legal selection
    can be determined.
    """
    if decision is None or not game_state:
        return None
    if decision.request_type == "SearchFromGroups":
        return search_from_groups_safe_default(decision, game_state)
    if decision.request_type != "SelectFromGroups":
        return None
    groups: dict[int, list[DecisionOption]] = {}
    for option in decision.options:
        groups.setdefault(int(option.meta.get("group", 0)), []).append(option)
    if not groups:
        return None

    board: dict[int, dict[str, Any]] = {}
    for zone in ("battlefield", "command"):
        for card in game_state.get(zone) or []:
            if isinstance(card, dict) and card.get("instance_id"):
                board[int(card["instance_id"])] = card

    chosen: list[str] = []
    for index in sorted(groups):
        options = groups[index]
        lo = int(options[0].meta.get("group_min", 0))
        if lo <= 0:
            continue  # nothing required from this group
        keep_n = max(lo, 1)

        def rank(option: DecisionOption) -> tuple[int, int, int]:
            card = board.get(int(option.meta.get("instance_id") or 0)) or {}
            type_line = str(card.get("type_line") or "").lower()
            if "land" in type_line or "land" in option.label.lower():
                # Untapped first (smaller key), then the wider colour spread.
                tapped = 1 if card.get("tapped") else 0
                return (tapped, -len(_land_card_colors(card)), 0)
            cmd, power = _permanent_keep_rank(card)
            return (1, -cmd, -power)

        ranked = sorted(options, key=rank)
        picked = [option.option_id for option in ranked[:keep_n]]
        chosen.extend(picked)

    if not chosen:
        # Nothing is required anywhere: an empty answer is legal only when the
        # overall minimum is 0 too.
        return [] if decision.min_select <= 0 else None
    if not decision.selection_is_valid(chosen):
        return None
    return chosen


def search_from_groups_safe_default(
    decision: PendingDecision | None, game_state: dict[str, Any] | None
) -> list[str] | None:
    """Deterministic answer for a SearchFromGroups request: find something.

    A search is "up to N", so the empty answer is always legal — and always
    wrong when the offer holds a card we can use (Fblthp, 2026-10-21: the
    offer was six basics; failing to find threw away two land drops). Finds up
    to the request's maximum, one card per group where the groups allow it:
    the land whose colour our hand asks for most and our lands supply least,
    else the first named card.
    """
    if decision is None or decision.request_type != "SearchFromGroups" or not game_state:
        return None
    groups: dict[int, list[DecisionOption]] = {}
    for option in decision.options:
        groups.setdefault(int(option.meta.get("group", 0)), []).append(option)
    if not groups:
        return None
    cards: dict[int, dict[str, Any]] = {}
    for zone in ("library_visible", "library_top_revealed", "hand", "battlefield", "graveyard", "exile"):
        for card in game_state.get(zone) or []:
            if isinstance(card, dict) and card.get("instance_id"):
                cards.setdefault(int(card["instance_id"]), card)

    # Colour pressure: pips our hand wants minus the colours our lands make.
    local_seat = game_state.get("local_seat_id")
    pips: dict[str, int] = {}
    for card in game_state.get("hand") or []:
        if isinstance(card, dict):
            for symbol in re.findall(r"\{([WUBRG])\}", str(card.get("mana_cost") or "")):
                pips[symbol] = pips.get(symbol, 0) + 1
    supply: dict[str, int] = {}
    for card in game_state.get("battlefield") or []:
        if not isinstance(card, dict) or "land" not in str(card.get("type_line") or "").lower():
            continue
        if local_seat is not None and card.get("controller_seat_id") not in (None, local_seat):
            continue
        for colour in _land_card_colors(card):
            supply[colour] = supply.get(colour, 0) + 1

    def rank(option: DecisionOption) -> tuple[int, int, int]:
        card = cards.get(int(option.meta.get("instance_id") or 0)) or {}
        known = 0 if option.meta.get("identity_known") else 1
        colours = _land_card_colors(card) if card else set()
        if not colours:
            return (known, 0, 1)
        need = max((pips.get(colour, 0) - supply.get(colour, 0)) for colour in colours)
        return (known, -need, 0)

    remaining = max(0, int(decision.max_select))
    chosen: list[str] = []
    for index in sorted(groups):
        if remaining <= 0:
            break
        options = groups[index]
        take = min(remaining, max(1, int(options[0].meta.get("group_max", 1)) or 1))
        picked = [option.option_id for option in sorted(options, key=rank)[:take]]
        chosen.extend(picked)
        remaining -= len(picked)
    if chosen and decision.selection_is_valid(chosen):
        return chosen
    return [] if decision.selection_is_valid([]) else None


def _prompt_card_instance(poll: dict[str, Any]) -> int:
    """The ``CardId`` prompt parameter of the request (the card asking), or 0."""
    payload = poll.get("request_payload") or {}
    prompt = payload.get("prompt") if isinstance(payload, dict) else None
    parameters = prompt.get("parameters") if isinstance(prompt, dict) else None
    for parameter in parameters or []:
        if isinstance(parameter, dict) and str(parameter.get("parameterName") or "") == "CardId":
            try:
                return int(parameter.get("numberValue") or parameter.get("value") or 0)
            except (TypeError, ValueError):
                return 0
    return 0


def _build_card_name_choice(
    poll: dict[str, Any],
    request_id: tuple[int, int],
    can_cancel: bool,
    source_label: str,
    resolve_instance: Callable[[int], str] | None,
    resolve_card: Callable[[int], dict[str, Any]] | None,
) -> PendingDecision | None:
    """Name known cards using TitleIds, never game ids; preserve explicit subsets."""
    from arenamcp.card_name_choice import card_title_id, card_title_name, is_card_name_list, is_card_title_id
    from arenamcp.color_choice import enum_short

    context = getattr(_live_game_state(), "decision_context", None) or {}
    same_request = list(context.get("request_id") or []) == list(request_id) and any(request_id)
    context = context if same_request else {}
    payload = poll.get("request_payload") or {}
    list_type = poll.get("select_n_list_type") or payload.get("listType") or context.get("list_type")
    static_list = poll.get("select_n_static_list") or payload.get("staticList") or context.get("static_list")
    if not is_card_name_list(list_type, static_list):
        return None
    candidates = (
        poll.get("select_n_unfiltered_ids")
        or payload.get("unfilteredIds")
        or context.get("unfiltered_ids")
        or []
    )
    resolve = resolve_card or _default_instance_card
    options: dict[int, DecisionOption] = {}
    restricted = enum_short(list_type) == "StaticSubset"
    allowed = poll.get("select_n_ids") or payload.get("ids") or context.get("option_ids") or []
    if restricted:
        for raw in allowed:
            try:
                title_id = int(raw)
            except (TypeError, ValueError):
                continue
            name = card_title_name(title_id)
            if name:
                options[title_id] = DecisionOption(
                    option_id=f"sel:{title_id}",
                    label=name,
                    meta={"choice": "card_name", "title_id": title_id, "identity_known": True},
                )
    known_cards = []
    for raw in candidates:
        try:
            instance_id = int(raw)
            card = resolve(instance_id) or {}
        except (TypeError, ValueError):
            continue
        if not card.get("name") and resolve_instance:
            card = {**card, "name": resolve_instance(instance_id)}
        known_cards.append(card)
    if not restricted:
        # "Any card name" is not limited to the currently revealed hand.
        # Public board/graveyard cards remain candidates (e.g. an opposing Ugin).
        live = _live_game_state()
        snapshot = live.get_published_snapshot() if hasattr(live, "get_published_snapshot") else {}
        local = snapshot.get("local_seat_id", getattr(live, "local_seat_id", None))
        zones = snapshot.get("zones") or snapshot
        for zone in ("battlefield", "graveyard", "exile", "command", "revealed_cards"):
            cards = snapshot.get(zone) if zone == "revealed_cards" else zones.get(zone)
            for card in cards or []:
                if not isinstance(card, dict) or card.get("is_face_down") or card.get("is_facedown"):
                    continue
                owner = card.get("owner_seat_id", card.get("controller_seat_id"))
                if local is not None and owner == local:
                    continue
                known_cards.append(card)
    for card in known_cards:
        try:
            grp_id = int(card.get("grp_id") or card.get("grpId") or 0)
        except (TypeError, ValueError):
            continue
        title_id = card_title_id(grp_id) if grp_id else 0
        name = str(card.get("name") or "") or (card_title_name(title_id) if title_id else "")
        if not title_id or not is_card_title_id(title_id) or not name or is_unknown_card_name(name):
            continue
        if restricted and title_id not in options:
            continue
        options.setdefault(
            title_id,
            DecisionOption(
                option_id=f"sel:{title_id}",
                label=name,
                meta={
                    "choice": "card_name",
                    "title_id": title_id,
                    "grpId": grp_id,
                    "identity_known": True,
                    "card": card,
                },
            ),
        )
    if not options:
        return None
    asking = next(iter(_prompt_card_ids(poll) or context.get("prompt_card_ids") or []), 0)
    source = (resolve(asking) or {}) if asking else {}
    if asking:
        source_label = (
            str(source.get("name") or "")
            or (resolve_instance(asking) if resolve_instance else "")
            or source_label
        )
    source_rules = str(source.get("oracle_text") or "")
    if not source_rules and source.get("grp_id"):
        source_rules = str((_default_card_resolver(int(source["grp_id"])) or {}).get("oracle_text") or "")
    return PendingDecision(
        request_id=request_id,
        request_type="SelectN",
        options=tuple(options.values()),
        min_select=int(poll.get("select_n_min", context.get("min", 1))),
        max_select=max(1, int(poll.get("select_n_max", context.get("max", 1)))),
        can_cancel=can_cancel,
        source_label=source_label,
        source_instance_id=asking,
        source_oracle_text=source_rules,
    )


def _build_basic_land_choice(
    poll: dict[str, Any],
    request_id: tuple[int, int],
    can_cancel: bool,
    source_label: str,
    resolve_instance: Callable[[int], str] | None,
) -> PendingDecision | None:
    from arenamcp.basic_land_choice import basic_land_ids, basic_land_options

    ids = basic_land_ids(poll)
    if ids is None:
        return None
    if not source_label and resolve_instance is not None:
        asking = next(iter(_prompt_card_ids(poll)), 0) or _prompt_card_instance(poll)
        if asking:
            source_label = resolve_instance(asking)
    return PendingDecision(
        request_id=request_id,
        request_type="SelectN",
        options=tuple(
            DecisionOption(
                f"sel:{option['id']}",
                f"{option['name']} ({option['color'].lower()} mana)",
                meta={"choice": "basic_land_type", "identity_known": True, **option},
            )
            for option in basic_land_options(ids)
        ),
        min_select=int(poll.get("select_n_min", 1)),
        max_select=int(poll.get("select_n_max", 1)),
        can_cancel=can_cancel,
        source_label=source_label,
        prompt_text="Choose a basic land type.",
    )


def _build_color_choice(
    poll: dict[str, Any],
    request_id: tuple[int, int],
    can_cancel: bool,
    source_label: str,
    resolve_instance: Callable[[int], str] | None,
) -> PendingDecision | None:
    """A "choose a color" SelectN: options are the colour ids, not card ids.

    Arena sends no ids for the static colour list (Room of Refuge, live
    2026-10-07 18:39), so the generic builder saw nothing to offer and the
    autopilot fell back to stale priority actions. See color_choice.py.
    """
    from arenamcp.color_choice import CARD_COLORS, COLOR_LETTERS, color_selection_ids

    is_color = bool(poll.get("select_n_is_card_color") or poll.get("select_n_is_mana_color")) or None
    color_ids = color_selection_ids(
        list_type=poll.get("select_n_list_type"),
        static_list=poll.get("select_n_static_list"),
        context=poll.get("select_n_context"),
        ids=poll.get("select_n_ids") or [],
        is_color=is_color,
    )
    if color_ids is None:
        return None
    options = tuple(
        DecisionOption(
            option_id=f"sel:{color_id}",
            label=CARD_COLORS[color_id],
            meta={
                "choice": "color",
                "color": COLOR_LETTERS.get(CARD_COLORS[color_id], "C"),
                "color_id": color_id,
            },
        )
        for color_id in color_ids
    )
    if not source_label and resolve_instance is not None:
        asking = _prompt_card_instance(poll)
        if asking:
            source_label = resolve_instance(asking)
    return PendingDecision(
        request_id=request_id,
        request_type="SelectN",
        options=options,
        min_select=int(poll.get("select_n_min", 1)),
        max_select=max(1, int(poll.get("select_n_max", 1))),
        can_cancel=can_cancel,
        source_label=source_label,
    )


def _build_subtype_choice(
    poll: dict[str, Any],
    request_id: tuple[int, int],
    can_cancel: bool,
    source_label: str,
    resolve_instance: Callable[[int], str] | None,
) -> PendingDecision | None:
    """A "choose a creature type" SelectN: options are SubType enum values, not cards.

    Ledger #186 (match 4d934402, 2026-10-19 16:08:22): Herald's Horn's 353
    subtype ids reached the model as "Option 1" ... "Option 133" (the bridge
    snapshot stopped at 100); it meant Rabbit (232) and named Angel (1). The
    ids are labelled from the card database (``creature_type_choice``); when
    the bridge's list was cut short, the log's SelectNReq for the same request
    supplies the rest. The card asking is the prompt's CardId.
    """
    from arenamcp.creature_type_choice import subtype_names, subtype_selection_ids

    ids = subtype_selection_ids(
        list_type=poll.get("select_n_list_type"),
        static_list=poll.get("select_n_static_list"),
        ids=poll.get("select_n_ids") or [],
    )
    if ids is None:
        return None
    context = getattr(_live_game_state(), "decision_context", None) or {}
    same_request = list(context.get("request_id") or []) == list(request_id) and any(request_id)
    if poll.get("select_n_ids_truncated") and same_request:
        logged = subtype_selection_ids(
            list_type=context.get("list_type"),
            static_list=context.get("static_list"),
            ids=context.get("option_ids") or [],
        )
        if logged and set(ids) <= set(logged):
            ids = logged
    names = subtype_names()
    options = tuple(
        DecisionOption(
            option_id=f"sel:{subtype}",
            label=names.get(subtype) or f"Creature type #{subtype}",
            # Never a card: no later poll names it better (autopilot's identity wait is for cards).
            meta={"choice": "creature_type", "subtype_id": subtype, "identity_known": True},
        )
        for subtype in ids
    )
    if not options:
        return None
    if not source_label and resolve_instance is not None:
        asking = next(iter(_prompt_card_ids(poll)), 0) or _prompt_card_instance(poll)
        if not asking and same_request:
            asking = next(iter(context.get("prompt_card_ids") or []), 0)
        if asking:
            source_label = resolve_instance(asking)
    return PendingDecision(
        request_id=request_id,
        request_type="SelectN",
        options=options,
        min_select=int(poll.get("select_n_min", 1)),
        max_select=max(1, int(poll.get("select_n_max", 1))),
        can_cancel=can_cancel,
        source_label=source_label,
    )


def _build_prompt_choice(
    poll: dict[str, Any],
    request_id: tuple[int, int],
    can_cancel: bool,
    source_label: str,
    resolve_instance: Callable[[int], str] | None,
    resolve_prompt: Callable[[int], str] | None,
    resolve_card: Callable[[int], dict[str, Any]] | None,
) -> PendingDecision | None:
    """A SelectN over an effect's alternatives, labeled by Arena's prompt text.

    The ids are positions in the request's prompt parameters, not cards (see
    prompt_choice_ids). Pairing comes from the bridge's reflected request,
    else from the log's SelectNReq for the same ids.
    """
    payload = poll.get("request_payload") if isinstance(poll.get("request_payload"), dict) else {}
    id_type = poll.get("select_n_id_type") or payload.get("idType")
    try:
        ids = [int(raw) for raw in poll.get("select_n_ids") or []]
    except (TypeError, ValueError):
        return None
    log_choices = _log_prompt_choices(ids)
    if not ids or not (_is_prompt_index_type(id_type) if id_type else log_choices):
        return None
    prompt_ids = prompt_choice_ids(payload) or prompt_choice_ids(poll)
    if not prompt_ids:
        prompt_ids = {oid: int(choice.get("prompt_id") or 0) for oid, choice in log_choices.items()}
    log_context = (getattr(_live_game_state(), "decision_context", None) or {}) if log_choices else {}
    source_id = int(
        poll.get("source_instance_id")
        or payload.get("sourceId")
        or log_context.get("prompt_source_id")
        or next(iter(_prompt_card_ids(poll)), 0)
        or 0
    )
    if not source_label and source_id:
        source_label = (resolve_instance(source_id) if resolve_instance else "") or str(
            ((resolve_card or _default_instance_card)(source_id) or {}).get("name") or ""
        )
    source_label = source_label or str(log_context.get("source_card") or "")
    options = []
    for position, oid in enumerate(ids, 1):
        pid = prompt_ids.get(oid, 0)
        text = (resolve_prompt(pid) if resolve_prompt and pid else "") or str(
            (log_choices.get(oid) or {}).get("text") or ""
        )
        label = text or (
            f"Unlabeled choice {position} of {len(ids)} (prompt {pid})" if pid else f"Option {oid}"
        )
        meta = {"choice": "prompt", "promptId": pid, "sourceId": source_id, "identity_known": bool(text)}
        options.append(DecisionOption(option_id=f"sel:{oid}", label=label, meta=meta))
    return PendingDecision(
        request_id=request_id,
        request_type="SelectN",
        options=tuple(options),
        min_select=int(poll.get("select_n_min", 1)),
        max_select=max(1, int(poll.get("select_n_max", 1))),
        can_cancel=can_cancel,
        source_label=source_label,
    )


def _build_zone_choice(
    poll: dict[str, Any],
    request_id: tuple[int, int],
    can_cancel: bool,
    source_label: str,
) -> PendingDecision | None:
    """A SelectN whose IDs are GRE zone instance IDs (e.g. Finale of Devastation: Library/Graveyard).

    IDs come from Arena's ZoneInfo table (game_state.zones), never card objects.
    Each known zone becomes a decidable option ("Your Library", "Your Graveyard");
    an unresolved zone ID stays blind (no ``choice`` tag) so the model never guesses
    between opaque zone numbers.
    """
    if not is_zone_selection_request(poll):
        return None
    try:
        ids = list(dict.fromkeys(oid for raw in poll.get("select_n_ids") or [] if (oid := int(raw)) > 0))
    except (TypeError, ValueError):
        return None
    if not ids:
        return None
    payload = poll.get("request_payload") if isinstance(poll.get("request_payload"), dict) else {}
    poll_ctx = poll.get("decision_context") if isinstance(poll.get("decision_context"), dict) else {}
    state = _live_game_state()
    state_ctx = getattr(state, "decision_context", None) if state is not None else None
    state_ctx = state_ctx if isinstance(state_ctx, dict) else {}
    raw_ctx_rid = state_ctx.get("request_id")
    same_request = bool(
        any(request_id)
        and isinstance(raw_ctx_rid, (list, tuple))
        and len(raw_ctx_rid) == 2
        and tuple(int(v or 0) for v in raw_ctx_rid) == request_id
    )
    zones = getattr(state, "zones", None) if state is not None else None
    local_seat = getattr(state, "local_seat_id", None) if state is not None else None
    log_choices = _log_zone_choices(ids, poll_ctx, request_id)

    source_id = int(
        poll.get("source_instance_id")
        or payload.get("sourceId")
        or next(iter(_prompt_card_ids(poll)), 0)
        or poll_ctx.get("prompt_source_id")
        or poll_ctx.get("source_id")
        or (same_request and (state_ctx.get("prompt_source_id") or state_ctx.get("source_id")))
        or 0
    )

    options: list[DecisionOption] = []
    for oid in ids:
        zone_type_str = ""
        owner_seat_id: int | None = None
        label = ""
        zone = zones.get(oid) if isinstance(zones, dict) else None
        if zone is not None:
            zone_type = getattr(zone, "zone_type", None)
            zone_type_str = str(getattr(zone_type, "name", "") or _enum_text(zone_type))
            owner_seat_id = getattr(zone, "owner_seat_id", None)
            label = format_zone_label(zone_type, owner_seat_id, local_seat)
        if not label and oid in log_choices:
            entry = log_choices[oid]
            zone_type_str = str(entry.get("zone_type") or zone_type_str)
            owner_seat_id = entry.get("owner_seat_id", owner_seat_id)
            label = str(entry.get("label") or "") or format_zone_label(
                zone_type_str, owner_seat_id, local_seat
            )
        if label:
            meta: dict[str, Any] = {
                "choice": "zone",
                "zoneId": oid,
                "zoneType": zone_type_str,
                "ownerSeatId": owner_seat_id,
                "sourceId": source_id,
                "identity_known": True,
            }
        else:
            label = f"Zone #{oid}"
            meta = {"zoneId": oid, "sourceId": source_id, "identity_known": False}
        options.append(DecisionOption(option_id=f"sel:{oid}", label=label, meta=meta))

    selection_context = poll.get("select_n_context") or payload.get("context")
    option_context = poll.get("select_n_option_context") or payload.get("optionContext")
    allow_cancel = _normalize_allow_cancel(
        poll.get("allow_cancel")
        or payload.get("allowCancel")
        or poll_ctx.get("allow_cancel")
        or (state_ctx.get("allow_cancel") if same_request else "")
    )
    if can_cancel and allow_cancel == "AllowCancel_Continue":
        options.append(
            DecisionOption(
                option_id=SELECT_N_DECLINE,
                label="Decline (take no selection and continue)",
                meta={"identity_known": True, "choice": "decline"},
            )
        )
    raw_min = poll.get("select_n_min")
    raw_max = poll.get("select_n_max")
    min_select = int(raw_min) if raw_min is not None else 1
    max_select = max(min_select, int(raw_max) if raw_max is not None else 1)
    return PendingDecision(
        request_id=request_id,
        request_type="SelectN",
        options=tuple(options),
        min_select=min_select,
        max_select=max_select,
        can_cancel=can_cancel,
        source_label=source_label,
        source_instance_id=source_id,
        selection_context=selection_context or None,
        option_context=option_context or None,
        allow_cancel=allow_cancel,
    )


@dataclass(frozen=True)
class _GroupSpec:
    """One GroupSpecification: a destination with its card-count bounds."""

    index: int
    zone: str  # "Library", "Graveyard", "Hand", ... ("" = unrecognized)
    sub_zone: str  # "Top", "Bottom" or ""
    lower: int
    upper: int  # 0 = unbounded


def _bound(spec: dict[str, Any], *keys: str) -> int:
    for key in keys:
        value = spec.get(key)
        if isinstance(value, dict):
            value = value.get("v", 0)
        try:
            number = int(value or 0)
        except (TypeError, ValueError):
            number = 0
        if number:
            return number
    return 0


def _group_specs(raw_specs: Iterable[Any] | None) -> list[_GroupSpec] | None:
    specs: list[_GroupSpec] = []
    for index, spec in enumerate(raw_specs or []):
        if not isinstance(spec, dict):
            return None
        specs.append(
            _GroupSpec(
                index=index,
                zone=_zone_name(spec.get("zoneType") or spec.get("zone")),
                sub_zone=_sub_zone_name(
                    spec.get("subZoneType") or spec.get("subZone") or spec.get("sub_zone")
                ),
                lower=_bound(spec, "lowerBound", "lower_bound"),
                upper=_bound(spec, "upperBound", "upper_bound"),
            )
        )
    return specs


def is_london_group(raw_specs: Iterable[Any] | None, context: Any = "") -> bool:
    """London-mulligan bottoming: [Hand keep, Library/Bottom put-back].

    Only this shape means "chosen cards go to the bottom". Scry
    ([Library/Top, Library/Bottom]) and surveil ([Library/Top, Graveyard])
    must be answered spec by spec — treating any Library spec as the bottom
    slot sent 7 of 7 surveilled cards to the graveyard on 2026-10-06.
    """
    if "LondonMulligan" in _enum_text(context):
        return True
    specs = _group_specs(raw_specs) or []
    return (
        len(specs) == 2
        and any(s.zone == "Hand" for s in specs)
        and any(s.zone == "Library" and s.sub_zone == "Bottom" for s in specs)
    )


def _group_context_name(context: str) -> str:
    text = context.removeprefix("GroupingContext_")
    return text if text in ("Scry", "Surveil") else ""


def _build_group(
    poll: dict[str, Any],
    request_id: tuple[int, int],
    can_cancel: bool,
    source_label: str,
    resolve_instance: Callable[[int], str] | None,
    resolve_card: Callable[[int], dict[str, Any]] | None = None,
) -> PendingDecision | None:
    """GroupRequest — London bottoming, scry/surveil and other split windows.

    London mulligan: each option is a card; CHOSEN options go to the bottom
    group (Library/Bottom), the rest keep (Hand/Top), mirroring MTGA's
    LondonWorkflow. Every other request with two or more destination specs
    becomes one ``grp:<iid>:<dest>`` option per card per destination; the
    planner picks exactly one destination per card and the response answers
    the specs in their own order, as MTGA's Scry/Surveil/GroupWorkflow do.
    Single-spec ordering windows fall back to the legacy safe-default handler.
    """
    payload = poll.get("request_payload") or {}
    raw_ids = poll.get("group_instance_ids") or payload.get("instanceIds") or []
    instance_ids: list[int] = []
    for v in raw_ids:
        try:
            iid = int(v)
        except (TypeError, ValueError):
            continue
        if iid and iid not in instance_ids:
            instance_ids.append(iid)
    if not instance_ids:
        return None

    raw_specs = poll.get("group_specs") or payload.get("groupSpecs") or []
    context = _enum_text(poll.get("group_context") or payload.get("context"))
    if not is_london_group(raw_specs, context):
        return _build_destination_group(
            instance_ids,
            raw_specs,
            context,
            request_id,
            can_cancel,
            source_label,
            resolve_instance,
            resolve_card,
        )

    specs = _group_specs(raw_specs) or []
    bottom_count = max(
        (max(s.lower, s.upper) for s in specs if s.zone == "Library" and s.sub_zone == "Bottom"),
        default=0,
    )
    if bottom_count <= 0 and "LondonMulligan" in context:
        bottom_count = max(0, len(instance_ids) - 7)
    if bottom_count <= 0 or bottom_count > len(instance_ids):
        return None  # unknown shape → legacy safe-default path

    options = []
    for iid in instance_ids:
        name = ""
        if resolve_instance is not None:
            try:
                name = resolve_instance(iid) or ""
            except Exception:
                name = ""
        options.append(
            DecisionOption(
                option_id=f"grp:{iid}",
                label=(f"Bottom {name}" if name else f"Bottom card #{iid}"),
                meta={"instance_id": iid, "london_mulligan": True, "card_name": name},
            )
        )
    return PendingDecision(
        request_id=request_id,
        request_type="Group",
        options=tuple(options),
        min_select=bottom_count,
        max_select=bottom_count,
        can_cancel=can_cancel,
        source_label=source_label or context,
    )


def _group_card(
    iid: int,
    resolve_instance: Callable[[int], str] | None,
    resolve_card: Callable[[int], dict[str, Any]] | None,
) -> dict[str, Any]:
    card: dict[str, Any] = {}
    if resolve_card is not None:
        try:
            card = dict(resolve_card(iid) or {})
        except Exception:
            card = {}
    name = ""
    if resolve_instance is not None:
        try:
            name = resolve_instance(iid) or ""
        except Exception:
            name = ""
    name = name or str(card.get("name") or "")
    known = bool(name) and not is_unknown_card_name(name)
    card["name"] = name if known else ""
    card["display"] = name if known else f"card #{iid}"
    return card


def _destination_slug(spec: _GroupSpec) -> str:
    if spec.zone == "Library":
        return {"Top": "top", "Bottom": "bottom"}.get(spec.sub_zone, "library")
    return spec.zone.lower() + (f"_{spec.sub_zone.lower()}" if spec.sub_zone else "")


def _destination_label(card: dict[str, Any], spec: _GroupSpec, context: str) -> str:
    name = card["display"]
    zone, sub = spec.zone, spec.sub_zone
    if zone == "Library" and sub == "Top":
        # Scry/surveil cards are already on top: leaving them is a real choice.
        text = f"Keep {name} on top of your library" if context else f"Put {name} on top of your library"
    elif zone == "Library" and sub == "Bottom":
        text = f"Put {name} on the bottom of your library"
    elif zone == "Library":
        text = f"Put {name} into your library"
    elif zone == "Graveyard":
        text = f"Put {name} into your graveyard"
    elif zone == "Hand":
        text = f"Put {name} into your hand"
    elif zone == "Exile":
        text = f"Exile {name}"
    elif zone == "Battlefield":
        text = f"Put {name} onto the battlefield"
    else:
        text = f"Put {name} into {zone.lower()}" + (f" ({sub.lower()})" if sub else "")
    facts = " ".join(
        part
        for part in (clean_rules_text(str(card.get("mana_cost") or "")), str(card.get("type_line") or ""))
        if part
    )
    return f"{text} ({facts})" if facts else text


def _build_destination_group(
    instance_ids: list[int],
    raw_specs: Iterable[Any],
    context: str,
    request_id: tuple[int, int],
    can_cancel: bool,
    source_label: str,
    resolve_instance: Callable[[int], str] | None,
    resolve_card: Callable[[int], dict[str, Any]] | None,
) -> PendingDecision | None:
    specs = _group_specs(raw_specs)
    if not specs or len(specs) < 2 or any(not spec.zone for spec in specs):
        return None  # ordering window or unreadable specs → legacy path
    count = len(instance_ids)
    if sum(s.lower for s in specs) > count or (
        all(s.upper for s in specs) and sum(s.upper for s in specs) < count
    ):
        return None
    slugs: list[str] = []
    for spec in specs:
        slug = _destination_slug(spec)
        slugs.append(slug if slug not in slugs else f"{slug}{spec.index}")
    kind = _group_context_name(context)
    cards = {iid: _group_card(iid, resolve_instance, resolve_card) for iid in instance_ids}
    options = []
    # Destination-major: the first N options send every card to the first
    # spec (Library/Top for scry/surveil, i.e. "change nothing"), so a
    # take-the-first-N fallback is always a complete, harmless answer.
    for spec in specs:
        for iid in instance_ids:
            card = cards[iid]
            options.append(
                DecisionOption(
                    option_id=f"grp:{iid}:{slugs[spec.index]}",
                    label=_destination_label(card, spec, kind),
                    meta={
                        "instance_id": iid,
                        "spec_index": spec.index,
                        "zone": spec.zone,
                        "sub_zone": spec.sub_zone,
                        "lower": spec.lower,
                        "upper": spec.upper,
                        "card_name": card["name"],
                        "card_grp_id": int(card.get("grp_id") or 0),
                        "type_line": str(card.get("type_line") or ""),
                        "mana_cost": str(card.get("mana_cost") or ""),
                        "cmc": card.get("cmc"),
                    },
                )
            )
    origin = source_label if source_label and not source_label.startswith("{") else ""
    title = f"{kind} {count}" if kind else "Split cards"
    if origin and origin not in (context, kind):
        title += f" from {origin}"
    rule = "choose exactly one destination for each card"
    if count > 1 and any(s.zone == "Library" and s.sub_zone == "Top" for s in specs):
        rule += "; cards kept on top are stacked in the order listed (first = top)"
    return PendingDecision(
        request_id=request_id,
        request_type="Group",
        options=tuple(options),
        min_select=count,
        max_select=count,
        can_cancel=can_cancel,
        source_label=f"{title} — {rule}",
    )


def destination_groups(decision: PendingDecision, chosen: list[str]) -> list[dict[str, Any]] | None:
    """The GroupResp groups for a destination choice, or None if incomplete.

    Every card must get exactly one destination and every spec's bounds must
    hold. Groups come back in spec order with the spec's own zone/subZone —
    Arena reads them positionally (2026-10-06: a Library/Bottom group in the
    second slot of a surveil was read as the Graveyard slot).
    """
    picked = [decision.find(option_id) for option_id in chosen]
    if not picked or any(o is None or "spec_index" not in o.meta for o in picked):
        return None
    specs = {o.meta["spec_index"]: o.meta for o in decision.options if "spec_index" in o.meta}
    cards = {o.meta["instance_id"] for o in decision.options if "spec_index" in o.meta}
    ids = [o.meta["instance_id"] for o in picked]
    if len(ids) != len(set(ids)) or set(ids) != cards:
        return None
    members: dict[int, list[int]] = {index: [] for index in specs}
    for option in picked:
        members[option.meta["spec_index"]].append(option.meta["instance_id"])
    groups = []
    for index in sorted(specs):
        spec = specs[index]
        size = len(members[index])
        if size < int(spec.get("lower") or 0) or (spec.get("upper") and size > int(spec["upper"])):
            return None
        groups.append({"ids": members[index], "zone": spec["zone"], "sub_zone": spec.get("sub_zone") or None})
    return groups


def _card_mana_value(card: dict[str, Any]) -> float | None:
    value = card.get("cmc")
    if value in (None, ""):
        cost = str(card.get("mana_cost") or "")
        if not cost:
            return None
        value = 0
        for symbol in re.findall(r"\{([^}]*)\}", cost):
            if symbol.isdigit():
                value += int(symbol)
            elif symbol.upper() not in ("X", "Y", "Z"):
                value += 1
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _is_land_card(card: dict[str, Any]) -> bool:
    front = str(card.get("type_line") or "").split("//")[0]
    return "Land" in front or "Land" in (card.get("card_types") or [])


def _mana_profile(game_state: dict[str, Any] | None) -> tuple[int, int] | None:
    """(lands in play + in hand, biggest nonland mana value in hand)."""
    if not isinstance(game_state, dict) or "battlefield" not in game_state or "hand" not in game_state:
        return None
    seat = game_state.get("local_seat_id") or next(
        (p.get("seat_id") for p in game_state.get("players") or [] if p.get("is_local")), None
    )
    in_play = sum(
        1
        for card in game_state.get("battlefield") or []
        if isinstance(card, dict)
        and _is_land_card(card)
        and (seat is None or (card.get("controller_seat_id") or card.get("owner_seat_id")) == seat)
    )
    hand = [card for card in game_state.get("hand") or [] if isinstance(card, dict)]
    in_hand = sum(1 for card in hand if _is_land_card(card))
    biggest = max(
        (_card_mana_value(card) or 0 for card in hand if not _is_land_card(card)),
        default=0,
    )
    return in_play + in_hand, int(biggest)


def _worth_keeping(meta: dict[str, Any], profile: tuple[int, int] | None) -> bool:
    if profile is None or not meta.get("type_line"):
        return True  # unknown card or board: leaving it on top changes nothing
    lands, biggest = profile
    if _is_land_card(meta):
        return lands < max(4, min(6, biggest))
    mana_value = _card_mana_value(meta)
    return mana_value is None or mana_value <= lands + 1


_BASIC_TYPE_COLORS = {"plains": "W", "island": "U", "swamp": "B", "mountain": "R", "forest": "G"}


def _land_card_colors(card: dict[str, Any]) -> set[str]:
    """Colours a land makes, from its basic land types (good enough for the flood guard)."""
    text = str(card.get("type_line") or "").lower()
    return {color for word, color in _BASIC_TYPE_COLORS.items() if word in text}


def land_flood_group_choice(
    decision: PendingDecision | None, game_state: dict[str, Any] | None
) -> tuple[list[str], str]:
    """Scry/surveil of nothing but lands the board no longer needs: bin them, no model call.

    2026-10-09 08:04 (sealed FRA): fourteen lands in play, a Mountain in hand,
    the surveilled card a Mountain — the model kept it on top "to guarantee a
    land draw". Returns ([], "") whenever anything argues for keeping a card:
    a non-land in the group, an unknown card or board, a land still wanted by
    :func:`_worth_keeping`, or a land adding a colour the hand needs and no
    land of ours makes. The choice itself comes from :func:`default_group_choice`.
    """
    if decision is None or decision.request_type != "Group" or not game_state:
        return [], ""
    cards: dict[int, dict[str, Any]] = {}
    for option in decision.options:
        if "spec_index" not in option.meta or not option.meta.get("type_line"):
            return [], ""
        cards[option.meta["instance_id"]] = option.meta
    if not cards or not all(_is_land_card(meta) for meta in cards.values()):
        return [], ""
    profile = _mana_profile(game_state)
    if profile is None or any(_worth_keeping(meta, profile) for meta in cards.values()):
        return [], ""
    seat = game_state.get("local_seat_id")
    ours = [
        card
        for card in game_state.get("battlefield") or []
        if isinstance(card, dict)
        and _is_land_card(card)
        and (seat is None or (card.get("controller_seat_id") or card.get("owner_seat_id")) == seat)
    ]
    have = set().union(*(_land_card_colors(card) for card in ours)) if ours else set()
    needed = {
        symbol.upper()
        for card in game_state.get("hand") or []
        if isinstance(card, dict) and not _is_land_card(card)
        for symbol in re.findall(r"[WUBRG]", str(card.get("mana_cost") or ""))
    }
    if any(_land_card_colors(meta) & (needed - have) for meta in cards.values()):
        return [], ""
    choice = default_group_choice(decision, game_state)
    tops = {
        option.option_id
        for option in decision.options
        if option.meta.get("zone") == "Library" and option.meta.get("sub_zone") == "Top"
    }
    if not choice or any(option_id in tops for option_id in choice):
        return [], ""
    lands, biggest = profile
    names = ", ".join(str(meta.get("card_name") or "a land") for meta in cards.values())
    reason = (
        f"{names} off the top: {lands} lands in play or hand already"
        + (f" against a biggest spell costing {biggest}" if biggest else "")
        + ", and no colour in it that the hand needs."
    )
    return choice, reason


def default_group_choice(
    decision: PendingDecision | None, game_state: dict[str, Any] | None = None
) -> list[str]:
    """Safe scry/surveil answer when the planner gives no usable choice.

    Lands the hand still needs and spells castable within about a turn stay
    on top; excess lands and spells far above the mana in reach go to the
    other destination (graveyard for surveil, bottom for scry). Unknown cards
    and an unknown board leave everything on top — the same as not
    surveilling. Returns [] for London/ordering decisions.
    """
    if decision is None or decision.request_type != "Group":
        return []
    by_card: dict[int, dict[int, DecisionOption]] = {}
    for option in decision.options:
        if "spec_index" not in option.meta:
            return []
        by_card.setdefault(option.meta["instance_id"], {})[option.meta["spec_index"]] = option
    if not by_card:
        return []
    spec_meta = {o.meta["spec_index"]: o.meta for o in decision.options}
    order = sorted(spec_meta)
    keep_index = next(
        (i for i in order if spec_meta[i]["zone"] == "Library" and spec_meta[i]["sub_zone"] == "Top"),
        order[0],
    )
    away_index = next((i for i in order if i != keep_index), keep_index)
    profile = _mana_profile(game_state)
    keep, away = [], []
    for destinations in by_card.values():
        meta = destinations[keep_index].meta
        if _worth_keeping(meta, profile):
            keep.append(destinations[keep_index].option_id)
        else:
            away.append(destinations[away_index].option_id)
    for choice in (keep + away, [d[keep_index].option_id for d in by_card.values()]):
        if decision.selection_is_valid(choice):
            return choice
    if len(by_card) <= 6:
        for combo in itertools.product(order, repeat=len(by_card)):
            choice = [d[i].option_id for d, i in zip(by_card.values(), combo, strict=True)]
            if decision.selection_is_valid(choice):
                return choice
    return []


_LEAD_VERBS = {
    "cast": "ActionType_Cast",
    "casting": "ActionType_Cast",
    "play": "ActionType_Play",
    "playing": "ActionType_Play",
    "activate": "ActionType_Activate",
    "activating": "ActionType_Activate",
    "cycle": "ActionType_Activate",
    "cycling": "ActionType_Activate",
    "landcycle": "ActionType_Activate",
    "landcycling": "ActionType_Activate",
    "channel": "ActionType_Activate",
    "channeling": "ActionType_Activate",
}

# Words allowed between the lead verb and the card it names ("Playing the
# second Mountain"). Any other word there ("Cast the creature first", "Cast it")
# means the verb's object is not a card name, and the pick stands.
_LEAD_OBJECT_FILLERS = frozenset(
    {
        "the", "a", "an", "our", "my", "your", "this", "that", "another", "other",
        "first", "second", "third", "fourth", "fifth", "last", "remaining", "spare", "extra", "free",
        "untapped",
    }
)  # fmt: skip
# Name words too common in reasoning prose to identify a card on their own.
_GENERIC_NAME_WORDS = frozenset(
    {
        "the", "of", "and", "with", "from", "into", "upon", "onto", "your", "their", "this", "that",
        "them", "then", "than", "when", "what", "each", "every", "more", "less", "first", "last",
        "card", "cards", "spell", "spells", "creature", "creatures", "land", "lands", "token", "tokens",
        "mana", "turn", "turns", "damage", "attack", "attacker", "attackers", "blocker", "blockers",
        "burn", "removal", "life", "draw", "haste", "flying",
    }
)  # fmt: skip
_NAME_TOKEN = re.compile(r"[a-z0-9]+(?:['’][a-z]+)?")


def reasoning_choice_conflict(
    decision: PendingDecision,
    chosen: list[str],
    reasoning: str,
    resolve_name: Callable[[int], str] = _default_name_resolver,
) -> list[str]:
    """Options the reasoning's lead clause describes when the chosen id is another card.

    2026-10-06 G1 T8: "Cycling Undulating Witness for {2} digs for a land
    drop…; Tam's Resistance has no creature to buff." arrived with idx:1 —
    Cast Tam's Resistance — and that is what was submitted. Deliberately
    narrow: only a single ActionsAvailable pick, only when the reasoning
    opens with an action verb (cast/play/activate/cycle…) whose direct object
    is another card, only when the lead never mentions the chosen card, and
    only options of that verb's action type. Returns [] whenever the intent
    is unclear.

    2026-10-19 (Mono-Red Burn): four correct picks were replaced because the
    chosen card counted as named only by its full name. "Cast Slickshot first
    so the following Burst Lightning pumps it" (Slickshot Show-Off chosen),
    "Cast the creature first so remaining mana can still fire Impractical
    Joke" (Hired Claw chosen) and "Cast the hasty Effigy first so it can
    attack … alongside a follow-up Lightning Strike" (Fleeting Effigy chosen)
    each submitted the burn spell the sentence sequences AFTER the pick. A
    distinctive word of the chosen card's name now counts as naming it, and
    the overriding card must be the verb's direct object, not merely the
    first card the clause mentions.
    """
    if decision.request_type != "ActionsAvailable" or len(chosen) != 1:
        return []
    picked = decision.find(chosen[0])
    if picked is None or not picked.meta.get("grpId"):
        return []
    lead = re.split(r"[.;!?](?:\s|$)|\s[—–]\s", (reasoning or "").strip(), maxsplit=1)[0]
    verb = re.match(r"\s*(?:i(?:'ll| will| plan to)\s+)?([a-z]+)\b", lead, re.I)
    action_type = _LEAD_VERBS.get(verb.group(1).lower()) if verb else None
    if not action_type:
        return []
    lead_lower = lead.lower()

    card_names: dict[int, str] = {}
    for option in decision.options:
        grp_id = int(option.meta.get("grpId") or 0)
        if grp_id and grp_id not in card_names:
            try:
                card_names[grp_id] = (resolve_name(grp_id) or "").strip().lower()
            except Exception:
                card_names[grp_id] = ""
    # A name word identifies its card only when no other card on the menu
    # shares it ("lightning" in Burst Lightning and Lightning Strike).
    token_cards: dict[str, set[int]] = {}
    for grp_id, full in card_names.items():
        for token in _NAME_TOKEN.findall(full):
            token_cards.setdefault(token, set()).add(grp_id)

    def names(grp_id: int) -> list[str]:
        full = card_names.get(grp_id, "")
        short = full.split(",")[0].strip()
        return [n for n in dict.fromkeys((full, short)) if len(n) >= 4]

    def distinctive(grp_id: int) -> list[str]:
        return [
            token
            for token in dict.fromkeys(_NAME_TOKEN.findall(card_names.get(grp_id, "")))
            if len(token) >= 4 and token not in _GENERIC_NAME_WORDS and token_cards.get(token) == {grp_id}
        ]

    picked_grp = int(picked.meta.get("grpId") or 0)
    if not names(picked_grp):
        return []
    if any(n in lead_lower for n in names(picked_grp)) or any(
        re.search(rf"\b{re.escape(token)}\b", lead_lower) for token in distinctive(picked_grp)
    ):
        return []
    # The verb's direct object: skip determiners and ordinals, then a card name.
    words = lead_lower[verb.end() :].split()
    while words and words[0] in _LEAD_OBJECT_FILLERS:
        words.pop(0)
    obj = " ".join(words)
    head = _NAME_TOKEN.match(obj)
    heads = {head.group(0), re.sub(r"['’]s$", "", head.group(0))} if head else set()
    meant = [
        grp_id
        for grp_id in card_names
        if grp_id != picked_grp
        and (any(obj.startswith(name) for name in names(grp_id)) or heads & set(distinctive(grp_id)))
    ]
    if len(meant) != 1:
        return []
    return [
        option.option_id
        for option in decision.options
        if int(option.meta.get("grpId") or 0) == meant[0]
        and option.meta.get("actionType") == action_type
        and option.payable is not False
        and option.option_id != picked.option_id
    ]


# ---------------------------------------------------------------------------
# (De)serialization — used by the stall corpus (fable item 5)
# ---------------------------------------------------------------------------


def decision_to_dict(decision: PendingDecision) -> dict[str, Any]:
    return {
        "request_id": list(decision.request_id),
        "request_type": decision.request_type,
        "options": [
            {
                "option_id": o.option_id,
                "label": o.label,
                "payable": o.payable,
                "meta": o.meta,
            }
            for o in decision.options
        ],
        "min_select": decision.min_select,
        "max_select": decision.max_select,
        "can_pass": decision.can_pass,
        "can_cancel": decision.can_cancel,
        "source_label": decision.source_label,
        "min_weight": decision.min_weight,
        "max_weight": decision.max_weight,
        "slots": [
            {
                "target_idx": s.target_idx,
                "min_targets": s.min_targets,
                "max_targets": s.max_targets,
                "selected": s.selected,
                "candidate_ids": list(s.candidate_ids),
            }
            for s in decision.slots
        ],
        **({"prompt_text": decision.prompt_text} if decision.prompt_text else {}),
        **({"selection_context": decision.selection_context} if decision.selection_context else {}),
        **({"option_context": decision.option_context} if decision.option_context else {}),
        **({"allow_cancel": decision.allow_cancel} if decision.allow_cancel else {}),
        **({"is_payment_selection": True} if decision.is_payment_selection else {}),
    }


def decision_from_dict(data: dict[str, Any]) -> PendingDecision:
    return PendingDecision(
        request_id=tuple(data.get("request_id") or (0, 0)),  # type: ignore[arg-type]
        request_type=str(data.get("request_type") or ""),
        options=tuple(
            DecisionOption(
                option_id=str(o.get("option_id") or ""),
                label=str(o.get("label") or ""),
                payable=o.get("payable"),
                meta=o.get("meta") or {},
            )
            for o in (data.get("options") or [])
        ),
        min_select=int(data.get("min_select", 1)),
        max_select=int(data.get("max_select", 1)),
        can_pass=bool(data.get("can_pass")),
        can_cancel=bool(data.get("can_cancel")),
        source_label=str(data.get("source_label") or ""),
        min_weight=data.get("min_weight"),
        max_weight=data.get("max_weight"),
        slots=tuple(
            TargetSlot(
                target_idx=int(s.get("target_idx") or 0),
                min_targets=int(s.get("min_targets") or 1),
                max_targets=int(s.get("max_targets") or 1),
                selected=int(s.get("selected") or 0),
                candidate_ids=tuple(int(i) for i in (s.get("candidate_ids") or [])),
            )
            for s in (data.get("slots") or [])
        ),
        prompt_text=str(data.get("prompt_text") or ""),
        selection_context=data.get("selection_context"),
        option_context=data.get("option_context"),
        allow_cancel=str(data.get("allow_cancel") or ""),
        is_payment_selection=bool(data.get("is_payment_selection")),
    )


# ---------------------------------------------------------------------------
# Submission by option id
# ---------------------------------------------------------------------------


def _tgt_iid(option_id: str) -> int | None:
    if not option_id.startswith("tgt:"):
        return None
    try:
        return int(option_id.split(":", 1)[1])
    except (ValueError, IndexError):
        return None


def assign_target_slots(slots: tuple[TargetSlot, ...], preferred: list[int]) -> list[list[int]] | None:
    """Match every explicit choice to slot capacity without inventing targets."""
    if len(set(preferred)) != len(preferred) or sum(slot.needs for slot in slots) > len(preferred):
        return None
    rows = [index for index, slot in enumerate(slots) for _ in range(slot.needs)]
    required = len(rows)
    for index, slot in enumerate(slots):
        capacity = max(0, slot.max_targets - slot.selected)
        if slot.needs > capacity:
            return None
        rows.extend([index] * min(len(preferred), capacity - slot.needs))
    owners: dict[int, int] = {}

    def match(row: int, seen: set[int]) -> bool:
        for instance_id in preferred:
            if instance_id in seen or instance_id not in slots[rows[row]].candidate_ids:
                continue
            seen.add(instance_id)
            if instance_id not in owners or match(owners[instance_id], seen):
                owners[instance_id] = row
                return True
        return False

    for row in range(len(rows)):
        if row >= required and len(owners) == len(preferred):
            break
        if not match(row, set()) and row < required:
            return None
    if len(owners) != len(preferred):
        return None
    result: list[list[int]] = [[] for _ in slots]
    for instance_id in preferred:
        result[rows[owners[instance_id]]].append(instance_id)
    return result


def expand_target_selection(decision: PendingDecision, chosen_ids: list[str]) -> list[int]:
    """Validate complete target coverage and preserve every explicit chosen id."""
    if not decision.selection_is_valid(chosen_ids):
        return []
    preferred = [_tgt_iid(option_id) for option_id in chosen_ids]
    if any(instance_id is None for instance_id in preferred):
        return []
    if not decision.slots:
        return preferred
    assigned = assign_target_slots(decision.slots, preferred)
    if assigned is None:
        return []
    return [instance_id for slot_ids in assigned for instance_id in slot_ids]


def select_n_blind_split(
    decision: PendingDecision,
) -> tuple[list[DecisionOption], list[DecisionOption]]:
    """Split a SelectN's options into (decidable, blind).

    An option is blind when nothing names it and nothing else about it
    decides the choice: ``identity_known`` False, no structural ``choice``
    metadata and no ``weight``. Those are objects neither the log nor the
    live game state identifies — such as the 85 "Option NNN" choices Arena
    offered right after Etali's Favor's discover 3 resolved (eedf1ae3
    2026-11-09 23:26:45, packet decision index 14; the capture records no
    zone for them, so the policy must not need one). Nobody — code or
    model — can judge an option it cannot see.

    Everything else stays decidable without a name: a battlefield payment
    option carries a weight the planner ranks by, and a structural choice
    (``choice`` metadata) is decided by its own policy.
    """
    if decision.request_type != "SelectN":
        return list(decision.options), []
    decidable: list[DecisionOption] = []
    blind: list[DecisionOption] = []
    for option in decision.options:
        meta = option.meta
        if meta.get("identity_known") is False and not meta.get("choice") and "weight" not in meta:
            blind.append(option)
        else:
            decidable.append(option)
    return decidable, blind


def select_n_needs_arena_default(decision: PendingDecision) -> bool:
    """True when a SelectN cannot be answered from decidable options alone.

    Every legal answer then includes at least one object nobody can identify,
    so there is no informed choice to make: the planner declines without a
    model call and the typed path completes the request with Arena's own
    default (bug_20261110_070459: after Etali's Favor's discover 3 resolved,
    the model answered "pick one offered card" blind over 85 unidentified
    objects and the same request recurred 07:03/07:04). The capture records
    no zone for those options, so belonging to a hidden zone is not required
    here — being unidentifiable is.

    Two carve-outs keep the established semantics:
    - A menu whose decidable options alone satisfy the minimum is answered
      from those only (the model never sees an unnamed option).
    - A menu Arena itself gives a structural meaning to — trigger stacking
      (_is_trigger_stacking_selection) — keeps its own established policy,
      whose prompt already governs unresolved option ids.

    Menu size is deliberately irrelevant here: a choose-one among three
    unidentified options is exactly as unanswerable as the captured 85-option
    menu, and the hand-card identity wait (autopilot._wait_for_search_identities)
    already runs upstream of planning for the one unnamed population a later
    log line can still name.
    """
    if _is_trigger_stacking_selection(decision.selection_context, decision.option_context):
        return False
    decidable, blind = select_n_blind_split(decision)
    real_decidable = [o for o in decidable if o.option_id != SELECT_N_DECLINE]
    if not blind or decision.max_select == 0:
        return False
    if len(real_decidable) >= max(decision.min_select, 1):
        return False
    if any(o.option_id == SELECT_N_DECLINE for o in decidable):
        return False
    return True


def select_n_without_blind_options(decision: PendingDecision) -> PendingDecision | None:
    """A copy of a SelectN with its blind options removed, or None if none.

    Used whenever a menu mixes identified and unidentified options but the
    identified ones alone can satisfy the request: the model then chooses
    among options it can actually see, and an unnamed option never reaches
    it. Callers must have ruled out ``select_n_needs_arena_default`` first,
    and must skip an empty result (a menu with nothing decidable keeps its
    established handling).
    """
    decidable, blind = select_n_blind_split(decision)
    if not blind:
        return None
    return replace(decision, options=tuple(decidable))


def search_safe_default(decision: PendingDecision) -> list[str] | None:
    """A legal Search answer for when nothing better arrives in time (decision watchdog).

    Takes as many offered cards as Arena allows — a tutor's cards are worth
    more than failing to find, and a fetch's basics are interchangeable —
    preferring cards whose identity is known and distinct names, in Arena's
    order. An empty search finishes empty. Only used once the planner had its
    chance: a blind pick beats losing the game on time (2026-10-18 18:38:20,
    ResultReason_Timeout on an unanswered Search). None when no selection the
    request accepts exists.
    """
    if decision.request_type != "Search":
        return None
    options = list(decision.options)
    if not options:
        return [] if decision.selection_is_valid([]) else None
    known = [option for option in options if option.meta.get("identity_known") is not False]
    unknown = [option for option in options if option.meta.get("identity_known") is False]
    distinct: list[DecisionOption] = []
    seen: set[str] = set()
    for option in known:
        if option.label.casefold() not in seen:
            seen.add(option.label.casefold())
            distinct.append(option)
    ordered = distinct + [o for o in known if o not in distinct] + unknown
    upper = decision.max_select if decision.max_select > 0 else 1
    count = max(decision.min_select, min(upper, len(ordered)))
    for size in range(count, decision.min_select - 1, -1):
        chosen = [option.option_id for option in ordered[:size]]
        if decision.selection_is_valid(chosen):
            return chosen
    return None


def submit_option(
    bridge: Any,
    decision: PendingDecision,
    option_ids: list[str],
    *,
    sole_pass_request: tuple[int, int] | None = None,
) -> bool:
    """Submit the chosen option(s) through the bridge by id.

    Mechanical validation: ids outside the decision's option set are
    rejected here — there is no string matching and no legality heuristic.
    """
    from arenamcp.basic_land_choice import is_basic_land_choice

    if is_basic_land_choice(decision):
        if not decision.selection_is_valid(option_ids):
            return False
        return bool(
            bridge.submit_selection(
                [int(oid.split(":", 1)[1]) for oid in option_ids],
                id_type="basic_land",
                expected_request_id=decision.request_id,
            )
        )
    if decision.request_type == "Search":
        if not decision.selection_is_valid(option_ids):
            return False
        return bool(bridge.submit_selection([int(oid.split(":", 1)[1]) for oid in option_ids]))
    if decision.request_type == "CastingTimeOptions":
        if not decision.selection_is_valid(option_ids):
            logger.warning("Refusing incomplete or mixed casting choices: %s", option_ids)
            return False
        if len(option_ids) > 1:
            # One atomic modal response: submitting the first option alone
            # leaves choose-two requests invalid and discards the second mode.
            return bool(
                bridge.submit_casting_options(
                    [int(option_id.split(":", 1)[1]) for option_id in option_ids],
                    expected=[
                        {
                            **decision.find(option_id).meta,
                            "gameStateId": decision.request_id[0],
                            "msgId": decision.request_id[1],
                        }
                        for option_id in option_ids
                    ],
                )
            )
    if decision.request_type == "SelectTargets" and (not option_ids or option_ids == [NO_TARGETS_DECISION]):
        # "Up to N" targets answered with none (more): commit the selection as is.
        if not decision.selection_is_valid([]):
            return False
        return bool(bridge.submit_targets([]))
    if (
        decision.request_type == "SelectN"
        and not option_ids
        and (decision.max_select == 0 or decision.min_select == 0)
    ):
        # A look selection ("Click OK to continue") or optional "up to N"
        # SelectN (min_select == 0): empty selection submits cleanly.
        if decision.max_select > 0 and not decision.selection_is_valid([]):
            return False
        return bool(bridge.submit_selection([]))
    if decision.request_type in _GROUPED_TYPES and not option_ids:
        # An edict whose every group has minSelect 0 may legally be answered
        # with no keeps at all (bug #203): submit the empty selection instead
        # of falling through to the generic "no valid ids" rejection. For a
        # search that is "fail to find".
        if not decision.selection_is_valid([]):
            return False
        if decision.request_type == "SearchFromGroups":
            return bool(bridge.submit_search_from_groups(groups=[]))
        return bool(bridge.submit_select_from_groups([]))
    valid = decision.option_ids()
    chosen = [oid for oid in option_ids if oid in valid]
    if decision.request_type == "ActionsAvailable" and any(
        decision.find(oid).payable is False for oid in chosen
    ):
        return False
    if not chosen:
        logger.warning(
            "submit_option: none of %s are valid for %s (valid: %s)",
            option_ids,
            decision.request_type,
            sorted(valid),
        )
        return False
    if len(chosen) < len(option_ids):
        logger.info(
            "submit_option: dropped invalid ids %s",
            [o for o in option_ids if o not in valid],
        )

    first = chosen[0]
    if first == "pass":
        if sole_pass_request is not None:
            if (
                sole_pass_request != decision.request_id
                or option_ids != ["pass"]
                or len(decision.options) != 1
            ):
                return False
            return bool(bridge.submit_pass(expected_request_id=sole_pass_request))
        return bool(bridge.submit_pass())
    if first.startswith("mull:"):
        return bool(bridge.submit_mulligan(first == "mull:keep"))
    if first == SELECT_N_DECLINE:
        if chosen != [SELECT_N_DECLINE] or not decision.selection_is_valid(chosen):
            return False
        return bool(bridge.cancel_action(expected_request_id=decision.request_id, require_cancel=True))
    if first.startswith("optional:"):
        return bool(
            bridge.submit_optional(first == "optional:accept", expected_request_id=decision.request_id)
        )
    if first.startswith("x:") and decision.request_type == "CastingTimeOptions":
        opt = decision.find(first)
        val = (opt.meta or {}).get("numericValue") if opt is not None else None
        if type(val) is not int:
            return False
        return bool(bridge.submit_x(val))
    if first.startswith("idx:"):
        # Identity travels with the index so a bridge that checks it (the
        # native Mac bridge) refuses a stale index instead of submitting
        # whatever now sits at that position.
        meta = decision.find(first).meta
        expected = {k: meta[k] for k in ("instanceId", "grpId", "abilityGrpId") if meta.get(k)}
        if decision.request_type == "CastingTimeOptions":
            expected = {**meta, "gameStateId": decision.request_id[0], "msgId": decision.request_id[1]}
        index = int(first.split(":", 1)[1])
        if expected:
            return bool(bridge.submit_action_by_index(index, expected=expected))
        return bool(bridge.submit_action_by_index(index))
    if first.startswith("tgt:"):
        # Cover every required slot, not just the first chosen target.
        target_ids = expand_target_selection(decision, chosen)
        if not target_ids:
            return False
        return bool(bridge.submit_targets(target_ids))
    if first.startswith("sel:"):
        if not decision.selection_is_valid(chosen):
            return False
        ids = [int(o.split(":", 1)[1]) for o in chosen if o.startswith("sel:")]
        if all(decision.find(o).meta.get("choice") == "card_name" for o in chosen):
            return bool(
                bridge.submit_selection(ids, id_type="card_name", expected_request_id=decision.request_id)
            )
        return bool(bridge.submit_selection(ids))
    if first.startswith("sfg:"):
        # SelectFromGroups (bug #203): one Group per request group, carrying
        # that group's kept instance ids and its GRE group id.
        if not decision.selection_is_valid(chosen):
            logger.warning(
                "submit_option: refusing SelectFromGroups answer that skips a required group: %s",
                chosen,
            )
            return False
        by_group: dict[int, dict[str, Any]] = {}
        for oid in chosen:
            option = decision.find(oid)
            if option is None:
                return False
            meta = option.meta
            group = int(meta.get("group", 0))
            spec = by_group.setdefault(group, {"ids": [], "groupId": int(meta.get("group_id") or 0)})
            spec["ids"].append(int(meta.get("instance_id") or oid.rsplit(":", 1)[1]))
        groups = [
            {"ids": spec["ids"], **({"groupId": spec["groupId"]} if spec["groupId"] else {})}
            for _, spec in sorted(by_group.items())
        ]
        if decision.request_type == "SearchFromGroups":
            return bool(bridge.submit_search_from_groups(groups=groups))
        return bool(bridge.submit_select_from_groups(groups))
    if first.startswith("grp:") and "spec_index" in decision.find(first).meta:
        groups = destination_groups(decision, chosen)
        if groups is None:
            logger.warning(
                "submit_option: refusing incomplete group assignment %s (%s)", chosen, decision.source_label
            )
            return False
        return bool(bridge.submit_group(groups, expected_request_id=decision.request_id))
    if first.startswith("grp:"):
        # Chosen = bottom; the rest of the option set keeps (LondonWorkflow
        # response shape: [Hand/Top keep group, Library/Bottom group]).
        bottom = [int(o.split(":", 1)[1]) for o in chosen if o.startswith("grp:")]
        all_ids = [
            int(o.option_id.split(":", 1)[1]) for o in decision.options if o.option_id.startswith("grp:")
        ]
        keep = [i for i in all_ids if i not in bottom]
        groups = [
            {"ids": keep, "zone": "Hand", "sub_zone": "Top"},
            {"ids": bottom, "zone": "Library", "sub_zone": "Bottom"},
        ]
        return bool(bridge.submit_group(groups, expected_request_id=decision.request_id))
    logger.warning("submit_option: unknown option id scheme %r", first)
    return False


_DISCARD_TEXT = re.compile(
    r"\bdiscards? (?:a|one|two|three|that|those|\d+) cards?\b|\bdiscard a card\b", re.IGNORECASE
)


# --- Hand-loss choices (ledger #79) -------------------------------------------
#
# A SelectN over our own hand cards whose card leaves the hand for good: a
# discard, "exile a card from your hand", "put a card from your hand on the
# bottom of your library". 2026-10-19 11:35:23 (match 772233af T3): Unscrupulous
# Agent's "target opponent exiles a card from their hand" arrived as SelectN
# ids [280 Hazard, 281 Strike, 283 Hazard, 285 Mountain, 344 Shock, 349 Effigy]
# with prompt 1117 "Exile a card." and sourceId 353; the decision showed neither,
# and the model exiled Shock with "Shock is the cheapest efficient answer".

# Arena's request text (the prompt id's text) addressed to us.
_LOSS_PROMPT: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("discard", re.compile(r"\bdiscard\b", re.IGNORECASE)),
    ("exile", re.compile(r"^\s*exile\b", re.IGNORECASE)),
    ("bottom", re.compile(r"\bon the bottom of (?:your|their|its owner's) library\b", re.IGNORECASE)),
)
# The asking card's (or the resolving object's) rules text.
_LOSS_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("discard", _DISCARD_TEXT),
    (
        "exile",
        re.compile(
            r"\bexiles? (?:a|an|one|two|three|\d+) (?:[a-z-]+ )?cards? from (?:your|their|his or her) hand\b",
            re.IGNORECASE,
        ),
    ),
    (
        "bottom",
        re.compile(
            r"\bputs? (?:a|an|one|two|three|\d+) (?:[a-z-]+ )?cards? from (?:your|their|his or her) hand "
            r"on the bottom\b",
            re.IGNORECASE,
        ),
    ),
)
# Which card goes matters beyond its worth in hand: connive's counter, an
# imprint, an effect that reads the lost card, madness. The model decides these
# (with the loss framing); everything else is a land/curve count.
_LOSS_PAYOFF = re.compile(
    r"\bconniv\w*|\bimprint\b|\bmadness\b|\bexiled card\b|\bcards? exiled with\b"
    r"|\byou may (?:play|cast) (?:it|that card|those cards|the exiled)\b"
    r"|\b(?:its|that card's|the discarded card's|the exiled card's) (?:mana value|power|toughness|colou?rs?|name)\b"
    r"|\bif (?:you discard(?:ed)?|a card discarded|the discarded card|that card|it) (?:is|was|a|an)\b",
    re.IGNORECASE,
)
# Our cards that want cards in our graveyard: a discard may be the plan.
_GRAVEYARD_PAYOFF = re.compile(
    r"\b(?:flashback|unearth|escape|disturb|jump-start|retrace|embalm|eternalize|delirium|threshold"
    r"|scavenge|encore|reanimate)\b"
    r"|\bfrom (?:your|a) graveyard (?:to|onto) the battlefield\b"
    r"|\breturn (?:up to \w+ )?target [\w -]*cards? from your graveyard\b|\bcards? in your graveyard\b",
    re.IGNORECASE,
)
# kind -> (note title, where the card goes, verb for the reasoning)
_LOSS_WORDS = {
    "discard": ("DISCARD", "goes to your graveyard", "Discarding"),
    "exile": ("LOSS, NOT A CAST", "is EXILED from your hand for good", "Exiling"),
    "bottom": ("LOSS, NOT A CAST", "goes to the BOTTOM of your library", "Bottoming"),
}


@dataclass(frozen=True)
class HandLoss:
    """A SelectN that takes ``kind`` ("discard" / "exile" / "bottom") cards from our hand."""

    kind: str
    evidence: str  # the prompt or rules text that says so
    source: str  # the card asking ('' unknown)
    unusual: str  # why the pick needs judgement beyond worth in hand ('' = deterministic)


def _select_ids(decision: Any) -> list[int] | None:
    """Instance ids of a SelectN's ``sel:<id>`` options, None when an option is anything else."""
    ids = []
    for option in getattr(decision, "options", ()) or ():
        option_id = str(getattr(option, "option_id", "") or "")
        if option_id == SELECT_N_DECLINE:
            continue
        if not option_id.startswith("sel:"):
            return None
        try:
            ids.append(int(option_id[4:]))
        except ValueError:
            return None
    return ids or None


def _hand_by_id(state: dict[str, Any]) -> dict[int, dict]:
    out: dict[int, dict] = {}
    for card in state.get("hand") or []:
        if isinstance(card, dict):
            try:
                out[int(card.get("instance_id") or 0)] = card
            except (TypeError, ValueError):
                continue
    return out


def _ours(card: dict, state: dict[str, Any]) -> bool:
    seat = state.get("local_seat_id")
    if seat is None:
        seat = next((p.get("seat_id") for p in state.get("players") or [] if p.get("is_local")), None)
    return seat is not None and (card.get("controller_seat_id") or card.get("owner_seat_id")) == seat


def _int_or_zero(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _context_source_id(context: dict[str, Any]) -> int:
    """A decision context's source: the bridge's ``sourceId``, the log's ``source_id``, or a SelectN's
    ``prompt_source_id`` (kept apart because ``source_id`` arms the stack-based auto-clear)."""
    return _int_or_zero(
        context.get("sourceId") or context.get("source_id") or context.get("prompt_source_id")
    )


def _request_source_id(state: dict[str, Any]) -> int:
    """The pending request's ``sourceId`` (bridge payload, else the decision context)."""
    for container in (state.get("_bridge_request_payload"), state.get("decision_context")):
        if isinstance(container, dict):
            value = _context_source_id(container)
            if value > 0:
                return value
    return 0


def type_choice_source(decision: Any, state: dict[str, Any]) -> tuple[str, str]:
    """(name, rules text) of the card asking a creature-type choice (Herald's Horn).

    ``asking_card``, else our permanent named like the decision's source label
    (the prompt's CardId): the request's own source id is a trigger object.
    """
    name, rules = asking_card(decision, state)
    if rules or not name:
        return name, rules
    for zone in ("battlefield", "stack"):
        for card in state.get(zone) or []:
            if isinstance(card, dict) and str(card.get("name") or "") == name and card.get("oracle_text"):
                return name, str(card["oracle_text"])
    return name, rules


def creature_type_pick(decision: Any, state: dict[str, Any]) -> Any:
    """``creature_type_choice.pick_creature_type`` with the asking card's text (ledger #186)."""
    from arenamcp.creature_type_choice import is_creature_type_choice, pick_creature_type

    if not is_creature_type_choice(decision):
        return None
    _name, rules = type_choice_source(decision, state)
    return pick_creature_type(decision, state, source_text=rules)


def asking_card(decision: Any, state: dict[str, Any]) -> tuple[str, str]:
    """(name, rules text) of the card whose effect asks this question, ('', '') when unknown.

    The request's source id found in the snapshot (a stack ability reads as its
    source card plus the ability's text), else the log context's resolved
    source for that id, else the decision's source label.
    """
    source_id = _int_or_zero(getattr(decision, "source_instance_id", 0)) or _request_source_id(state)
    if source_id:
        for zone in ("stack", "battlefield", "graveyard", "exile", "hand", "command"):
            for card in state.get(zone) or []:
                if not isinstance(card, dict) or _int_or_zero(card.get("instance_id")) != source_id:
                    continue
                parent = card.get("source_card") if isinstance(card.get("source_card"), dict) else {}
                name = str(parent.get("name") or card.get("name") or "")
                text = str(card.get("oracle_text") or "")
                if parent.get("oracle_text") and str(parent["oracle_text"]) not in text:
                    text = f"{text}\n{parent['oracle_text']}".strip()
                known_rules = str(getattr(decision, "source_oracle_text", "") or "")
                if source_id == getattr(decision, "source_instance_id", 0) and known_rules not in text:
                    text = f"{text}\n{known_rules}".strip()
                if name and not is_unknown_card_name(name):
                    return name, text
    context = state.get("decision_context") or {}
    context_id = _context_source_id(context)
    if context.get("source_card") and (not source_id or context_id == source_id):
        return str(context["source_card"]), str(
            context.get("source_oracle_text") or context.get("source_card_oracle_text") or ""
        )
    return str(getattr(decision, "source_label", "") or ""), str(
        getattr(decision, "source_oracle_text", "") or ""
    )


def decision_prompt_text(decision: Any, state: dict[str, Any]) -> str:
    """Arena's text for the request: the decision's, else the log context's for this same request."""
    text = str(getattr(decision, "prompt_text", "") or "")
    if text:
        return text
    context = state.get("decision_context") or {}
    request_id = tuple(getattr(decision, "request_id", (0, 0)) or (0, 0))
    context_id = tuple(context.get("request_id") or (0, 0))
    if context.get("prompt_text") and (
        not any(request_id) or not any(context_id) or request_id == context_id
    ):
        return str(context["prompt_text"])
    return ""


def hand_loss(decision: Any, state: dict[str, Any]) -> HandLoss | None:
    """The hand loss this SelectN is, or None: every option is one of our hand cards and Arena's
    prompt, the asking card or a resolving stack object says discard / exile / put on the bottom."""
    if getattr(decision, "request_type", "") != "SelectN":
        return None
    if any((option.meta or {}).get("choice") for option in decision.options):
        return None  # colours or an effect's named alternatives (#40), not cards
    ids = _select_ids(decision)
    hand = _hand_by_id(state)
    if not ids or not hand or any(i not in hand for i in ids):
        return None
    prompt = decision_prompt_text(decision, state)
    name, rules = asking_card(decision, state)
    found: tuple[str, str] | None = None
    for kind, pattern in _LOSS_PROMPT:
        if prompt and pattern.search(prompt):
            found = (kind, prompt)
            break
    if found is None:
        texts = [rules, str(getattr(decision, "source_label", "") or "")]
        texts += [
            f"{item.get('name') or ''}: {item.get('oracle_text') or ''}"
            for item in state.get("stack") or []  # top first (arenamcp.stack_order)
            if isinstance(item, dict)
        ]
        for text in texts:
            kind = next((kind for kind, pattern in _LOSS_RULES if text and pattern.search(text)), "")
            if kind:
                found = (kind, text)
                break
    if found is None:
        return None
    kind, evidence = found
    unusual = ""
    payoff = _LOSS_PAYOFF.search(" ".join((prompt, rules, evidence)))
    if payoff:
        unusual = f"the effect reads which card goes ({payoff.group(0)})"
    elif kind == "discard":
        rewards = next(
            (
                card
                for zone in ("hand", "battlefield", "graveyard")
                for card in state.get(zone) or []
                if isinstance(card, dict)
                and (zone == "hand" or _ours(card, state))
                and _GRAVEYARD_PAYOFF.search(str(card.get("oracle_text") or ""))
            ),
            None,
        )
        if rewards is not None:
            unusual = f"{rewards.get('name') or 'a card'} uses our graveyard"
    if not unusual and (SELECT_N_DECLINE in decision.option_ids() or getattr(decision, "min_select", 1) == 0):
        unusual = "selection is optional"
    if not unusual and any(is_unknown_card_name(str(hand[i].get("name") or "")) for i in ids):
        unusual = "a hand card is not identified yet"
    return HandLoss(kind, evidence.strip(), name, unusual)


def prompt_choice_note(decision: Any, state: dict[str, Any]) -> str:
    """The source card and rules text above a SelectN over an effect's alternatives, or ''.

    The options are Arena's prompt texts ("Discard a card", "Lose 3 life");
    the rules text says what they answer and whose effect it is.
    """
    options = list(getattr(decision, "options", ()) or ())
    if getattr(decision, "request_type", "") != "SelectN" or not options:
        return ""
    if any((option.meta or {}).get("choice") != "prompt" for option in options):
        return ""
    source_id = int(options[0].meta.get("sourceId") or 0)
    entry: dict[str, Any] = {}
    for zone in ("battlefield", "stack", "graveyard", "exile", "command", "hand"):
        entry = next(
            (
                card
                for card in state.get(zone) or []
                if isinstance(card, dict) and source_id and int(card.get("instance_id") or 0) == source_id
            ),
            {},
        )
        if entry:
            break
    name = str(getattr(decision, "source_label", "") or entry.get("name") or "an effect")
    oracle = str(entry.get("oracle_text") or "")
    context = state.get("decision_context") or {}
    if not oracle and int(context.get("prompt_source_id") or context.get("source_id") or 0) == source_id:
        oracle = str(context.get("source_oracle_text") or context.get("source_card_oracle_text") or "")
    if not oracle and source_id:
        grp_id = int(getattr(_live_object(source_id), "grp_id", 0) or 0)
        oracle = str((_default_card_resolver(grp_id) if grp_id else {}).get("oracle_text") or "")
    oracle = clean_rules_text(oracle, name)
    if len(oracle) > 320:
        oracle = oracle[:317].rstrip() + "…"
    local_seat = state.get("local_seat_id") or next(
        (p.get("seat_id") for p in state.get("players") or [] if isinstance(p, dict) and p.get("is_local")),
        None,
    )
    controller = entry.get("controller_seat_id") or entry.get("owner_seat_id")
    whose = ""
    if controller is not None and local_seat is not None:
        whose = (
            " (YOUR card)"
            if controller == local_seat
            else ' (OPPONENT\'s card: in its text "you" is them and "each opponent" is you)'
        )
    return (
        f"CHOICE FROM {name}{whose}" + (f': "{oracle}"' if oracle else "") + ". Each option below is one of "
        "the alternatives it offers, named by Arena; options not listed are not available to you now."
    )


def hand_loss_note(decision: Any, state: dict[str, Any]) -> str:
    """A prompt line saying that this SelectN picks the hand card we LOSE, or ''.

    2026-10-08 game 1 (match 07c043d8): Arni's loot ("Draw a card, then
    discard a card") presents a SelectN over our hand with no source label.
    The model read it as "choose a card to keep" five times and discarded
    the Swamp it needed for Garruk (T7), Garruk itself (T11), Screeching
    Soulbreaker (T13) and Plan for All Outcomes (T15), each with a rationale
    praising the card it was throwing away. Since 2026-10-19 (ledger #79) an
    exile from hand or a put-on-the-bottom reads the same way. The framing is
    deterministic: every option is one of our hand cards and Arena's prompt,
    the asking card or the resolving stack object says so.
    """
    loss = hand_loss(decision, state)
    if loss is None:
        return ""
    title, where, _verb = _LOSS_WORDS[loss.kind]
    asked = loss.evidence
    if loss.source and loss.source.lower() not in asked.lower():
        asked = f"{loss.source}: {asked}"
    return (
        f"THIS IS A {title}: the card you pick {where} (resolving: {asked.strip()[:160]}). "
        "Nothing is cast or targeted. Pick the card you need LEAST — keep removal, planeswalkers, bombs and "
        "any land you still need for your colours; give up a duplicate, an extra land or the weakest spell. "
        "The card's value is a reason NOT to pick it."
    )


def select_n_discard_note(decision: Any, state: dict[str, Any]) -> str:
    """The framing line above a SelectN's options, or ''.

    An effect's named alternatives get ``prompt_choice_note`` ("CHOICE FROM
    <card>", ledger #40); a hand card we lose — discard, exile, bottom — gets
    ``hand_loss_note`` (ledger #79). The two never apply together: a prompt
    choice's options are prompt-parameter positions, not hand cards.
    """
    if getattr(decision, "request_type", "") != "SelectN":
        return ""
    return prompt_choice_note(decision, state) or hand_loss_note(decision, state)


def select_n_note(decision: Any, state: dict[str, Any]) -> str:
    """What a SelectN asks, for the model: Arena's prompt text, the card asking and its rules
    text, and — when it takes a card from our hand — that the pick is a loss (``hand_loss_note``).

    A choice among an effect's named alternatives gets ``prompt_choice_note``
    alone: it already names the card asking and quotes its rules text.
    """
    if getattr(decision, "request_type", "") not in ("SelectN", "Search"):
        return ""
    if decision.options and all(option.meta.get("choice") == "card_name" for option in decision.options):
        name, rules = asking_card(decision, state)
        rules = clean_rules_text(rules, name)
        note = "CARD NAME CHOICE: choose a name from these known-card candidates; this does not cast or discard it."
        return note + (f" {name}: {rules[:400]}" if name and rules else "")
    if (
        decision.options
        and any(option.meta.get("choice") == "zone" for option in decision.options)
        and all(
            option.meta.get("choice") == "zone" or option.option_id == SELECT_N_DECLINE
            for option in decision.options
        )
    ):
        prompt = decision_prompt_text(decision, state)
        name, rules = asking_card(decision, state)
        rules = clean_rules_text(rules, name)
        asked = []
        if prompt:
            asked.append(f'Arena asks: "{prompt}"')
        if name:
            asked.append(f"asked by {name}" + (f" ({rules[:280]})" if rules else ""))
        lines = ["ZONE CHOICE: choose which zone(s) to apply this effect to (e.g., which zone(s) to search)."]
        if asked:
            lines.append("SELECTION: " + "; ".join(asked) + ".")
        if decision.min_select < decision.max_select:
            lines.append(
                f"This selection allows {decision.min_select} to {decision.max_select} zones; "
                "you may select one zone or multiple zones as appropriate."
            )
        if SELECT_N_DECLINE in decision.option_ids():
            lines.append(
                f"OPTIONAL SELECTION: Choosing {SELECT_N_DECLINE} declines this selection and continues."
            )
        return "\n".join(lines)
    choice_note = prompt_choice_note(decision, state)
    if choice_note:
        return choice_note
    from arenamcp.creature_type_choice import is_creature_type_choice, type_choice_note

    if is_creature_type_choice(decision):
        name, rules = type_choice_source(decision, state)
        note = type_choice_note(decision, state, name)
        rules = clean_rules_text(rules, name)
        return note + (f" {name}: {rules[:240]}" if name and rules else "")
    from arenamcp.selection_claims import opponent_return_note

    lines = []
    recipient_note = opponent_return_note(decision)
    if recipient_note:
        lines.append(recipient_note)
    loss_note = hand_loss_note(decision, state)
    if loss_note:
        lines.append(loss_note)
    prompt = decision_prompt_text(decision, state)
    name, rules = asking_card(decision, state)
    rules = clean_rules_text(rules, name)
    asked = []
    if prompt:
        asked.append(f'Arena asks: "{prompt}"')
    if name:
        asked.append(f"asked by {name}" + (f" ({rules[:240]})" if rules else ""))
    if asked:
        lines.append("SELECTION: " + "; ".join(asked) + ".")
    ids = _select_ids(decision)
    hand = _hand_by_id(state)
    if not loss_note and ids and hand and all(i in hand for i in ids):
        lines.append(
            "These options are cards in your hand: choosing one does NOT cast or play it; it only answers "
            + (f"{name}'s" if name else "this effect's")
            + " question."
        )
        if re.search(
            r"\bput\b[^.]*\bfrom your hand onto the battlefield\b", rules, re.IGNORECASE
        ) or re.search(r"\bput\b[^.]*\bonto the battlefield\b", prompt, re.IGNORECASE):
            # Ghalta, Oct 25: selecting the optional X-creature was described
            # as free even though it immediately died and consumed the card.
            if decision.min_select < decision.max_select:
                lines.append(
                    f"This selection allows {decision.min_select} to {decision.max_select} cards; "
                    "you do not have to fill every slot. Unselected cards stay in your hand."
                )
            x_cards = [str(hand[i].get("name") or i) for i in ids if "{X}" in str(hand[i].get("mana_cost"))]
            if x_cards:
                lines.append(
                    "PUT ONTO THE BATTLEFIELD, WITHOUT CASTING: "
                    + ", ".join(x_cards)
                    + " has X=0 for its own X cost/entry counters. Check actual entering toughness and "
                    "other effects: a creature with toughness 0 or less dies to state-based actions. "
                    "That spends the card; it is not free value. For an optional selection, keep it in hand "
                    "unless a concrete entry/death payoff or another effect makes putting it in worthwhile."
                )
    if SELECT_N_DECLINE in decision.option_ids():
        lines.append(
            f"OPTIONAL SELECTION: Choosing {SELECT_N_DECLINE} declines this selection and continues "
            "without choosing a card."
        )
    elif (
        getattr(decision, "request_type", "") == "SelectN"
        and getattr(decision, "min_select", 1) == 0
        and getattr(decision, "max_select", 0) > 0
    ):
        lines.append(
            f"OPTIONAL SELECTION: This selection allows {decision.min_select} to {decision.max_select} "
            "items; option_ids: [] is legal when choosing none is best."
        )
    elif getattr(decision, "request_type", "") == "SelectN" and getattr(decision, "min_select", 0) >= 1:
        min_sel = int(decision.min_select)
        max_sel = int(decision.max_select)
        if min_sel == max_sel:
            count_desc = f"exactly {min_sel} item{'s' if min_sel != 1 else ''}"
        else:
            count_desc = f"between {min_sel} and {max_sel} items"
        is_payment = bool(getattr(decision, "is_payment_selection", False)) or (
            str(getattr(decision, "source_label", "") or "").lower().startswith("pay non-mana cost")
        )
        if is_payment:
            lines.append(
                "MANDATORY PAYMENT SELECTION: The spell/ability and any kicker or additional cost "
                f"are already committed. You MUST choose {count_desc} from OPTIONS to pay this cost; "
                "do NOT re-decide whether to cast or kick it, and do NOT return option_ids: []."
            )
        else:
            lines.append(
                f"MANDATORY SELECTION: You MUST choose {count_desc} from OPTIONS; option_ids: [] is illegal."
            )
    return "\n".join(lines)


def hand_loss_choice(decision: Any, state: dict[str, Any]) -> tuple[list[str], str]:
    """The hand card(s) to give up for a discard / exile / bottom SelectN, without a model call.

    ``mulligan_policy.hand_loss_choice``: the land/curve score of what we keep
    with our lands in play, then a duplicate before a card's last copy, then the
    weaker role. ([], '') when the loss needs judgement (``HandLoss.unusual``),
    the count is variable or weighted, or this is not a hand loss.
    """
    loss = hand_loss(decision, state)
    if loss is None or loss.unusual:
        return [], ""
    if (
        decision.min_weight is not None
        or decision.min_select != decision.max_select
        or decision.min_select < 1
    ):
        return [], ""
    from arenamcp import mulligan_policy

    gone = mulligan_policy.hand_loss_choice(state, _select_ids(decision) or [], decision.min_select)
    if len(gone) != decision.min_select:
        return [], ""
    hand = _hand_by_id(state)
    kept_names = [str(card.get("name") or "") for iid, card in hand.items() if iid not in set(gone)]
    reasons = []
    for iid in gone:
        card = hand[iid]
        card_name = str(card.get("name") or "a card")
        if mulligan_policy.hand_card(card).is_land:
            reasons.append(f"{card_name}, a land we can spare")
        elif card_name in kept_names:
            reasons.append(f"{card_name}, a second copy (we keep the other)")
        else:
            reasons.append(f"{card_name}, the card we need least")
    verb = _LOSS_WORDS[loss.kind][2]
    why = f"{loss.source or 'The effect'} takes a card from our hand. {verb} {'; '.join(reasons)}."
    return [f"sel:{iid}" for iid in gone], why


# "When Dina dies, choose a creature card in your hand. It perpetually gains trample and gets
# +X/+X": a lasting buff for one of our hand creatures.
_HAND_CREATURE_BUFF = re.compile(
    r"\bchoose a creature card in your hand\b[^.]*\.\s*(?:it|that card) perpetually\b[^.]*\bgets? \+",
    re.IGNORECASE,
)


def _source_oracle(decision: PendingDecision, game_state: dict[str, Any]) -> str:
    context = game_state.get("decision_context") or {}
    text = str(context.get("source_oracle_text") or "")
    if text:
        return text
    label = str(decision.source_label or "").strip().lower()
    if not label:
        return ""
    for zone in ("graveyard", "battlefield", "stack", "exile", "hand"):
        for card in game_state.get(zone) or []:
            if isinstance(card, dict) and str(card.get("name") or "").strip().lower() == label:
                return str(card.get("oracle_text") or "")
    return ""


def best_hand_creature_choice(
    decision: PendingDecision | None, game_state: dict[str, Any] | None
) -> tuple[list[str], str]:
    """A lasting buff onto one creature card in our hand: the biggest one, no model call.

    Pro YFRA game 2026-10-18 (match 5 turn 10): Dina, Flesh Sower died and
    "choose a creature card in your hand. It perpetually gains trample and gets
    +X/+X" went onto Ghalta (8/8) over Ruric Thar, Rescue Girl and Loot. Picks
    the highest power + toughness, then the lower mana value; ([], "") when an
    option is not a known creature card in our hand or the source isn't such a buff.
    """
    if decision is None or decision.request_type != "SelectN" or not game_state:
        return [], ""
    if decision.max_select != 1 or len(decision.options) < 2:
        return [], ""
    if not _HAND_CREATURE_BUFF.search(_source_oracle(decision, game_state)):
        return [], ""
    hand = {}
    for card in game_state.get("hand") or []:
        if isinstance(card, dict):
            try:
                hand[int(card.get("instance_id"))] = card
            except (TypeError, ValueError):
                continue
    scored = []
    for option in decision.options:
        try:
            iid = int(option.option_id.split(":", 1)[1])
        except (IndexError, ValueError):
            return [], ""
        card = hand.get(iid)
        if card is None or "creature" not in str(card.get("type_line") or "").lower():
            return [], ""
        try:
            size = int(card.get("power")) + int(card.get("toughness"))
        except (TypeError, ValueError):
            return [], ""
        cost = sum(
            int(s) if s.isdigit() else (0 if s.upper() == "X" else 1)
            for s in re.findall(r"\{([^}]+)\}", str(card.get("mana_cost") or ""))
        )
        scored.append((-size, cost, str(card.get("name") or ""), option.option_id))
    best = min(scored)
    return [best[3]], f"Give the lasting buff to {best[2]}, our biggest creature card in hand."
