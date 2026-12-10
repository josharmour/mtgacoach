"""Strategy, playbook validation, and coaching notes for the 91-Mountain Laelia Brawl list."""

import re

from arenamcp.deck_strategy import commander_ids, deck_identity

_DECK = "707b787427d782f34c18013695301a1dc5abb2780cc6ac8deb91b9bcead6edab"
_LAELIA = 83081
_FAVOR = 87300
_DISCOVERY = 87291


def is_laelia_list(state):
    return _LAELIA in commander_ids(state) and deck_identity(state) == _DECK


def analysis_note(identity):
    if identity != _DECK:
        return ""
    return (
        "Starting-list facts: 92/99 lands (92.9%): 91 Mountains and Hidden Volcano. "
        "Cascade and discover exile cards one at a time. Laelia gets one counter per card exiled, "
        "even when no eligible spell remains. An Appraiser cast can discover Favor if it is still "
        "in the library. Once Favor enchants Laelia its own discover 3 has no eligible card in "
        "this list. Its trample and counters convert into combat damage after blockers. "
        "The attack trigger's play permission uses normal costs and land drops."
    )


def validate_generated_plan(playbook):
    """Reject land-density or single-trigger misconceptions for cascade/discover Laelia."""
    if playbook.identity != _DECK:
        return
    data = playbook.data
    claims = [data.get(key, "") for key in ("primary_plan", "backup_plan", "spoken_summary", "archetype")]
    claims.extend(data.get("phases", {}).values())
    claims.extend(data.get("card_roles", {}).values())
    claims.extend(m.get("effect", "") for m in data.get("mechanisms", []))
    claims.extend(r.get("prefer", "") for r in data.get("decision_rules", []))
    for claim in claims:
        if re.search(r"(?i)(?:~?10(?:\.0)?%\s+land(?:s| density)?|land density (?:is |of )?~?10%)", claim):
            raise ValueError(analysis_note(playbook.identity))
        if re.search(
            r"(?i)(?:cascade|discover) (?:revealing|exiling) (?:five|multiple|several|\d+) cards (?:is|as|gives) (?:only )?(?:one|a single) trigger",
            claim,
        ):
            raise ValueError(analysis_note(playbook.identity))


def priority_note(decision, state):
    if decision.request_type != "ActionsAvailable" or not is_laelia_list(state):
        return ""
    return (
        "Laelia list: 91 Mountains and Hidden Volcano in the 99-card main deck. With Laelia present, "
        "each card exiled by cascade or discover triggers a counter, even if there is no spell hit. "
        "Before passing Main1, compare a payable discover/cascade spell or Hidden Volcano's offered "
        "discover activation against this attack. Favor on Laelia gives trample and discovers through "
        "the entire remaining library. Daring Discovery can choose zero to three blockers. "
        "Without Laelia, check her offered command-zone cast before spending an enabler. "
        "Account for removal, countermagic, blockers and survival. Use Arena's confirmed payable option."
    )
