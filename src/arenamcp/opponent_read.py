"""Opponent strategy hypotheses from identified, opponent-owned public cards."""

from __future__ import annotations

import re
from collections import OrderedDict
from functools import lru_cache
from threading import Lock
from typing import Any

from arenamcp.card_facts.reviewed_notes import corpus, reviewed_print
from arenamcp.card_facts.source_identity import legacy_lookup_hash
from arenamcp.commentary.card_annotations import annotation_digest
from arenamcp.commentary.observations import card_identity_visible, generated_or_changed_print

_PUBLIC_ZONES = ("command", "battlefield", "stack", "graveyard", "exile")


def _public_cards(zones, seat):
    for zone in _PUBLIC_ZONES:
        cards = zones.get(zone)
        if not isinstance(cards, (tuple, list)):
            continue
        for card in cards:
            if (
                isinstance(card, dict)
                and type(card.get("owner_seat_id")) is int
                and card["owner_seat_id"] == seat
                and type(card.get("controller_seat_id")) is int
                and card["controller_seat_id"] == seat
                and type(card.get("grp_id")) is int
                and card["grp_id"] > 0
                and card_identity_visible(card, zone)
                and card.get("object_kind") == "CARD"
                and not generated_or_changed_print(card)
            ):
                yield zone, card


def mark_public_native_prints(state):
    """Bind both players’ public cards to complete locally cached Arena prints."""
    from arenamcp.card_db import initialized_card_database

    local, zones = state.get("local_seat_id"), state.get("zones")
    if type(local) is not int or local not in (1, 2) or not isinstance(zones, dict):
        return
    cards = [card for seat in (local, 3 - local) for _, card in _public_cards(zones, seat)]
    for card in cards:
        card.pop("public_native_print", None)
    if not cards:
        return
    db = initialized_card_database()
    native = db.get_raw_mtgadb() if db is not None else None
    if native is None:
        return
    prints = native.cached_cards({card["grp_id"] for card in cards})
    for card in cards:
        gid = card["grp_id"]
        printed = prints.get(gid)
        if (
            printed is None
            or printed.grp_id != gid
            or printed.is_token
            or printed.linked_face_ids
            or not printed.oracle_text
            or "Basic Land" in printed.type_line
            or not all(
                card.get(k) == getattr(printed, k) for k in ("name", "type_line", "oracle_text", "mana_cost")
            )
        ):
            continue
        digest = legacy_lookup_hash(card)
        if digest:
            card["public_native_print"] = f"{gid}:{digest}"


_MANA_ABILITY = re.compile(
    r"\(?\{o?t\}: add (?:\{o?[wubrgc]\}(?:(?:, |,? or )\{o?[wubrgc]\})*"
    r"|one mana of any color(?: in your commander's color identity)?)\.\)?",
    re.I,
)


_MANA_LAND_ENTRY = re.compile(
    r"this land enters(?: the battlefield)? tapped(?: unless you control (?:"
    r"(?:two or fewer|two or more) other lands|(?:a|an) (?:plains|island|swamp|mountain|forest)"
    r" or (?:a |an )?(?:plains|island|swamp|mountain|forest)))?\.",
    re.I,
)


@lru_cache(maxsize=512)
def _only_fixes_mana(type_line, rules):
    """Recognize complete mana-only land text. Other abilities keep their place in the read."""
    from arenamcp.opening_fetches import FETCH, SHOCK

    if str(type_line or "").lower().partition("—")[0].strip() not in {"land", "legendary land"}:
        return False
    if FETCH.fullmatch(rules):
        return True
    mana_text = _MANA_LAND_ENTRY.sub("", SHOCK.sub("", rules)).strip()
    return bool(
        mana_text and _MANA_ABILITY.search(mana_text) and not _MANA_ABILITY.sub("", mana_text).strip()
    )


