"""Deck-specific strategic knowledge derived from supplied card rules.

The playbook is model analysis, not a rules engine. Validate its card references
and rule references, retain its conditions, and let live legality/state override it.
There are deliberately no card-name-specific strategic policies here.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from collections.abc import Collection
from dataclasses import dataclass, replace
from typing import Any

from arenamcp.loyalty_timing import (
    LOYALTY_TIMING,
    additional_activation,
    conflicting_loyalty_sequence,
    walkers_in,
)

LEGACY_PLAYBOOK_VERSION = 2
STUDY_PLAYBOOK_VERSION = 3
PLAYBOOK_VERSION = 4

_PROSE_GRP_ID_RE = re.compile(
    r"[ \t]*(?:\((?:(?:grp_id|id)\s*:?\s*|#)?\d{5,7}(?:\s*,\s*(?:(?:grp_id|id)\s*:?\s*|#)?\d{5,7})*\)"
    r"|\[(?:(?:grp_id|id)\s*:?\s*|#)?\d{5,7}(?:\s*,\s*(?:(?:grp_id|id)\s*:?\s*|#)?\d{5,7})*\])",
    re.IGNORECASE,
)
_NO_DESIGNATED_COMMANDER_RE = re.compile(
    r",?\s*\bno designated commander\b|,\s*\bno commander(?=\s*\))",
    re.IGNORECASE,
)


def clean_deck_prose(text: object) -> str:
    """Strip internal Arena card IDs like (106625) and 'no designated commander' boilerplate."""
    raw = str(text or "")
    if not raw:
        return ""
    cleaned = _PROSE_GRP_ID_RE.sub("", raw)
    cleaned = _NO_DESIGNATED_COMMANDER_RE.sub("", cleaned)
    cleaned = re.sub(r"\(\s*\)", "", cleaned)
    cleaned = re.sub(r"\(\s*,\s*", "(", cleaned)
    cleaned = re.sub(r"\s*,\s*\)", ")", cleaned)
    cleaned = re.sub(r"[ \t]+([,.;:)])", r"\1", cleaned)
    return re.sub(r"(?<=\S) {2,}", " ", cleaned).strip()


DECK_ANALYSIS_PROMPT = (
    """Analyze every card in the supplied Magic deck using its supplied Oracle text, costs, types and faces. Build a reusable playbook for live tactical and strategic coaching, not a generic archetype summary. Explicitly analyze each designated commander; a legendary card is not necessarily the commander. If there is no commander, analyze the deck's engines normally.

Ground the opening-hand plan, sequencing and recovery lines in actual card counts. Identify a representative winning turn and what changes against blockers or interaction. Check all costs and targets, and distinguish reliable outcomes from draws the deck merely could produce. Use deck multiplicities and effect thresholds to identify what an exile-until search can actually hit. Cascade and discover exile one card at a time, including when no eligible nonland remains. Evaluate triggers per card exiled, the no-hit outcome, blockers and trample before projecting combat damage. Permission to play a card uses normal costs and land-drop limits unless an effect explicitly waives them. Apply these facts to opening hands and precombat sequencing when relevant.

Identify how resources become a win: setup, repeatable engines, payoffs, protection, interaction and recovery. Consider every supplied card, including lands. Record concise roles for the 8-15 cards that materially determine the plan (engines, payoffs, game-changers, key interaction, mana engines); do not spend the output budget restating every basic land or filler card. Explain the actual mechanisms, not just pairs of card names. Reserve the first mechanism(s) for the designated commander(s), including the commander card ID in cards; then cover the other key engines. For each mechanism list EVERY involved card by its supplied card ID. The application attaches those cards' original rules directly; never retype or invent quotations. Only reference supplied card IDs. Missing rules are unknown; do not invent abilities. When cards in the deck conjure named cards or draft from a spellbook, read the supplied printed Oracle text of those conjured/spellbook cards and analyze how the deck's tutors, seek, draw, sacrifice, mana, and library-thinning effects combine with them to win (keep JSON card IDs restricted to the starting deck catalog IDs). When a creature has a high-payoff death trigger (such as returning exiled lands or conjuring win conditions into a thinned library) and the deck includes a creature-sacrifice spell or outlet, explain the exact stack order (paying the additional sacrifice cost triggers the death ability before the spell resolves and draws), distinguish creature/planeswalker-only ETB damage from player damage, and never invent extra copies in singleton lists.

"""
    + LOYALTY_TIMING
    + """ In the spoken summary, explicitly separate turns when describing consecutive loyalty abilities.

Use the printed loyalty cost of each ability and the printed size of each new token. A named legendary token competes with an existing copy under the legend rule. Study trigger event, controller/owner, destination, token/nontoken restrictions, optionality, timing, once-per-turn limits, activation and additional costs, mana spending restrictions, summoning sickness and commander tax. Casting is different from entering; tutoring/returning to hand is different from putting onto the battlefield. Calculate resource changes after costs, sacrifices and losses. Do not assume a combo wins without sufficient mana, bodies, damage and timing.

MULLIGAN COST RULE: A deck list or format name does not establish a free mulligan. Keep mulligan advice conditional on the current Arena request and explicitly granted free-mulligan count; never promise a free Brawl mulligan. Price paid redraws by the resulting London hand size.

MULLIGAN ACCURACY RULE: Never advise keeping or mulliganing for "early interaction" or removal unless the supplied deck actually runs interaction or removal. For linear combo or Storm decks, ground mulligan criteria in lands, cost reducers/mana engines, card-velocity spells, and opening-hand accelerators (such as Gemstone Caverns on the draw).