class OpponentRead:
    """Keep first public sightings, scoped to a game and local seat.

    A late planning worker can read an older board. Only sightings at or before
    that board's sequence are evidence, even when a newer reveal arrived first.
    """

    def __init__(self):
        self._games = OrderedDict()
        self._printed_cards = OrderedDict()
        self._tempo = OrderedDict()
        self._lock = Lock()

    def observation_facts(self, observation):
        return self._facts(
            observation.public_state,
            observation.epoch.match_id,
            observation.epoch.game_number,
            observation.source_sequence,
        )

    def plan_block(self, state):
        if not isinstance(state, dict):
            return ""
        facts = self._facts(
            state, state.get("match_id"), state.get("game_number"), state.get("commentary_source_sequence")
        )
        if not facts:
            return ""
        lines = [
            "  Opponent plan inferences from public cards. Use these possibilities when weighing which threats to answer."
        ]
        visible = list(facts.values())
        # The two most recent native prints can change the read even when four
        # older, curated hypotheses already exist. Keep the strongest reviewed
        # hypotheses and reserve one of the four slots for the new evidence.
        selected = visible[:4]
        newest = next((fact for fact in visible if fact["kind"] == "opponent_revealed_rules"), None)
        if newest is not None and newest not in selected:
            selected[-1] = newest
        for fact in selected:
            names = ", ".join(item["name"] for item in fact["evidence"])
            if fact["kind"] == "opponent_revealed_rules":
                lines.append(
                    "    What plan, if any, do these public sightings suggest? Cite the cards and keep any inference conditional."
                )
            lines.append(f"    Evidence ({names}): {fact['text']}")
        return "\n".join(lines)

    def _facts(self, state, match, game, seq):
        local = state.get("local_seat_id")
        if (
            not isinstance(match, str)
            or not match.strip()
            or type(game) is not int
            or game < 1
            or type(local) is not int
            or local not in (1, 2)
            or type(seq) is not int
            or seq < 0
        ):
            return {}
        opponent = 3 - local
        zones = state.get("zones")
        if not isinstance(zones, dict):
            zones = state
        current = {}
        for zone, card in _public_cards(zones, opponent):
            printed = reviewed_print(card)
            if printed:
                current[printed.name] = (seq, card["grp_id"], zone, None)
                continue
            receipt = card.get("public_native_print")
            if not isinstance(receipt, str):
                continue
            digest = legacy_lookup_hash(card)
            if digest and receipt == f"{card['grp_id']}:{digest}":
                from arenamcp.match_context import oracle_lines

                rules = " ".join(oracle_lines(card["oracle_text"]))
                if rules and len(rules) <= 620:
                    meta = {
                        "name": card["name"],
                        "mana_cost": card.get("mana_cost") or "",
                        "type_line": card.get("type_line") or "",
                        "oracle_text": card.get("oracle_text") or "",
                    }
                    with self._lock:
                        self._printed_cards[(card["grp_id"], digest)] = meta
                        self._printed_cards.move_to_end((card["grp_id"], digest))
                        if len(self._printed_cards) > 512:
                            self._printed_cards.popitem(last=False)
                    current.setdefault(
                        (card["grp_id"], digest),
                        (
                            seq,
                            card["grp_id"],
                            zone,
                            (card["name"], rules, _only_fixes_mana(card.get("type_line"), rules)),
                        ),
                    )
        epoch = (match, game, local)
        with self._lock:
            seen, first_command = self._games.setdefault(epoch, ({}, {}))
            for name, sighting in current.items():
                if sighting[2] == "command" and sighting[3] is not None:
                    first_command[name] = min(seq, first_command.get(name, seq))
                if name not in seen or sighting[0] < seen[name][0]:
                    seen[name] = sighting
            if len(seen) > 256:
                oldest = sorted(seen, key=lambda k: seen[k][0])[: len(seen) - 256]
                for key in oldest:
                    del seen[key]
                    first_command.pop(key, None)
            self._games.move_to_end(epoch)
            if len(self._games) > 4:
                self._games.popitem(last=False)
            evidence = {name: sight for name, sight in seen.items() if sight[0] <= seq}
            command_times = {key: when for key, when in first_command.items() if when <= seq}
            ordered_printed = {
                key: dict(self._printed_cards[key])
                for key, value in evidence.items()
                if value[3] is not None and key in self._printed_cards
            }
        reviewed = {key: value for key, value in evidence.items() if value[3] is None}
        facts = _inferences(reviewed, opponent)
        # Ask about the newest public evidence, including a permanent that left
        # play. Observed rules are context for inference, never a scripted call.
        ordered = sorted(
            ((key, value) for key, value in evidence.items() if value[3] is not None),
            key=lambda item: (-item[1][0], item[0]),
        )
        # In Brawl the opening command-zone print can explain why two much
        # later spells belong together. Retain its observed rules, even after
        # the card moves. A sighting alone doesn't establish commander status.
        command = [row for row in ordered if row[0] in command_times]
        # A second real card can occupy the same command zone. Favor cards
        # actually visible in this snapshot before previously seen cards.
        command.sort(key=lambda row: not (row[0] in current and current[row[0]][2] == "command"))
        others = [row for row in ordered if row[0] not in command_times]
        # Always show the latest reveal. For the companion slot prefer a
        # strategic ability or spell over a second plain mana source.
        recent = others[:1]
        if len(others) > 1:
            recent.append(next((row for row in others[1:] if not row[1][3][2]), others[1]))
        selected = {key for key, _ in command[:2] + recent}
        observed = [row for row in ordered if row[0] in selected]
        facts.update(self._card_facts_inferences(ordered, evidence, opponent, ordered_printed))
        if observed:
            references, rules = [], []
            for (gid, digest), (when, _, zone, (name, text, _)) in observed:
                if (gid, digest) in command_times:
                    when, zone = command_times[gid, digest], "command"
                references.append(
                    dict(name=name, grp_id=gid, rules_hash=digest, observed_zone=zone, source_sequence=when)
                )
                zone_note = " (seen in opposing command zone)" if zone == "command" else ""
                rules.append(f"{name}{zone_note}: {text}")
            facts["state:opponent_read:observed:" + ":".join(str(ref["grp_id"]) for ref in references)] = {
                "kind": "opponent_revealed_rules",
                "source": "native_public_prints",
                "visibility": "public",
                "opponent_seat": opponent,
                "text": " ".join(rules),
                "evidence": references,
            }
        return facts

    @staticmethod
    def _card_facts_inferences(ordered, seen, opponent, printed_map=None):
        """Build evidence-backed inferences from cached CardFacts threat/relationship layers."""
        if not ordered:
            return {}
        try:
            from arenamcp.card_facts.client import facts_for
            from arenamcp.card_facts.prompt_render import candidate_fact_hashes, normalized_scryfall_card
        except Exception:
            return {}
        printed_map = printed_map or {}
        seen_names = {
            value[3][0] if value[3] is not None else key
            for key, value in seen.items()
            if isinstance(key, str) or value[3] is not None
        }
        # Reconstruct flat seen name -> metadata for public prints.
        by_name = {}
        query_cards = []
        norm_digest_by_key = {}
        for key, value in ordered:
            gid, digest = key
            when, _, zone, payload = value
            if payload is not None:
                by_name[payload[0]] = (when, gid, zone, digest, payload[1])
                meta = printed_map.get(key)
                if isinstance(meta, dict):
                    query_cards.append(meta)
                    norm = normalized_scryfall_card(meta)
                    if norm is not None:
                        query_cards.append(norm)
                        digests = candidate_fact_hashes(meta)
                        if len(digests) > 1:
                            norm_digest_by_key[key] = digests[1]
        seen_names |= set(by_name)
        if not query_cards:
            return {}
        try:
            records = facts_for(query_cards, memory_only=True)
        except Exception:
            return {}
        if not isinstance(records, dict) or not records:
            return {}
        inferences = {}
        for name in sorted(by_name):
            when, gid, zone, digest, _rules = by_name[name]
            norm_digest = norm_digest_by_key.get((gid, digest))
            rec = records.get(digest) or (records.get(norm_digest) if norm_digest else None)
            if not isinstance(rec, dict) or rec.get("rules_hash") not in {digest, norm_digest}:
                continue
            ev = [
                {
                    "name": name,
                    "rules_hash": digest,
                    "grp_id": gid,
                    "observed_zone": zone,
                    "source_sequence": when,
                }
            ]
            threat = rec.get("threat") or {}
            if isinstance(threat, dict):
                for field in ("plan", "answers"):
                    for i, item in enumerate((threat.get(field) or [])[:2]):
                        text = item.get("text", "") if isinstance(item, dict) else str(item or "")
                        if text.strip():
                            key = f"state:opponent_read:cf_{field}:{gid}:{i}"
                            inferences[key] = {
                                "kind": "opponent_plan_inference",
                                "source": "cached_public_card_facts",
                                "visibility": "public",
                                "opponent_seat": opponent,
                                "text": f"Inference from {name}: {text.strip()}",
                                "evidence": list(ev),
                            }
            rels = rec.get("relationships") or {}
            if isinstance(rels, dict):
                for link in (rels.get("links") or [])[:4]:
                    if not isinstance(link, dict):
                        continue
                    partner = str(link.get("card") or "").strip()
                    claim = link.get("claim")
                    claim_text = (
                        claim.get("text", "") if isinstance(claim, dict) else str(claim or "")
                    ).strip()
                    if not partner or not claim_text:
                        continue
                    key = f"state:opponent_read:cf_pair:{gid}:{partner.lower().replace(' ', '_')[:24]}"
                    if partner in seen_names:
                        prefix = (
                            f"Inference: Both {name} and {partner} have appeared publicly. "
                            f"Possible interaction: "
                        )
                    else:
                        prefix = (
                            f"Inference: {partner} is a possible unseen partner for {name}; "
                            f"no confirmed public sighting in this game. "
                        )
                    inferences[key] = {
                        "kind": "opponent_plan_inference",
                        "source": "cached_public_card_facts",
                        "visibility": "public",
                        "opponent_seat": opponent,
                        "text": prefix + claim_text,
                        "evidence": list(ev),
                    }
        return inferences

    def threat_classes(self, state: dict | None, *, include_archetype: bool = False) -> list[str]:
        """Return active public opponent threat categories for G4 strategy switches.

        Derived purely from public opposing zone objects and card text/facts —
        never reads hidden hands or unknown opponent library cards.
        """
        if not isinstance(state, dict):
            return []
        local = state.get("local_seat_id")
        if type(local) is not int or local not in (1, 2):
            return []
        opponent = 3 - local
        from arenamcp.opponent_tricks import (
            _SWEEPER_TEXT,
            _card_hidden,
            _controller,
            _int,
            _is_ability,
            _is_land,
            _owner,
            _public_zone_cards,
        )

        classes: set[str] = set()
        public_names: set[str] = set()
        spot_removal_count = 0
        ramp_count = 0
        lifegain_count = 0
        midrange_value_count = 0
        opp_creatures = 0
        opp_lands = 0
        opp_aura_equip_bf = 0
        opp_art_ench_bf = 0
        attached_counts: dict[int, int] = {}
        has_tall_creature = False
        has_token_swarm = False
        instant_flash_bounce_seen = False

        _spot_re = re.compile(
            r"\b(?:destroy|exile) target (?:[a-z]+ ){0,3}(?:creature|planeswalker|nonland permanent|permanent)\b"
            r"|\btarget (?:opponent|player) sacrifices a creature\b"
            r"|\breturn target (?:[a-z]+ ){0,3}(?:creature|nonland permanent) to (?:its|their) owner(?:'s|s')? hand\b"
            r"|\bdeals? (?:\d+|x) damage to target (?:[a-z]+ ){0,3}(?:creature|planeswalker)\b",
            re.I,
        )
        _land_search_re = re.compile(
            r"search your library for (?:a |up to \w+ )?(?:basic )?(?:land|plains|island|swamp|mountain|forest)",
            re.I,
        )

        for zone in _PUBLIC_ZONES:
            for card in _public_zone_cards(state, zone):
                if _is_ability(card) or _card_hidden(card) or not card_identity_visible(card, zone):
                    continue
                seat = _int(_controller(card) if zone == "battlefield" else _owner(card))
                if seat != opponent:
                    continue
                if (
                    include_archetype
                    and _int(_owner(card)) == opponent
                    and not generated_or_changed_print(card)
                    and card.get("object_kind", "CARD") == "CARD"
                    and not _is_land(card)
                ):
                    public_names.add(str(card.get("name") or "").strip().lower())
                if zone == "command":
                    classes.add("commander_centric")
                type_line = str(card.get("type_line") or "").lower()
                oracle = str(card.get("oracle_text") or "").lower()
                kws = {str(k).lower() for k in (card.get("keywords") or ())}
                try:
                    cmc = float(card.get("cmc") or 0)
                except (TypeError, ValueError):
                    cmc = 0.0

                is_land_card = _is_land(card) or "land" in type_line.partition("—")[0]
                if zone == "battlefield":
                    if is_land_card:
                        opp_lands += 1
                    if "creature" in type_line and not card.get("is_phased_out"):
                        opp_creatures += 1
                        try:
                            pwr = int(card.get("power") or 0)
                        except (TypeError, ValueError):
                            pwr = 0
                        if pwr >= 6:
                            has_tall_creature = True
                    if not is_land_card and ("artifact" in type_line or "enchantment" in type_line):
                        opp_art_ench_bf += 1
                    if "aura" in type_line or "equipment" in type_line:
                        opp_aura_equip_bf += 1
                        att_id = _int(card.get("attached_to") or card.get("parent_id"))
                        if att_id is not None:
                            attached_counts[att_id] = attached_counts.get(att_id, 0) + 1

                if "planeswalker" in type_line:
                    classes.add("planeswalkers")

                has_flying_kw = "flying" in kws or bool(re.search(r"(?:^|\n|, )flying\b", oracle))
                if has_flying_kw and "creature" in type_line:
                    classes.add("flyers")

                if _SWEEPER_TEXT.search(oracle):
                    classes.add("sweepers")
                elif _spot_re.search(oracle):
                    spot_removal_count += 1

                if "counter target" in oracle or "counter all" in oracle or "return target spell" in oracle:
                    classes.add("counterspells")

                if (
                    "flash" in kws
                    or bool(re.search(r"(?m)^flash\b", oracle))
                    or ("instant" in type_line and "return target" in oracle)
                ):
                    instant_flash_bounce_seen = True

                if any(
                    kw in oracle
                    for kw in (
                        "target opponent reveals their hand",
                        "target player discards",
                        "each opponent discards",
                    )
                ):
                    classes.add("discard_hand_attack")

                if (
                    zone == "graveyard"
                    and any(
                        kw in oracle
                        for kw in ("flashback", "escape", "unearth", "disturb", "from your graveyard")
                    )
                ) or any(
                    kw in oracle
                    for kw in (
                        "return target",
                        "from your graveyard",
                        "reanimate",
                        "delve",
                        "dredge",
                        "delirium",
                    )
                ):
                    classes.add("graveyard")

                if any(
                    kw in oracle
                    for kw in ("mills ", "mill ", "you win the game", "target player loses the game")
                ) or ("puts the top" in oracle and "into their graveyard" in oracle):
                    classes.add("mill_alternate_win")

                if (
                    "you win the game" in oracle
                    or "take an extra turn" in oracle
                    or "without paying its mana cost" in oracle
                    or (
                        any(kw in oracle for kw in ("search your library", "storm", "cascade", "discover"))
                        and not _land_search_re.search(oracle)
                    )
                ):
                    classes.add("fast_combo")

                if (
                    any(kw in oracle for kw in ("deals 3 damage", "deals 2 damage", "haste"))
                    or bool(
                        re.search(
                            r"deals? \d+ damage to (?:any target|target player|each opponent|target opponent)",
                            oracle,
                        )
                    )
                    or ("prowess" in oracle and cmc <= 3)
                ) and ("instant" in type_line or "sorcery" in type_line or "creature" in type_line):
                    classes.add("aggro_burn")

                if (
                    "create two" in oracle or "create three" in oracle or "create x " in oracle
                ) and "token" in oracle:
                    has_token_swarm = True
                if "creatures you control get +" in oracle:
                    has_token_swarm = True

                if _land_search_re.search(oracle) or (
                    not is_land_card and ("add {" in oracle or "add one mana" in oracle)
                ):
                    ramp_count += 1

                if "whenever you gain life" in oracle or (
                    "each opponent loses" in oracle and "you gain" in oracle
                ):
                    classes.add("lifegain_drain")
                elif "lifelink" in kws or ("you gain " in oracle and " life" in oracle):
                    lifegain_count += 1

                if (
                    ("cost {" in oracle and "more to cast" in oracle)
                    or "opponents can't" in oracle
                    or "players can't" in oracle
                    or "creatures can't attack" in oracle
                    or "don't untap" in oracle
                ):
                    classes.add("stax_prison_tax")

                if (
                    zone == "battlefield"
                    and not is_land_card
                    and cmc >= 3
                    and any(
                        kw in oracle
                        for kw in (
                            "draw a card",
                            "draw two",
                            "when ~ enters",
                            "enters,",
                            "destroy target",
                            "exile target",
                        )
                    )
                ):
                    midrange_value_count += 1

        if opp_creatures >= 4 or (opp_creatures >= 2 and has_token_swarm):
            classes.add("wide_board")
        if spot_removal_count >= 2:
            classes.add("spot_removal")
        if (
            opp_aura_equip_bf >= 2
            or any(c >= 2 for c in attached_counts.values())
            or (has_tall_creature and opp_aura_equip_bf >= 1)
        ):
            classes.add("tall_voltron")
        if "flyers" in classes and ("counterspells" in classes or instant_flash_bounce_seen):
            classes.add("tempo_fliers")
        turn_num = int((state.get("turn") or {}).get("turn_number") or 1)
        if ramp_count >= 2 or (turn_num >= 3 and opp_lands >= (turn_num + 1) // 2 + 2):
            classes.add("ramp_big_mana")
        if opp_art_ench_bf >= 3:
            classes.add("artifacts_enchantments")
        if lifegain_count >= 2:
            classes.add("lifegain_drain")
        if midrange_value_count >= 2 and "aggro_burn" not in classes and "fast_combo" not in classes:
            classes.add("midrange_value")
        if include_archetype and len(public_names) >= 2:
            from arenamcp.opponent_model import OpponentModel

            if tag := OpponentModel.pilot_matchup(public_names):
                classes.add(tag)
        return sorted(classes)

    def active_matchup_classes(self, state: dict | None, *, posture: Any = None) -> list[str]:
        """Combine public threat classes with live opponent mana/tempo posture signals."""
        if not isinstance(state, dict):
            return []
        classes = set(self.threat_classes(state))
        if posture is None:
            try:
                posture = self.opponent_posture(state)
            except Exception:
                posture = None
        if (
            posture is not None
            and getattr(posture, "known", False)
            and not getattr(posture, "tapped_out", False)
            and (getattr(posture, "opp_hand", 0) or 0) > 0
        ):
            if getattr(posture, "sweeper_risk", "none") in ("high", "moderate"):
                classes.add("sweepers")
            if getattr(posture, "interaction_risk", "none") == "high":
                open_colors = set(getattr(posture, "open_colors", ()) or ())
                pub_sigs = set(getattr(posture, "public_signals", ()) or ())
                if "U" in open_colors or "public counterspell sighting" in pub_sigs:
                    classes.add("counterspells")
        return sorted(classes)

    def observe_posture(self, state: dict | None) -> tuple[str, ...]:
        """Record public turn-tempo pass signals under ``_lock`` and return active pass notes.

        Strictly reads public battlefield, stack, graveyard, turn, and hand-count fields;
        never reads hidden opponent hand or library contents.
        """
        if not isinstance(state, dict):
            return ()
        from arenamcp.board_model import canonical_phase_step
        from arenamcp.opponent_tricks import (
            _card_hidden,
            _controller,
            _int,
            _is_ability,
            _is_land,
            _is_token,
            _owner,
            _public_zone_cards,
            _seats,
            _types,
            opponent_open_mana,
            public_opponent_hand_count,
        )

        local, opponent = _seats(state)
        if local not in (1, 2) or opponent is None:
            return ()
        match = state.get("match_id")
        raw_game = state.get("game_number")
        if raw_game is not None and (type(raw_game) is not int or raw_game < 1):
            return ()
        game = 1 if raw_game is None else raw_game
        if not isinstance(match, str) or not match.strip():
            return ()

        turn_info = state.get("turn") if isinstance(state.get("turn"), dict) else {}
        turn_num = _int(turn_info.get("turn_number"))
        active_player = _int(turn_info.get("active_player"))
        priority_player = _int(turn_info.get("priority_player"))
        phase, step = canonical_phase_step(turn_info)
        seq = _snapshot_seq(state)

        mana = opponent_open_mana(state)
        open_mana = int(mana["open_mana"])
        color_summary = str(mana["color_summary"])
        opp_hand = public_opponent_hand_count(state)

        def _is_flash(card: dict) -> bool:
            kws = {str(k).lower() for k in (card.get("keywords") or ())}
            if "flash" in kws:
                return True
            oracle = str(card.get("oracle_text") or "").lower()
            return bool(re.search(r"(?m)^flash\b", oracle))

        def _permanent_entered_on_turn(target_turn: int) -> bool:
            for card in _public_zone_cards(state, "battlefield"):
                if (
                    _card_hidden(card)
                    or card.get("is_phased_out")
                    or not card_identity_visible(card, "battlefield")
                ):
                    continue
                ctrl = _int(_controller(card))
                if ctrl != opponent or _is_token(card):
                    continue
                if _is_land(card):
                    continue
                if _int(card.get("turn_entered_battlefield")) == target_turn and not _is_flash(card):
                    return True
            return False

        stack_opp_sorcery = False
        for card in _public_zone_cards(state, "stack"):
            if _is_ability(card) or _card_hidden(card) or not card_identity_visible(card, "stack"):
                continue
            seat = _int(_controller(card) or _owner(card))
            if seat != opponent:
                continue
            if "instant" not in _types(card) and not _is_flash(card):
                stack_opp_sorcery = True
                break

        gy_sorcery_count = 0
        for card in _public_zone_cards(state, "graveyard"):
            if _is_ability(card) or _card_hidden(card) or not card_identity_visible(card, "graveyard"):
                continue
            if _int(_owner(card)) == opponent and "sorcery" in _types(card):
                gy_sorcery_count += 1

        saw_sorcery_now = False
        if active_player == opponent and turn_num is not None and turn_num >= 1:
            saw_sorcery_now = stack_opp_sorcery or _permanent_entered_on_turn(turn_num)

        epoch = (match, game, local)
        phase_rank = _PHASE_RANK.get(phase, 1)
        pos = (turn_num, phase_rank, 1 if step == "Step_End" else 0) if turn_num is not None else None

        with self._lock:
            tempo = self._tempo.setdefault(
                epoch,
                {"turns": {}, "last_pos": None, "last_seq": None, "gy_sorcery_baseline": gy_sorcery_count},
            )
            self._tempo.move_to_end(epoch)
            if len(self._tempo) > 8:
                self._tempo.popitem(last=False)

            turns: dict[int, dict] = tempo["turns"]
            stale_snapshot = (
                seq is not None and tempo["last_seq"] is not None and seq < tempo["last_seq"]
            ) or (pos is not None and tempo["last_pos"] is not None and pos < tempo["last_pos"])

            if not stale_snapshot and turn_num is not None and turn_num >= 1:
                if active_player == opponent:
                    prev_gy = tempo.get("last_gy_sorcery_turn")
                    if prev_gy != turn_num:
                        tempo["gy_sorcery_baseline"] = gy_sorcery_count
                        tempo["last_gy_sorcery_turn"] = turn_num
                    gy_grew_sorcery = gy_sorcery_count > int(
                        tempo.get("gy_sorcery_baseline", gy_sorcery_count)
                    )

                    rec = turns.setdefault(
                        turn_num,
                        {
                            "open_mana": open_mana,
                            "color_summary": color_summary,
                            "opp_hand": opp_hand,
                            "saw_sorcery_play": False,
                            "passed_with_mana": False,
                            "pass_open_mana": 0,
                            "pass_colors": "",
                            "pass_seq": None,
                        },
                    )
                    rec["open_mana"] = open_mana
                    rec["color_summary"] = color_summary
                    rec["opp_hand"] = opp_hand
                    rec["saw_sorcery_play"] = rec["saw_sorcery_play"] or saw_sorcery_now or gy_grew_sorcery
                    ended_main = phase == "Phase_Ending" or (
                        phase == "Phase_Main2" and priority_player == local and not stack_opp_sorcery
                    )
                    if ended_main and not rec["saw_sorcery_play"] and open_mana >= 2 and (opp_hand or 0) >= 1:
                        rec["passed_with_mana"] = True
                        rec["pass_open_mana"] = open_mana
                        rec["pass_colors"] = color_summary
                        rec["pass_seq"] = seq
                    elif rec["saw_sorcery_play"]:
                        rec["passed_with_mana"] = False
                else:
                    # Transitioned out of an observed opponent turn to our turn: finalize the most recent opponent turn.
                    prior_opp_turns = [t for t in turns if t < turn_num]
                    if prior_opp_turns:
                        prev_t = max(prior_opp_turns)
                        prev_rec = turns[prev_t]
                        if not prev_rec.get("finalized"):
                            sorcery_grew_in_prev = tempo.get(
                                "last_gy_sorcery_turn"
                            ) == prev_t and gy_sorcery_count > int(
                                tempo.get("gy_sorcery_baseline", gy_sorcery_count)
                            )
                            if _permanent_entered_on_turn(prev_t) or sorcery_grew_in_prev:
                                prev_rec["saw_sorcery_play"] = True
                                prev_rec["passed_with_mana"] = False
                            elif (
                                not prev_rec["passed_with_mana"]
                                and not prev_rec["saw_sorcery_play"]
                                and prev_rec["open_mana"] >= 2
                                and (prev_rec["opp_hand"] or 0) >= 1
                                and open_mana >= 2
                                and (opp_hand or 0) >= 1
                            ):
                                prev_rec["passed_with_mana"] = True
                                prev_rec["pass_open_mana"] = min(prev_rec["open_mana"], open_mana)
                                prev_rec["pass_colors"] = color_summary or prev_rec["color_summary"]
                                prev_rec["pass_seq"] = seq
                            prev_rec["finalized"] = True

                if len(turns) > 32:
                    for old_t in sorted(turns)[: len(turns) - 32]:
                        del turns[old_t]
                if pos is not None and (tempo["last_pos"] is None or pos >= tempo["last_pos"]):
                    tempo["last_pos"] = pos
                if seq is not None and (tempo["last_seq"] is None or seq >= tempo["last_seq"]):
                    tempo["last_seq"] = seq

            if open_mana == 0 or opp_hand == 0:
                return ()
            signals: list[str] = []
            for t in sorted(turns, reverse=True):
                if turn_num is not None and (t > turn_num or turn_num - t > 2):
                    continue
                rec = turns[t]
                if not rec.get("passed_with_mana"):
                    continue
                pseq = rec.get("pass_seq")
                if seq is not None and pseq is not None and pseq > seq:
                    continue
                pm = int(rec.get("pass_open_mana") or rec.get("open_mana") or 0)
                if pm < 2:
                    continue
                pc = str(rec.get("pass_colors") or rec.get("color_summary") or "")
                color_note = f" ({pc})" if pc else ""
                signals.append(f"passed turn {t} with {pm} open mana{color_note}")
                break
            return tuple(signals)

    def opponent_posture(self, state: dict | None, *, table: Any = None, trick: Any = None):
        """Return format-agnostic ``AdversarialPosture`` with public sightings and pass signals."""
        from arenamcp.opponent_tricks import opponent_posture as _build_posture

        pass_signals = self.observe_posture(state)
        classes = self.threat_classes(state)
        return _build_posture(
            state,
            table=table,
            trick=trick,
            threat_classes=classes,
            pass_signals=pass_signals,
        )


_PHASE_RANK = {
    "Phase_Beginning": 0,
    "Phase_Main1": 1,
    "Phase_Combat": 2,
    "Phase_Main2": 3,
    "Phase_Ending": 4,
}


_GENERIC_SWITCH_TOKENS = frozenset(
    {"deck", "plan", "style", "heavy", "fast", "slow", "big", "with", "against", "matchup", "cards"}
)


def match_deck_switches(
    switches: dict[str, Any] | None,
    state: dict | None,
    active_classes: set[str] | list[str] | tuple[str, ...],
    *,
    context_text: str = "",
) -> list[str]:
    """Match deck switch keys against active threat classes, aliases, and public opponent context."""
    if not isinstance(switches, dict) or not switches:
        return []
    active = {str(c).strip().lower() for c in (active_classes or ()) if str(c).strip()}
    if "flyers" in active:
        active.add("tempo_fliers")
    if "tempo_fliers" in active:
        active.add("flyers")

    # Collect strictly public opponent text when evaluating custom switch keys.
    public_blob_parts: list[str] = [str(context_text or "").lower()]
    if isinstance(state, dict):
        local = state.get("local_seat_id")
        opponent = (3 - local) if type(local) is int and local in (1, 2) else None
        if opponent is not None:
            from arenamcp.opponent_tricks import (
                _card_hidden,
                _controller,
                _int,
                _is_ability,
                _owner,
                _public_zone_cards,
            )

            for zone in _PUBLIC_ZONES:
                for card in _public_zone_cards(state, zone):
                    if _is_ability(card) or _card_hidden(card) or not card_identity_visible(card, zone):
                        continue
                    seat = _int(_controller(card) if zone == "battlefield" else _owner(card))
                    if seat != opponent:
                        continue
                    public_blob_parts.append(str(card.get("name") or "").lower())
                    public_blob_parts.append(str(card.get("type_line") or "").lower())
                    public_blob_parts.append(str(card.get("oracle_text") or "").lower())
    public_blob = " ".join(p for p in public_blob_parts if p)

    matched: list[str] = []
    for raw_key, sw in switches.items():
        if not isinstance(sw, dict):
            continue
        key = str(raw_key or "").strip().lower()
        if not key:
            continue
        if key in active:
            matched.append(raw_key)
            continue
        if public_blob:
            tokens = [tok for tok in key.split("_") if len(tok) >= 4 and tok not in _GENERIC_SWITCH_TOKENS]
            if tokens and any(re.search(rf"\b{re.escape(tok)}", public_blob) for tok in tokens):
                matched.append(raw_key)
    return sorted(matched)


def _snapshot_seq(state: dict) -> int | None:
    for key in ("commentary_source_sequence", "game_state_id"):
        val = state.get(key)
        if type(val) is int and val >= 0:
            return val
    return None


def _inferences(seen, opponent):
    if not seen:
        return {}
    _, records, _, approved = corpus()
    seen = {
        name: sight for name, sight in seen.items() if annotation_digest(records[name]) == approved.get(name)
    }
    observed_pairs, plans, possible_partners = {}, {}, {}

    def fact(text, names):
        return {
            "kind": "opponent_plan_inference",
            "source": "reviewed_public_card_facts",
            "visibility": "public",
            "opponent_seat": opponent,
            "text": text,
            "evidence": [
                {
                    "name": name,
                    "rules_hash": records[name]["rules_hash"],
                    "grp_id": seen[name][1],
                    "observed_zone": seen[name][2],
                    "source_sequence": seen[name][0],
                }
                for name in names
            ],
        }

    for name in sorted(seen):
        record = records[name]
        for link in record["relationships"]["links"]:
            partner = link["card"]
            if partner not in records or annotation_digest(records[partner]) != approved.get(partner):
                continue
            names = sorted((name, partner)) if partner in seen else [name]
            pair = sorted((record["rules_hash"][:12], records[partner]["rules_hash"][:12]))
            key = "state:opponent_read:pair:" + ":".join(pair)
            links = observed_pairs if partner in seen else possible_partners
            if key in links:
                continue
            if partner in seen:
                prefix = f"Both {name} and {partner} have appeared. A possible strategy is their interaction."
            else:
                prefix = (
                    f"{partner} is a possible partner for {name}. It has no confirmed sighting in this read."
                )
            links[key] = fact(f"Inference: {prefix} {link['claim']['text']}", names)
        for i, claim in enumerate(record["threat"]["plan"]):
            key = f"state:opponent_read:threat:{seen[name][1]}:{i}"
            plans[key] = fact(
                f"Inference from {name}: the opponent may build around this effect. {claim['text']}", [name]
            )
    # The booth and game plan have bounded space. Prefer two observed pieces
    # and a threat actually seen before suggesting an unseen partner.
    return observed_pairs | plans | possible_partners