FORMAT-CONDITIONAL BONUS RULE: When a card grants a bonus "if you control a commander" (e.g., Jeska's Will), respect the deck's format. In non-Commander formats (Historic, Standard, Pioneer, Modern, Legacy, Timeless) you only get ONE mode; never claim it gives both modes outside Commander/Brawl.

MDFC, WISHBOARD & STORM ENGINE RULE: Account for both faces of modal double-faced cards (e.g., Birgi // Harnfel, Horn of Bounty), Wish / outside-the-game sideboard toolboxes (such as Galvanic Relay or alternate storm finishers), and graveyard recursion engines (such as Past in Flames, Storm of Memories, or Hex Magic) when present in the list.

GRAVEYARD REANIMATION & ALTERNATIVE-CAST RULE: Check actual land color counts before assuming a high-mana or off-color creature is meant to be hardcast. When a deck includes creatures whose colored mana costs have few or zero matching land sources alongside self-mill, discard, reanimation, or spells that enter as a copy of a creature card in a graveyard ("if you cast it" ETB payoffs), treat those creatures as graveyard reanimation targets rather than hardcast targets. Never advise mulliganing for a rare tribal/rainbow land to hardcast an off-color reanimation payoff, and never advise returning an uncastable reanimation payoff from the graveyard to hand when a graveyard-reanimation or graveyard-copy spell needs it in the graveyard (recur the reanimator or enabler instead). Distinguish alternative-cost casts that enter as non-creature permanents (such as impending casts that enter with time counters and are not creatures) from full-cost creature casts when evaluating blockers and attackers.

COMMANDER ACCESS RULE: A designated commander that dies can be moved from the graveyard to the command zone at the next state-based-action check, then cast again for its printed cost plus {2} per previous command-zone cast (subject to legal timing and other costs/restrictions). Choosing that recovery does NOT permanently lose access to the original or its future entry triggers. Tokens that leave the battlefield cease to exist and cannot be recast. Recovery costs mana/tempo and loses counters and attachments, so it is not automatically profitable.

RESOURCE CONSERVATION EXAMPLE (apply this bookkeeping, not a fixed strategy): Starting creatures [commander A, body B, body C]. If B alone dies, survivors are [A,C]: 2 bodies. If A alone dies, survivors are [B,C]: 2 bodies. Recovering/casting A then gives [new A,B,C]: 3 bodies BEFORE any new cast/entry effects. Add or subtract ONLY what the supplied Oracle effects actually do. Neither B nor C disappeared in the A-dies branch. Still price the mana, lost counters/ongoing effects, timing, and alternative plays before preferring either line.

For each commander compare equal immediate outcomes from ONE shared starting resource state (for example, either of two bodies can be spent to prevent the same damage; BOTH branches must pay that one-body cost). Do not compare losing the commander against losing nothing. Build both branches explicitly in resource_comparison: keeping it while spending a substitute, versus spending it and recovering/recasting it. Account for what survives, what a replay adds, what is permanently lost, colored mana, increasing commander tax and tempo. Explicitly count the resulting bodies and usable resource production AFTER each line, including new triggers and which survivors can pay the recovery cost. Do not describe a recoverable death as forfeiting future regeneration. Use variables/formulas for unknown future resource counts. An increasing cost does not by itself make a replay bad: express actual affordability and payoff, never invent cutoffs such as "only at low tax" or "only below N previous casts". A static ability is not a per-turn growth trigger; without another event its output stays constant. A necessary-but-missing recovery resource invalidates reuse, whereas a resource supplied by the surviving board supports it. Then explain when to deploy, preserve, trade, sacrifice, replay or recur it, IF its rules and this deck support those lines. Compare unique ongoing value with repeatable cast/enter/death value. Commander and token copies may share combat stats but have different recovery value. Resources created by a new trigger are ADDED to unaffected surviving resources; never silently erase surviving tokens or conflate old copies with new copies. Compute mana output as number of eligible untapped producers times their actual per-producer yield, not all creatures of a counted type unless they actually share that mana ability. An ETB trigger is spent once it resolves: merely keeping its source does not repeat that trigger. Distinguish the original's CURRENT ongoing abilities from the future value of replaying it, and compare the abilities of copies independently. Neither 'always preserve the commander' nor 'always sacrifice the commander' is a policy. Explain conditions and opportunity costs. Other decks may need to preserve an engine or protect counters/equipment instead. Derive all such priorities from this deck's rules.

Return ONLY JSON with this shape. Use 3-6 meaningful mechanisms (fewer for a simple deck) and 3-6 decision rules. Keep the entire output under 4000 tokens, prioritizing game-changing interactions and their conditions over card summaries. Internal analysis is not the spoken summary.
{
  "archetype": "specific deck identity",
  "primary_plan": "how this deck actually wins, with prerequisites",
  "backup_plan": "alternative when its main engine is disrupted",
  "card_roles": {"123": "role and important limitation for card 123"},
  "commanders": [{"card": 123, "deployment": "when and why", "ongoing_value": "what the original still provides after its entry triggers have resolved, compared with copies", "replay_value": "what a new cast/entry can add, and what death/zone changes lose", "resource_comparison": {"starting_resources": "one shared starting state, using variables where necessary", "preserve_original": "spend a substitute to achieve the same immediate effect: subtract it and count remaining resources", "spend_and_recover": "spend original for that same effect, then pay recovery costs and resolve actual triggers: count resulting resources", "decision_test": "compare both results; require surviving resources to pay recovery, and price timing/opportunity cost"}, "preserve_or_reuse": "conditional preservation/recovery policy", "constraints": "costs, timing and exceptions"}],
  "mechanisms": [{"id": "engine_1", "cards": [123, 456], "effect": "the interaction and resource payoff", "requires": ["prerequisites, costs and timing"], "avoid": ["tempting misuse or condition that makes it bad"]}],
  "decision_rules": [{"id": "rule_1", "decisions": ["combat"], "mechanisms": ["engine_1"], "baseline": "the usual heuristic", "when": "deck-specific conditions that overturn it", "prefer": "the better line and payoff", "unless": "exceptions, cost or risk that restores the baseline"}],
  "phases": {"early": "setup priorities", "mid": "development and interaction", "late": "conversion to a win", "recovery": "rebuild after disruption"},
  "spoken_summary": "2-3 natural sentences summarizing this same plan"
}
Identify the deck's game-changing exceptions to normal heuristics in decision_rules, including how its role, holds, and sequencing pivot against key opposing playstyles that threaten this deck (e.g., mass removal/mass bounce, countermagic, heavy spot removal, fast aggro/burn, ramp/combo, graveyard or permanent engines). Reflect recovery against board wipes and disruption in backup_plan and phases.recovery. Link each exception to supported mechanism IDs; do not invent an exception for every card. Allowed decisions: combat, sacrifice, discard, development, mana, targeting, tutor, commander_zone, mulligan, all. Include resource/recovery tradeoffs where this deck supports them. The rule must state WHEN it is better and WHEN NOT; 'tokens are disposable' and 'protect the commander' are only baselines, never universal conclusions.

Before returning, check that every designated commander has a policy AND a supported mechanism, every game-changing card has been considered, every cited rule exists, and no line attributes a cast trigger to a non-cast event. Never include numeric Arena card IDs like (106625) in human-readable prose fields (archetype, primary_plan, backup_plan, spoken_summary); keep numeric IDs only in JSON keys and cards arrays. Return clean plain text in all JSON string fields with no stray markdown backticks or punctuation artifacts. Do not assume named cards work as remembered when the provided rules say otherwise."""
)


DECK_DISCOVERY_PROMPT = DECK_ANALYSIS_PROMPT.split("Return ONLY JSON", 1)[0] + (
    "Write concise analytical notes, not JSON. Identify source card IDs, 3-6 mechanisms, "
    "key game-changing cards and conditional exceptions. Explicitly compare BOTH alternatives "
    "for each commander; list the remaining original and old copies separately from new bodies. "
    "State when to preserve and when to spend/recover the resource. Work through the whole list: "
    "every two-card interaction that changes how the deck wins, the mana curve and what the deck wants "
    "to do on each of turns 1-5, the cards that end the game and what they need, and the interaction "
    "that keeps the plan alive. Keep under 4000 tokens."
)

# Only translate player-facing display & speech fields; keep internal engine/rule
# prose (mechanisms, decision_rules, card_roles, phases, commanders) in English so
# live tactical and strategic prompts stay single-language and consistent with Oracle text.
_PLAYBOOK_JSON_PROSE_FIELDS: tuple[str, ...] = (
    "archetype",
    "primary_plan",
    "backup_plan",
    "spoken_summary",
)


def deck_analysis_prompt(lang: str | None = None) -> str:
    """Return DECK_ANALYSIS_PROMPT with language instructions for player-facing fields."""
    from arenamcp.language import is_non_english, language_prompt_instruction

    if not is_non_english(lang):
        return DECK_ANALYSIS_PROMPT
    inst = language_prompt_instruction(lang, json_prose_fields=_PLAYBOOK_JSON_PROSE_FIELDS)
    return f"{DECK_ANALYSIS_PROMPT}\n\n{inst}" if inst else DECK_ANALYSIS_PROMPT


def deck_discovery_prompt(lang: str | None = None) -> str:
    """Return internal DECK_DISCOVERY_PROMPT (always English for rules accuracy)."""
    _ = lang
    return DECK_DISCOVERY_PROMPT


def commander_ids(state: dict) -> list[int]:
    """Resolve designated card IDs even after the commander changes zones."""
    explicit = state.get("commander_grp_ids") or []
    if explicit:
        return sorted({gid for gid in explicit if isinstance(gid, int) and gid > 4})
    player = next((p for p in state.get("players", []) if p.get("is_local")), {})
    seat = state.get("local_seat_id") or player.get("seat_id")
    instances = set(player.get("commander_ids") or [])
    return sorted(
        {
            card.get("base_grp_id") or card["grp_id"]
            for zone in ("command", "battlefield", "hand", "graveyard", "exile", "stack")
            for card in state.get(zone) or []
            if card.get("owner_seat_id") == seat
            and (zone == "command" or card.get("instance_id") in instances)
            and card.get("grp_id", 0) > 4
            and not card.get("is_token")
            and str(card.get("object_kind") or "CARD").upper() in ("CARD", "UNKNOWN")
            and not re.search(
                r"\b(?:emblem|dungeon|plane|phenomenon|scheme|conspiracy|vanguard)\b",
                str(card.get("type_line") or ""),
                re.I,
            )
        }
    )


def deck_identity(state: dict) -> str:
    """Stable across draws/zone changes, different for deck or commander swaps."""
    deck = Counter(gid for gid in state.get("deck_cards") or [] if isinstance(gid, int) and gid > 4)
    if not deck:
        return ""
    # A format extension does not change which list or commander the owner saved.
    data = [LEGACY_PLAYBOOK_VERSION, sorted(deck.items()), commander_ids(state)]
    return hashlib.sha256(json.dumps(data).encode()).hexdigest()


def oracle_rules(card: dict) -> list[str]:
    rules = [line.strip() for line in (card.get("oracle_text") or "").splitlines() if line.strip()]
    for face in card.get("related_faces") or []:
        for line in (face.get("oracle_text") or "").splitlines():
            if line.strip():
                rules.append(
                    f"Other face {face.get('name', '?')} ({face.get('mana_cost', '')}): {line.strip()}"
                )
    if card.get("type_line"):
        stats = (
            f" {card['power']}/{card['toughness']}"
            if card.get("power") not in (None, "") and card.get("toughness") not in (None, "")
            else ""
        )
        rules.append(f"Printed characteristics: {card.get('mana_cost', '')} {card['type_line']}{stats}.")
    return rules


def _check_commander_loyalty(card, descriptions):
    if "planeswalker" not in str(card.get("type_line") or "").lower():
        return
    printed = set(
        re.findall(r"(?m)^\s*\[([+−-]?(?:\d+|X))\]:?", str(card.get("oracle_text") or "").replace("−", "-"))
    )
    if not printed:
        return
    for description in descriptions:
        prose = str(description).replace("−", "-")
        claims = re.findall(
            r"\bactivate\s+([+-]\d+)\b|(?<![\w/])([+-]\d+)\s+(?:loyalty ability|ability|sacrific(?:e|es|ing))\b",
            prose,
            re.I,
        )
        for left, right in claims:
            if (left or right) not in printed:
                raise ValueError(
                    f"{card['name']} has loyalty abilities {', '.join(sorted(printed))}; revise {left or right}"
                )


_LIMITED_EVENT_MARKERS = ("draft", "sealed", "cube", "limited")


def is_limited_deck_state(state: dict) -> bool:
    """Return True only when ``state`` explicitly identifies a Limited/Draft/Sealed/Cube event."""
    if not isinstance(state, dict):
        return False
    for key in ("event_name", "event_id", "format_name", "deck_format"):
        raw = str(state.get(key) or "").strip().lower()
        if raw and any(marker in raw for marker in _LIMITED_EVENT_MARKERS):
            return True
    return False


def limited_in_game_notes(
    state: dict,
    catalog: dict[int, dict],
    *,
    max_chars: int = 1200,
) -> str:
    """Return Limited format in-game strategy notes for ``state``/``catalog``, or ``""``."""
    if not is_limited_deck_state(state):
        return ""
    event_name = ""
    for key in ("event_name", "event_id", "format_name", "deck_format"):
        raw = str(state.get(key) or "").strip()
        if raw and any(marker in raw.lower() for marker in _LIMITED_EVENT_MARKERS):
            event_name = raw
            break
    set_code = str(state.get("set_code") or "").strip()
    if not event_name and not set_code:
        return ""
    try:
        from arenamcp.draft_strategy import load_draft_strategy

        strategy = load_draft_strategy(event_name=event_name, set_code=set_code)
        if strategy is None:
            return ""
        pool_names = [
            str(card.get("name") or "").strip()
            for card in catalog.values()
            if isinstance(card, dict) and str(card.get("name") or "").strip()
        ]
        return strategy.format_in_game_context(pool_names=pool_names, max_chars=max_chars)
    except Exception:
        return ""


def analysis_reference(state: dict, catalog: dict[int, dict], *, card_db: Any = None) -> str:
    """Full card facts with stable rule handles; the model need not copy text."""
    from arenamcp.combat_recovery import entry_resources
    from arenamcp.conjured_cards import format_conjured_cards_block, resolve_catalog_conjured_cards

    counts = Counter(state.get("deck_cards") or [])
    commanders = commander_ids(state)
    lines = ["COMPLETE DECK ORACLE REFERENCE (printed facts, not a current board):"]
    if counts and all(catalog.get(gid, {}).get("type_line") for gid in counts):
        lands = sum(
            count
            for gid, count in counts.items()
            if re.search(r"\bLand\b", catalog[gid]["type_line"].split(" // ")[0].split(" — ")[0])
        )
        total = sum(counts.values())
        lines.append(
            f"Main deck by copy count: {total} cards, {lands} lands ({lands / total:.1%}), {total - lands} nonlands."
        )
    for gid, card in sorted(catalog.items(), key=lambda item: (item[0] not in commanders, item[0])):
        designation = " DESIGNATED COMMANDER" if gid in commanders else ""
        lines.append(
            f"{counts.get(gid, 1)}x {card.get('name', 'Unknown')} [grp:{gid}]{designation} | "
            f"{card.get('mana_cost', '')} | {card.get('type_line', '')} | "
            f"printed {card.get('power', '?')}/{card.get('toughness', '?')}"
        )
        rules = oracle_rules(card)
        lines.extend(f"  RULE {gid}:{number}: {text}" for number, text in enumerate(rules, 1))
        entry = entry_resources(card)
        if entry.evidence:
            bodies = entry.copies + sum(token[0] for token in entry.tokens)
            lines.append(
                f"  Compiled entry resources: +{bodies} new token bodies, +{entry.cards} cards drawn, "
                "before applying the legend rule to same-named legendary permanents. This is a payoff "
                "after a successful entry, not passive growth or a promise that recovery is payable. "
                "Live combat forecasts price supported recasts from the surviving board and observed tax."
            )
        if not rules:
            lines.append("  Rules unavailable; do not invent abilities.")
    conjured = resolve_catalog_conjured_cards(
        catalog, card_db=card_db, allow_init_db=True, include_spellbook=True
    )
    if conjured:
        lines.append("")
        lines.append(format_conjured_cards_block(conjured, catalog))
    limited_notes = limited_in_game_notes(state, catalog)
    if limited_notes:
        lines.append("")
        lines.append(limited_notes)
    return "\n".join(lines)


def playbook_response_format(catalog: dict[int, dict], commanders: list[int]) -> dict:
    """Constrain structure at generation; code still verifies references/coverage."""

    def text(limit=600):
        return {"type": "string", "minLength": 1, "maxLength": limit}

    def obj(properties, required=None):
        return {
            "type": "object",
            "properties": properties,
            "required": list(properties) if required is None else required,
            "additionalProperties": False,
        }

    def array(item, minimum=1, maximum=6):
        return {"type": "array", "items": item, "minItems": minimum, "maxItems": maximum}

    card = {"type": "integer", "enum": sorted(catalog)}
    mechanism_id = {"type": "string", "enum": [f"engine_{i}" for i in range(1, 7)]}
    required_roles = [str(gid) for gid in dict.fromkeys(commanders) if gid in catalog]
    roles = obj({str(gid): text(240) for gid in catalog}, required_roles)
    if catalog:
        roles["minProperties"] = max(1, len(required_roles))
        roles["maxProperties"] = min(len(catalog), max(10, len(required_roles)))
    schema = obj(
        {
            "archetype": text(160),
            "primary_plan": text(),
            "backup_plan": text(),
            "card_roles": roles,
            "commanders": array(
                obj(
                    {
                        "card": {"type": "integer", "enum": commanders or [0]},
                        "deployment": text(),
                        "ongoing_value": text(),
                        "replay_value": text(),
                        "resource_comparison": obj(
                            {
                                field: text(600)
                                for field in (
                                    "starting_resources",
                                    "preserve_original",
                                    "spend_and_recover",
                                    "decision_test",
                                )
                            }
                        ),
                        "preserve_or_reuse": text(1000),
                        "constraints": text(),
                    }
                ),
                len(commanders),
                len(commanders),
            ),
            "mechanisms": array(
                obj(
                    {
                        "id": mechanism_id,
                        "cards": array(card),
                        "effect": text(),
                        "requires": array(text(240), maximum=4),
                        "avoid": array(text(240), maximum=4),
                    }
                )
            ),
            "decision_rules": array(
                obj(
                    {
                        "id": text(80),
                        "decisions": array({"type": "string", "enum": sorted(DECISION_KINDS)}),
                        "mechanisms": array(mechanism_id),
                        "baseline": text(200),
                        "when": text(400),
                        "prefer": text(600),
                        "unless": text(400),
                    }
                ),
                minimum=0,
            ),
            "phases": obj({phase: text(320) for phase in ("early", "mid", "late", "recovery")}),
            "spoken_summary": text(500),
        }
    )
    return {"type": "json_schema", "json_schema": {"name": "deck_playbook", "strict": True, "schema": schema}}


@dataclass
class DeckPlaybook:
    data: dict
    catalog: dict[int, dict]
    commanders: list[int]
    identity: str = ""
    saved_strategy_sha256: str = ""
    study_withheld: bool = False
    arena_deck_id: str = ""
    strategy_updated_at: float = 0.0
    canonical_version: int = 0

    @property
    def strategy_rev(self) -> str:
        from arenamcp.deck_strategy_editor import compute_strategy_rev

        return compute_strategy_rev(self.data.get("user_directives") if isinstance(self.data, dict) else None)

    @classmethod
    def parse(cls, response: str, catalog: dict[int, dict], commanders: list[int], identity=""):
        """Reject unsupported/missing references instead of blessing free prose.

        Resolving rule handles establishes provenance, not proof that the model's
        strategic inference is correct. Keep the cited rules in the rendering.
        """
        text = response.strip()
        if text.startswith("```"):
            text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)
        data = json.loads(text)
        if not isinstance(data, dict):
            raise ValueError("Deck analysis must be an object")

        def require_text(value):
            if not isinstance(value, str) or not value.strip():
                raise ValueError("Deck analysis contains an empty/non-text field")

        for key in ("archetype", "primary_plan", "backup_plan", "spoken_summary"):
            require_text(data.get(key))
            if key in data and isinstance(data[key], str):
                cleaned = clean_deck_prose(data[key])
                if cleaned:
                    data[key] = cleaned
        walkers = walkers_in(catalog.values())
        if walkers and not additional_activation(catalog.values()):
            for key in ("spoken_summary", "primary_plan", "backup_plan"):
                if conflicting_loyalty_sequence(data[key], walkers):
                    raise ValueError(f"{key} spends loyalty twice in one turn. {LOYALTY_TIMING}")
        roles = data.get("card_roles")
        if not isinstance(roles, dict):
            raise ValueError("Missing card_roles object")
        allowed = {str(gid) for gid in catalog}
        required = {str(gid) for gid in commanders}
        if not roles or not set(roles) <= allowed or not required <= set(roles):
            raise ValueError(
                f"card_roles must name supplied cards and include each commander; "
                f"missing commanders={sorted(required - set(roles))}, unknown={sorted(set(roles) - allowed)}"
            )
        for value in roles.values():
            require_text(value)
        phases = data.get("phases")
        if not isinstance(phases, dict):
            raise ValueError("Missing phase/recovery plan")
        for key in ("early", "mid", "late", "recovery"):
            require_text(phases.get(key))
        policies = data.get("commanders")
        if not isinstance(policies, list) or len(policies) != len(commanders):
            raise ValueError("Missing designated commander policy")
        if {p.get("card") for p in policies if isinstance(p, dict)} != set(commanders):
            raise ValueError("Commander policy refers to the wrong card")
        for policy in policies:
            for key in (
                "deployment",
                "ongoing_value",
                "replay_value",
                "preserve_or_reuse",
                "constraints",
            ):
                require_text(policy.get(key))
            comparison = policy.get("resource_comparison")
            if not isinstance(comparison, dict):
                raise ValueError("Missing commander resource comparison")
            for key in ("starting_resources", "preserve_original", "spend_and_recover", "decision_test"):
                require_text(comparison.get(key))
            gid = policy["card"]
            _check_commander_loyalty(catalog[gid], [roles[str(gid)], *policy.values(), *comparison.values()])
        mechanisms = data.get("mechanisms")
        if not isinstance(mechanisms, list) or not mechanisms:
            raise ValueError("Missing deck mechanisms")
        covered = set()
        mechanism_ids = set()
        for mechanism in mechanisms:
            if not isinstance(mechanism, dict):
                raise ValueError("Invalid mechanism")
            require_text(mechanism.get("id"))
            if mechanism["id"] in mechanism_ids:
                raise ValueError("Duplicate mechanism ID")
            mechanism_ids.add(mechanism["id"])
            cards = mechanism.get("cards")
            if not isinstance(cards, list) or not cards or any(gid not in catalog for gid in cards):
                raise ValueError("Mechanism references a card outside this deck")
            require_text(mechanism.get("effect"))
            for key in ("requires", "avoid"):
                if not isinstance(mechanism.get(key), list) or not mechanism[key]:
                    raise ValueError("Mechanism lacks conditions or limitations")
                for value in mechanism[key]:
                    require_text(value)
            evidence = mechanism.get("evidence")
            if evidence is None:
                # Copy trusted source facts ourselves. Asking the model to
                # reproduce the same card list as citations added failures,
                # not evidence of understanding. The audit checks inference.
                evidence = [
                    {"card": gid, "rule": number}
                    for gid in dict.fromkeys(cards)
                    for number in range(1, len(oracle_rules(catalog[gid])) + 1)
                ]
                mechanism["evidence"] = evidence
            if not isinstance(evidence, list) or not evidence:
                raise ValueError("Mechanism lacks Oracle evidence")
            cited = set()
            for entry in evidence:
                if not isinstance(entry, dict) or entry.get("card") not in cards:
                    raise ValueError("Evidence refers to a different card")
                gid = entry["card"]
                rule = entry.get("rule")
                if set(entry) != {"card", "rule"} or not isinstance(rule, int) or isinstance(rule, bool):
                    raise ValueError(f"Evidence for card {gid} needs a numeric rule reference")
                if not 1 <= rule <= len(oracle_rules(catalog[gid])):
                    raise ValueError(f"Oracle rule {gid}:{rule} was not supplied")
                cited.add(gid)
            if cited != set(cards):
                raise ValueError(
                    f"Mechanism {mechanism['id']} lacks Oracle evidence for card IDs {sorted(set(cards) - cited)}"
                )
            covered.update(cards)
        if not set(commanders) <= covered:
            raise ValueError(
                f"Commander card IDs {sorted(set(commanders) - covered)} must appear in a "
                "mechanism cards list; revise the commander engine before unrelated mechanisms"
            )
        rules = data.get("decision_rules")
        if not isinstance(rules, list):
            raise ValueError("Missing conditional decision rules")
        rule_ids = set()
        for rule in rules:
            if not isinstance(rule, dict):
                raise ValueError("Invalid decision rule")
            for key in ("id", "baseline", "when", "prefer", "unless"):
                require_text(rule.get(key))
            if rule["id"] in rule_ids:
                raise ValueError("Duplicate decision rule ID")
            rule_ids.add(rule["id"])
            links = rule.get("mechanisms")
            if not isinstance(links, list) or not links or any(link not in mechanism_ids for link in links):
                raise ValueError(
                    f"Decision rule {rule.get('id')} links to {links}; "
                    f"every link must name an included mechanism: {sorted(mechanism_ids)}"
                )
            kinds = rule.get("decisions")
            if not isinstance(kinds, list) or not kinds or any(kind not in DECISION_KINDS for kind in kinds):
                raise ValueError("Decision rule has an unknown decision scope")
        if "user_directives" in data:
            from arenamcp.deck_strategy_editor import normalize_user_directives

            data["user_directives"] = normalize_user_directives(data["user_directives"], catalog)
        if "previous_user_directives" in data:
            from arenamcp.deck_strategy_editor import normalize_user_directives

            data["previous_user_directives"] = normalize_user_directives(
                data["previous_user_directives"], catalog
            )
        if "study" in data:
            from arenamcp.deck_study import validate_study

            validate_study(data["study"], catalog)
            if "study_chapters" in data:
                from arenamcp.deck_study import validate_study_chapters

                validate_study_chapters(data["study_chapters"], catalog)
        try:
            updated_at = float(data.get("strategy_updated_at") or 0.0)
        except (TypeError, ValueError):
            updated_at = 0.0
        try:
            canon_ver = int(data.get("canonical_version") or 0)
        except (TypeError, ValueError):
            canon_ver = 0
        return cls(
            data,
            catalog,
            commanders,
            identity,
            strategy_updated_at=updated_at,
            canonical_version=canon_ver,
        )

    @property
    def version(self):
        if "study" in self.data:
            return PLAYBOOK_VERSION if "study_chapters" in self.data else STUDY_PLAYBOOK_VERSION
        return LEGACY_PLAYBOOK_VERSION

    @staticmethod
    def _rule_lines(rule: dict) -> list[str]:
        return [
            f"RULE {rule['id']} ({', '.join(rule['decisions'])}; supports: {', '.join(rule['mechanisms'])})",
            f"  Usual heuristic: {rule['baseline']}",
            f"  When: {rule['when']}",
            f"  Prefer instead: {rule['prefer']}",
            f"  Unless: {rule['unless']}",
        ]

    def _window_has_sacrifice_card(self, state: dict) -> bool:
        """Whether offered options or our hand/battlefield include a sacrifice card."""
        for gid in state.get("_option_grp_ids") or ():
            if type(gid) is int and gid in self.catalog:
                if "sacrifice" in str((self.catalog[gid] or {}).get("oracle_text") or "").lower():
                    return True
        local = state.get("local_seat_id")
        if local is None:
            local = next(
                (
                    p.get("seat_id")
                    for p in state.get("players") or ()
                    if isinstance(p, dict) and p.get("is_local")
                ),
                None,
            )
        zones = state.get("zones") if isinstance(state.get("zones"), dict) else {}
        candidates: list[dict] = []
        for zone_key in ("hand", "my_hand", "battlefield"):
            raw = state.get(zone_key)
            if not isinstance(raw, list):
                raw = zones.get(zone_key)
            if not isinstance(raw, list):
                continue
            for card in raw:
                if not isinstance(card, dict):
                    continue
                if local is not None:
                    seat = card.get("controller_seat_id")
                    if seat is None:
                        seat = card.get("owner_seat_id")
                    if seat is not None and seat != local:
                        continue
                candidates.append(card)
        for card in candidates:
            oracle = str(card.get("oracle_text") or "")
            if not oracle and type(card.get("grp_id")) is int and card["grp_id"] in self.catalog:
                oracle = str((self.catalog[card["grp_id"]] or {}).get("oracle_text") or "")
            if "sacrifice" in oracle.lower():
                return True
        return False

    def decision_context(self, state: dict, *, request_type: str | None = None) -> str:
        lines, _ = self._decision_context_lines(state, request_type=request_type)
        return "\n".join(lines)

    def decision_context_parts(self, state: dict, *, request_type: str | None = None) -> tuple[str, str, str]:
        """Return original rendering, stable fields and variable fields.

        Each field remains atomic even when its free text contains newlines
        or strings resembling another field's label.
        """
        lines, core = self._decision_context_lines(state, request_type=request_type)
        return (
            "\n".join(lines),
            "\n".join(value for index, value in enumerate(lines) if index in core),
            "\n".join(value for index, value in enumerate(lines) if index not in core),
        )

    def active_user_directives(
        self,
        state: dict | None = None,
        *,
        kinds: set[str] | None = None,
        option_gids: Collection[int] | None = None,
    ) -> tuple[list[dict], list[dict]]:
        """Return ``(stable_directives, triggered_directives)`` for this state and window."""
        from arenamcp.deck_strategy_editor import is_stable_directive

        raw = (self.data or {}).get("user_directives")
        if not isinstance(raw, list) or not raw:
            return [], []

        visible_gids: set[int] = {
            int(g) for g in (option_gids or ()) if isinstance(g, int) and not isinstance(g, bool) and g > 4
        }
        has_zone_info = False
        if isinstance(state, dict):
            local = state.get("local_seat_id")
            if local is None:
                local = next(
                    (
                        p.get("seat_id")
                        for p in (state.get("players") or ())
                        if isinstance(p, dict) and p.get("is_local")
                    ),
                    None,
                )
            zones = state.get("zones") if isinstance(state.get("zones"), dict) else {}
            for zone_name in ("hand", "my_hand", "battlefield", "command", "stack", "graveyard"):
                raw_zone = state.get(zone_name)
                if not isinstance(raw_zone, list):
                    raw_zone = zones.get(zone_name)
                if not isinstance(raw_zone, list):
                    continue
                has_zone_info = True
                for card in raw_zone:
                    if not isinstance(card, dict):
                        continue
                    side = (
                        card.get("controller_seat_id")
                        if zone_name == "battlefield"
                        else card.get("owner_seat_id")
                    )
                    if side is None:
                        side = card.get("owner_seat_id")
                    if local is not None and side is not None and side != local:
                        continue
                    for key in ("grp_id", "base_grp_id"):
                        gid = card.get(key)
                        if isinstance(gid, int) and not isinstance(gid, bool) and gid > 4:
                            visible_gids.add(gid)

        opp_active_classes: set[str] = set()
        opp_has_public = False
        if isinstance(state, dict):
            from arenamcp.opponent_read import OpponentRead

            opp_active_classes.update(str(c).lower() for c in (state.get("active_threat_classes") or ()))
            opp_active_classes.update(OpponentRead().active_matchup_classes(state))
            local_seat = state.get("local_seat_id")
            if type(local_seat) is int and local_seat in (1, 2):
                from arenamcp.commentary.observations import card_identity_visible
                from arenamcp.opponent_tricks import (
                    _card_hidden,
                    _controller,
                    _int,
                    _is_ability,
                    _owner,
                    _public_zone_cards,
                )

                opp_seat = 3 - local_seat
                for z in ("command", "battlefield", "stack", "graveyard", "exile"):
                    for c in _public_zone_cards(state, z):
                        if _is_ability(c) or _card_hidden(c) or not card_identity_visible(c, z):
                            continue
                        if _int(_controller(c) if z == "battlefield" else _owner(c)) == opp_seat:
                            opp_has_public = True
                            break
                    if opp_has_public:
                        break

        stable: list[dict] = []
        triggered: list[dict] = []
        for item in raw:
            if not isinstance(item, dict) or item.get("enabled", True) is False:
                continue
            rule_text = str(item.get("rule_text") or "").strip()
            if not rule_text:
                continue
            dec_kinds = {str(k).lower() for k in (item.get("decision_kinds") or ())}
            if kinds and dec_kinds and "all" not in dec_kinds and not kinds.intersection(dec_kinds):
                # Mulligan rules still belong in mulligan windows, and general rules belong everywhere.
                if str(item.get("kind") or "").lower() != "general":
                    continue
            opp_classes = [
                str(c).strip().lower() for c in (item.get("opponent_classes") or ()) if str(c).strip()
            ]
            opp_style = str(item.get("opponent_style") or "").strip()
            is_matchup = str(item.get("kind") or "").lower() == "matchup" or bool(opp_classes or opp_style)
            if is_matchup:
                if (
                    state is not None
                    and opp_classes
                    and opp_has_public
                    and not (kinds and "mulligan" in kinds)
                ):
                    from arenamcp.opponent_read import match_deck_switches

                    matched_opp = match_deck_switches(
                        {c: {"rule": rule_text} for c in opp_classes},
                        state,
                        opp_active_classes,
                    )
                    if not matched_opp:
                        continue
                if state is None or is_stable_directive(item):
                    stable.append(item)
                else:
                    cards = {int(g) for g in (item.get("cards") or ()) if isinstance(g, int) and g > 4}
                    if not has_zone_info or not cards or bool(visible_gids & cards):
                        triggered.append(item)
                continue
            if is_stable_directive(item):
                stable.append(item)
                continue
            cards = {int(g) for g in (item.get("cards") or ()) if isinstance(g, int) and g > 4}
            if not has_zone_info or not cards or bool(visible_gids & cards):
                triggered.append(item)
        return stable, triggered

    @staticmethod
    def _directive_lines(directives: list[dict], *, heading: str) -> list[str]:
        if not directives:
            return []
        lines = [heading]
        for d in directives:
            title = str(d.get("title") or "Note").strip()
            kind = str(d.get("kind") or "general").upper()
            opp_style = str(d.get("opponent_style") or "").strip()
            vs_tag = f" (vs {opp_style})" if opp_style else ""
            cards = [str(c) for c in (d.get("card_names") or ()) if str(c).strip()]
            card_tag = f" [cards: {', '.join(cards)}]" if cards else ""
            lines.append(f"  - [{kind}] {title}{vs_tag}{card_tag}: {str(d.get('rule_text') or '').strip()}")
        return lines

    def _decision_context_lines(self, state: dict, *, request_type: str | None = None):
        """Keep the relevant learned exceptions close to the immediate choice.

        ``request_type``: the pending request's type when the caller knows it
        (a typed decision), e.g. "SelectTargets". Rules whose scope matches
        none of the window's kinds are left out; a window no hint classifies
        gets every rule.
        """
        context = state.get("decision_context") or {}
        from arenamcp.coaching_hooks import live_request_info

        request = " ".join(
            str(value)
            for value in (
                context.get("type"),
                context.get("context"),
                state.get("pending_decision"),
                live_request_info(state).get("request_type"),
                (state.get("turn") or {}).get("phase"),
            )
        ).lower()
        kinds = {kind for needle, kind in _DECISION_HINTS if needle in request}
        if not kinds:
            # Player.log's "actions_available" / "assign_damage" and the typed
            # request ("SelectTargets") classify a window nothing above did:
            # 2026-10-18 an upkeep or end-step priority window matched no hint
            # and every rule was sent.
            flat = f"{request} {request_type or ''}".lower().replace("_", "")
            kinds = {kind for needle, kind in _DECISION_HINTS + _REQUEST_HINTS if needle in flat}
        if "combat" in kinds:
            # Trading a body changes the same resources as sacrifices and
            # recovery choices, though the actual trigger events still differ.
            kinds.update(("sacrifice", "commander_zone"))
        if (
            "development" in kinds or str(request_type or "").lower() == "actionsavailable"
        ) and self._window_has_sacrifice_card(state):
            kinds.add("sacrifice")
        if "commander" in str(request_type or "").lower() or context.get("commander_return"):
            kinds.add("commander_zone")
        if "study" in self.data:
            return self._studied_decision_context_lines(
                state, kinds=kinds, context=context, request_type=request_type
            )
        rules = [
            rule
            for rule in self.data["decision_rules"]
            if not kinds or "all" in rule["decisions"] or kinds.intersection(rule["decisions"])
        ]
        lines = [
            "DECK DECISION RULES FOR THIS WINDOW (conditional, not automatic overrides):",
            f"Primary plan: {self.data['primary_plan']}",
            f"Backup plan: {self.data['backup_plan']}",
            "Check their conditions against the live state. Compare the strongest alternative; "
            "explain which rule applies or which constraint defeats it. Mechanical combat scores "
            "omit trigger/recovery value. Do not reduce these decisions to generic token/body value.",
        ]
        # Indices refer to complete rendered fields, never text line prefixes.
        core_indices = set(range(len(lines)))
        stable_dirs, triggered_dirs = self.active_user_directives(
            state,
            kinds=kinds or None,
            option_gids=state.get("_option_grp_ids") or (),
        )
        for line in self._directive_lines(
            stable_dirs, heading="PLAYER STRATEGY DIRECTIVES (highest priority when legal):"
        ):
            core_indices.add(len(lines))
            lines.append(line)
        casts_by_card = state.get("commander_casts") or {}
        for gid in self.commanders:
            card = self.catalog[gid]
            casts = casts_by_card.get(gid, casts_by_card.get(str(gid)))
            tax = (
                f"{{{2 * casts}}} ({casts} prior command-zone casts)"
                if isinstance(casts, int) and not isinstance(casts, bool) and casts >= 0
                else "UNKNOWN; do not assume zero"
            )
            lines.append(
                f"Live commander recovery cost — {card.get('name', 'Unknown')} [grp:{gid}]: "
                f"printed {card.get('mana_cost') or 'UNKNOWN'} plus commander tax {tax}. "
                "Other cost modifiers and Arena's current payable options still apply."
            )
        for policy in self.data["commanders"]:
            core_indices.add(len(lines))
            lines.append(
                f"Commander policy [grp:{policy['card']}]: {policy['preserve_or_reuse']} "
                f"Constraints: {policy['constraints']}"
            )
        for rule in rules:
            lines.extend(self._rule_lines(rule))
        linked = {mid for rule in rules for mid in rule["mechanisms"]}
        for mechanism in self.data["mechanisms"]:
            if mechanism["id"] in linked:
                lines.append(
                    f"Mechanism {mechanism['id']}: {mechanism['effect']} "
                    f"Requires: {'; '.join(mechanism['requires'])}. "
                    f"Avoid: {'; '.join(mechanism['avoid'])}."
                )
        lines.extend(
            self._directive_lines(
                triggered_dirs,
                heading="PLAYER CARD-SPECIFIC DIRECTIVES LIVE NOW (highest priority when legal):",
            )
        )
        if "mulligan" in kinds:
            from arenamcp.mulligan_policy import free_mulligans_from_state, mulligans_from_state

            free = free_mulligans_from_state(state)
            taken = mulligans_from_state(state)
            lines.append(
                "LIVE MULLIGAN COST OVERRIDE: "
                f"explicitly granted free mulligans={free}; "
                f"redraws already taken={taken if taken is not None else 'UNKNOWN'}. "
                "A deck playbook or Brawl format label cannot grant a free mulligan. "
                "Ignore any cached rule claiming one without current explicit evidence."
            )
            if taken is not None:
                bottom = max(0, taken - free)
                lines.append(
                    f"Keeping this London hand bottoms {bottom} and keeps {max(0, 7 - bottom)} "
                    "of the seven shown cards; Arena's actual bottom request remains authoritative."
                )
        return lines, core_indices

    @staticmethod
    def _concise_study_plan(text: str, limit: int = 220) -> str:
        """Trim verbose legacy prose to one sentence inside studied decision headers."""
        cleaned = " ".join(str(text or "").split())
        if len(cleaned) <= limit:
            return cleaned
        first = re.split(r"(?<=[.!?])\s+", cleaned, maxsplit=1)[0].strip()
        if len(first) <= limit:
            return first
        clipped = first[: limit - 3].rsplit(" ", 1)[0].rstrip(",;:-")
        return f"{clipped or first[: limit - 3]}..."

    def _studied_decision_context_lines(
        self,
        state: dict,
        *,
        kinds: set[str],
        context: dict,
        request_type: str | None = None,
    ) -> tuple[list[str], set[int]]:
        """State-driven compact decision rules when a complete G2 study is attached (G4)."""
        from arenamcp.opponent_read import OpponentRead
        from arenamcp.synergy_tracker import (
            entries_from_playbook,
            evaluate_synergies,
            tutor_missing_piece_hints,
        )

        lines = [
            "DECK DECISION RULES FOR THIS WINDOW (conditional, not automatic overrides):",
            f"Primary plan: {self._concise_study_plan(self.data['primary_plan'])}",
            f"Backup plan: {self._concise_study_plan(self.data['backup_plan'])}",
        ]
        core_indices = set(range(len(lines)))
        option_gids = [gid for gid in (state.get("_option_grp_ids") or ()) if type(gid) is int and gid > 4]
        stable_dirs, triggered_dirs = self.active_user_directives(
            state,
            kinds=kinds or None,
            option_gids=option_gids,
        )
        for line in self._directive_lines(
            stable_dirs, heading="PLAYER STRATEGY DIRECTIVES (highest priority when legal):"
        ):
            core_indices.add(len(lines))
            lines.append(line)
        for policy in self.data["commanders"]:
            core_indices.add(len(lines))
            lines.append(
                f"Commander policy [grp:{policy['card']}]: "
                f"{self._concise_study_plan(policy['preserve_or_reuse'])}"
            )

        entries = entries_from_playbook(self, deck_cards=state.get("deck_cards") or ())
        snap = evaluate_synergies(entries, state, catalog=self.catalog)
        if snap.live:
            live_parts = [
                f"{item['id']} ({', '.join(item['names'])}): {item['outcome']}" for item in snap.live[:4]
            ]
            lines.append("Live synergies: " + "; ".join(live_parts))
        if snap.one_step_away:
            step_parts = []
            for item in snap.one_step_away[:4]:
                missing = item.get("missing_names") or ()
                if missing:
                    copies = int(item.get("copies_in_library") or 0)
                    need_tag = f"missing {', '.join(missing)} ({copies} in library)"
                else:
                    need_tag = f"needs +{int(item.get('mana_shortfall') or 0)} mana"
                    if int(item.get("turn_wait") or 0) > 0:
                        need_tag += f", wait {item['turn_wait']} turn(s)"
                step_parts.append(f"{' + '.join(item['names'])} [{need_tag}]")
            lines.append("One step away: " + "; ".join(step_parts))
        if not snap.live and not snap.one_step_away:
            matched_rules = [
                rule
                for rule in self.data.get("decision_rules") or ()
                if not kinds or "all" in rule["decisions"] or kinds.intersection(rule["decisions"])
            ]
            for rule in matched_rules[:3]:
                lines.extend(self._rule_lines(rule))

        lines.extend(
            self._directive_lines(
                triggered_dirs,
                heading="PLAYER CARD-SPECIFIC DIRECTIVES LIVE NOW (highest priority when legal):",
            )
        )
        option_set = set(option_gids)
        study_cards_raw = (self.data.get("study") or {}).get("cards")
        cards_by_gid: dict[int, dict] = {}
        if isinstance(study_cards_raw, list):
            for row in study_cards_raw:
                if isinstance(row, dict) and type(row.get("card")) is int:
                    cards_by_gid[row["card"]] = row
        elif isinstance(study_cards_raw, dict):
            for key, row in study_cards_raw.items():
                if isinstance(row, dict) and str(key).isdigit():
                    cards_by_gid[int(key)] = row

        for gid in option_gids:
            card_entry = cards_by_gid.get(gid)
            if card_entry is None:
                continue
            play_adv = str((card_entry.get("play") or {}).get("advice") or "").strip()
            hold_adv = str((card_entry.get("hold") or {}).get("advice") or "").strip()
            avoid_adv = str((card_entry.get("avoid") or {}).get("advice") or "").strip()
            lines.append(
                f"Option role [grp:{gid}] ({card_entry.get('role', '')}): "
                f"play — {play_adv}; hold — {hold_adv}; avoid — {avoid_adv}"
            )

        def _has_public_opp_cards() -> bool:
            local = state.get("local_seat_id")
            if type(local) is not int or local not in (1, 2):
                return False
            opp = 3 - local
            from arenamcp.commentary.observations import card_identity_visible
            from arenamcp.opponent_tricks import (
                _card_hidden,
                _controller,
                _int,
                _is_ability,
                _owner,
                _public_zone_cards,
            )

            for z in ("command", "battlefield", "stack", "graveyard", "exile"):
                for c in _public_zone_cards(state, z):
                    if _is_ability(c) or _card_hidden(c) or not card_identity_visible(c, z):
                        continue
                    seat = _int(_controller(c) if z == "battlefield" else _owner(c))
                    if seat == opp:
                        return True
            return False

        chapters = self.data.get("study_chapters")
        if isinstance(chapters, dict):
            seq_count = 0
            seq_block = chapters.get("sequencing")
            seq_rules = seq_block.get("sequencing") if isinstance(seq_block, dict) else seq_block
            for seq in seq_rules or ():
                if not isinstance(seq, dict):
                    continue
                touched = {
                    int(g) for g in (*(seq.get("before") or ()), *(seq.get("after") or ())) if type(g) is int
                }
                if option_set and not (option_set & touched):
                    continue
                lines.append(f"Sequencing ({seq.get('turn_window', '')}): {seq.get('why', '')}")
                seq_count += 1
                if seq_count >= 3:
                    break

            switches = chapters.get("switches")
            if isinstance(switches, dict) and switches:
                from arenamcp.opponent_read import match_deck_switches

                reader = OpponentRead()
                active_classes = set(state.get("active_threat_classes") or ())
                active_classes.update(reader.active_matchup_classes(state))
                matched_keys = match_deck_switches(switches, state, active_classes)
                if matched_keys:
                    for sw_key in matched_keys:
                        sw = switches.get(sw_key)
                        if isinstance(sw, dict):
                            lines.append(self.format_switch_line(sw_key, sw))
                elif _has_public_opp_cards():
                    shown = 0
                    for sw_key, sw in switches.items():
                        if not isinstance(sw, dict):
                            continue
                        lines.append(
                            self.format_switch_line(
                                sw_key, sw, prefix="Matchup guidance (apply if opponent matches)"
                            )
                        )
                        shown += 1
                        if shown >= 4:
                            break

            empirical = chapters.get("empirical_fleet_addendum")
            if isinstance(empirical, dict):
                emp_bullets = [
                    str(b).strip()
                    for b in (empirical.get("bullets") or ())
                    if isinstance(b, str) and b.strip()
                ]
                for b in emp_bullets[:3]:
                    lines.append(f"Fleet empirical note: {b}")

        lines.extend(tutor_missing_piece_hints(snap, state, request_type=request_type))

        relevant_gids = set(option_gids)
        for zone_name in ("command", "battlefield"):
            for card in state.get(zone_name) or (state.get("zones") or {}).get(zone_name) or ():
                if isinstance(card, dict) and type(card.get("grp_id")) is int:
                    relevant_gids.add(card["grp_id"])
        casts_by_card = state.get("commander_casts") or {}
        for gid in self.commanders:
            if gid not in relevant_gids and not context.get("commander_return"):
                continue
            card = self.catalog.get(gid) or {}
            casts = casts_by_card.get(gid, casts_by_card.get(str(gid)))
            tax = (
                f"{{{2 * casts}}} ({casts} prior casts)"
                if isinstance(casts, int) and not isinstance(casts, bool) and casts >= 0
                else "UNKNOWN"
            )
            lines.append(
                f"Live commander recovery cost — {card.get('name', 'Unknown')} [grp:{gid}]: "
                f"printed {card.get('mana_cost') or 'UNKNOWN'} + tax {tax}."
            )

        if "mulligan" in kinds:
            from arenamcp.mulligan_policy import free_mulligans_from_state, mulligans_from_state

            free = free_mulligans_from_state(state)
            taken = mulligans_from_state(state)
            lines.append(
                "LIVE MULLIGAN COST OVERRIDE: "
                f"explicitly granted free mulligans={free}; "
                f"redraws already taken={taken if taken is not None else 'UNKNOWN'}. "
                "A deck playbook or Brawl format label cannot grant a free mulligan. "
                "Ignore any cached rule claiming one without current explicit evidence."
            )
            if taken is not None:
                bottom = max(0, taken - free)
                lines.append(
                    f"Keeping this London hand bottoms {bottom} and keeps {max(0, 7 - bottom)} "
                    "of the seven shown cards; Arena's actual bottom request remains authoritative."
                )
        return lines, core_indices

    def resolve_switch_card_names(self, gids: Any) -> list[str]:
        """Resolve switch card IDs to unique human-readable card names via ``self.catalog``."""
        names: list[str] = []
        seen: set[str] = set()
        for raw_gid in gids or ():
            try:
                gid = int(raw_gid)
            except (TypeError, ValueError):
                continue
            card = self.catalog.get(gid) or {}
            cname = str(card.get("name") or "").strip()
            if cname and cname not in seen:
                seen.add(cname)
                names.append(cname)
        return names

    def format_switch_line(
        self,
        sw_key: str,
        sw: dict[str, Any],
        *,
        prefix: str = "Switch",
    ) -> str:
        """Render a matchup switch with posture, rule, and resolved card priorities."""
        posture = str(sw.get("posture") or "").strip()
        rule = str(sw.get("rule") or "").strip()
        header = f"{prefix} ({sw_key} — {posture}): {rule}" if posture else f"{prefix} ({sw_key}): {rule}"
        card_bits: list[str] = []
        for field_name, label in (
            ("prioritize", "Prioritize"),
            ("hold_up", "Hold up"),
            ("trim_or_delay", "Delay"),
        ):
            names = self.resolve_switch_card_names(sw.get(field_name))
            if names:
                card_bits.append(f"{label}: {', '.join(names[:4])}")
        if card_bits:
            return f"{header} [{' | '.join(card_bits)}]"
        return header

    def render(self, *, omit_oracle_for: Collection[int] = ()) -> str:
        """The full playbook text.

        ``omit_oracle_for``: cards whose rules the prompt already quotes (the
        deck reference's seen cards); their evidence lines collapse to a
        pointer so the rules are not sent twice. A card cited by several
        mechanisms is quoted under the first one and pointed to after that.
        """
        lines, _ = self._render_lines(omit_oracle_for=omit_oracle_for)
        return "\n".join(lines)

    def render_parts(self, *, omit_oracle_for: Collection[int] = ()) -> tuple[str, str, str]:
        """Return full rendering, invariant core fields, and variable mechanism fields."""
        lines, core = self._render_lines(omit_oracle_for=omit_oracle_for)
        return (
            "\n".join(lines),
            "\n".join(value for index, value in enumerate(lines) if index in core),
            "\n".join(value for index, value in enumerate(lines) if index not in core),
        )

    def _render_lines(self, *, omit_oracle_for: Collection[int] = ()) -> tuple[list[str], set[int]]:
        """Render full playbook lines alongside indices independent of ``omit_oracle_for``."""
        from arenamcp.match_context import plain_rule, unique_abilities

        omit = {int(gid) for gid in omit_oracle_for}
        quoted_above: dict[int, set[str]] = {}

        def name(gid):
            return f"{self.catalog[gid].get('name', 'Unknown')} [grp:{gid}]"

        def cited(gid, numbers):
            # Arena's card data repeats each ability in up to three markup
            # variants; a cited rule that repeats an earlier one is dropped.
            rules = oracle_rules(self.catalog[gid])
            texts = [plain_rule(rules[number - 1]) for number in numbers]
            return [(numbers[index], texts[index]) for index in unique_abilities(texts)]

        def evidence_lines(mechanism):
            # One line per card (its cited rules in order), not one per rule:
            # the 2026-10-10 Brawl playbook spent 7k chars repeating names.
            by_card: dict[int, list[int]] = {}
            for e in mechanism["evidence"]:
                by_card.setdefault(e["card"], []).append(e["rule"])
            for gid, numbers in by_card.items():
                rules = cited(gid, numbers)
                listed = ", ".join(str(number) for number, _ in rules)
                if gid in omit:
                    yield f"  Oracle — {name(gid)}, rule {listed}: quoted in the deck reference"
                    continue
                seen = quoted_above.setdefault(gid, set())
                new = [(number, rule) for number, rule in rules if rule not in seen]
                if not new:
                    yield f"  Oracle — {name(gid)}, rule {listed}: quoted above"
                    continue
                seen.update(rule for _, rule in new)
                text = "; ".join(f"rule {number}: {rule}" for number, rule in new)
                earlier = len(new) < len(rules)
                yield f"  Oracle — {name(gid)}: {text}" + (
                    "; its other cited rules are quoted above" if earlier else ""
                )

        data = self.data
        lines = [
            f"DECK PLAYBOOK v{self.version}: {data['archetype']}",
            "Model-derived strategy; quoted Oracle text and live state govern its conditions.",
            f"Primary plan: {data['primary_plan']}",
            f"Backup plan: {data['backup_plan']}",
        ]
        stable_dirs, triggered_dirs = self.active_user_directives()
        lines.extend(
            self._directive_lines(
                stable_dirs + triggered_dirs,
                heading="PLAYER PILOT NOTES (highest priority deck strategy rules):",
            )
        )
        for policy in data["commanders"]:
            lines += [
                f"COMMANDER {name(policy['card'])}",
                f"  Deploy: {policy['deployment']}",
                f"  Ongoing value after entry: {policy['ongoing_value']}",
                f"  Replay value / losses: {policy['replay_value']}",
                *(
                    f"  Resource comparison {key}: {value}"
                    for key, value in policy["resource_comparison"].items()
                ),
                f"  Preserve/reuse: {policy['preserve_or_reuse']}",
                f"  Constraints: {policy['constraints']}",
            ]
        for rule in data["decision_rules"]:
            lines.extend(self._rule_lines(rule))
        mech_start = len(lines)
        for mechanism in data["mechanisms"]:
            lines.append(f"MECHANISM {mechanism['id']}: {mechanism['effect']}")
            lines.extend(f"  Requires: {item}" for item in mechanism["requires"])
            lines.extend(f"  Avoid: {item}" for item in mechanism["avoid"])
            lines.extend(evidence_lines(mechanism))
        mech_end = len(lines)
        lines.extend(
            f"{phase.title()}: {data['phases'][phase]}" for phase in ("early", "mid", "late", "recovery")
        )
        chapters = data.get("study_chapters")
        if isinstance(chapters, dict):
            seq_block = chapters.get("sequencing")
            if isinstance(seq_block, dict):
                mull_note = str(seq_block.get("mulligan") or "").strip()
                rec_note = str(seq_block.get("recovery") or "").strip()
                if mull_note:
                    lines.append(f"Study mulligan plan: {self._concise_study_plan(mull_note, 260)}")
                if rec_note:
                    lines.append(f"Study recovery plan: {self._concise_study_plan(rec_note, 260)}")
            switches = chapters.get("switches")
            if isinstance(switches, dict) and switches:
                lines.append(
                    "MATCHUP PLANS (adapt role, threats, holds and sequencing to opponent's playstyle):"
                )
                for sw_key, sw in switches.items():
                    if isinstance(sw, dict):
                        lines.append("  " + self.format_switch_line(sw_key, sw))
        lines.append("KEY CARD ROLES (conditional on the mechanisms and current state):")
        lines.extend(
            f"  {name(gid)}: {data['card_roles'][str(gid)]}"
            for gid in sorted(int(gid) for gid in data["card_roles"])
        )
        core_indices = set(range(mech_start)) | set(range(mech_end, len(lines)))
        return lines, core_indices

    def export(self, *, include_study: bool = True) -> dict:
        data = (
            self.data
            if include_study
            else {key: value for key, value in self.data.items() if key not in ("study", "study_chapters")}
        )
        payload = {
            "version": self.version if include_study else LEGACY_PLAYBOOK_VERSION,
            "identity": self.identity,
            "data": data,
            "catalog": self.catalog,
            "commanders": self.commanders,
        }
        if self.arena_deck_id:
            payload["arena_deck_id"] = self.arena_deck_id
        if self.strategy_updated_at:
            payload["strategy_updated_at"] = self.strategy_updated_at
        if self.canonical_version:
            payload["canonical_version"] = self.canonical_version
        return payload

    def with_current_study(self, study, chapters=None):
        from arenamcp.deck_study import (
            current_study_sources_match,
            validate_study,
            validate_study_chapters,
        )

        target_chapters = chapters if chapters is not None else self.data.get("study_chapters")
        try:
            if current_study_sources_match(self.catalog):
                validate_study(study, self.catalog)
                if target_chapters is not None:
                    validate_study_chapters(target_chapters, self.catalog)
                if self.data.get("study") is study and self.data.get("study_chapters") is target_chapters:
                    return self
                new_data = {**self.data, "study": study}
                if target_chapters is not None:
                    new_data["study_chapters"] = target_chapters
                return replace(self, data=new_data)
        except (ValueError, TypeError, KeyError, OSError):
            # The validated legacy playbook remains available without inference.
            pass
        data = {key: value for key, value in self.data.items() if key not in ("study", "study_chapters")}
        return replace(self, data=data, study_withheld=True)

    @classmethod
    def restore(cls, saved: dict, state: dict):
        data = saved.get("data")
        if not isinstance(data, dict):
            raise ValueError("Deck playbook has no content")
        if "study" in data:
            version = PLAYBOOK_VERSION if "study_chapters" in data else STUDY_PLAYBOOK_VERSION
        else:
            version = LEGACY_PLAYBOOK_VERSION
        if (
            type(saved.get("version")) is not int
            or saved["version"] != version
            or saved.get("identity") != deck_identity(state)
        ):
            raise ValueError("Deck playbook version or deck/commander identity changed")
        catalog = {int(gid): card for gid, card in saved["catalog"].items()}
        expected = set(state.get("deck_cards") or []) | set(commander_ids(state))
        if not expected or set(catalog) != expected:
            raise ValueError("Saved playbook catalog differs from the current deck")
        legacy = {key: value for key, value in data.items() if key not in ("study", "study_chapters")}
        book = cls.parse(json.dumps(legacy), catalog, commander_ids(state), saved["identity"])
        book = book.with_current_study(data["study"], data.get("study_chapters")) if "study" in data else book
        arena_deck_id = str(saved.get("arena_deck_id") or "")
        try:
            updated_at = float(saved.get("strategy_updated_at") or data.get("strategy_updated_at") or 0.0)
        except (TypeError, ValueError):
            updated_at = 0.0
        try:
            canon_ver = int(saved.get("canonical_version") or data.get("canonical_version") or 0)
        except (TypeError, ValueError):
            canon_ver = 0
        if arena_deck_id or updated_at or canon_ver:
            book = replace(
                book,
                arena_deck_id=arena_deck_id,
                strategy_updated_at=updated_at or book.strategy_updated_at,
                canonical_version=canon_ver or book.canonical_version,
            )
        return book


DECISION_KINDS = {
    "combat",
    "sacrifice",
    "discard",
    "development",
    "mana",
    "targeting",
    "tutor",
    "commander_zone",
    "mulligan",
    "all",
}
_DECISION_HINTS = (
    ("combat", "combat"),
    ("attack", "combat"),
    ("block", "combat"),
    ("sacrifice", "sacrifice"),
    ("discard", "discard"),
    ("main", "development"),
    ("actionsavailable", "development"),
    ("mana", "mana"),
    ("pay", "mana"),
    ("target", "targeting"),
    ("search", "tutor"),
    ("mulligan", "mulligan"),
)
# Request names (underscores removed) that only classify a window the hints above left open.
_REQUEST_HINTS = (
    ("assigndamage", "combat"),
    ("distribut", "targeting"),
)
