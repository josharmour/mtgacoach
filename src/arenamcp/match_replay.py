"""Lightweight client-side turn-by-turn match replay recorder.

Captures compact board transitions in memory during a match with negligible
overhead, enriches the deduplicated card dictionary once from local Scryfall
cache at game end, redacts all player identifiers/secrets, and prepares a
compact ``match_replay_v1`` payload for ``POST /v1/replays``.
"""

from __future__ import annotations

import contextlib
import logging
import re
import time
from typing import Any

from arenamcp.card_db import is_unknown_card_name
from arenamcp.match_bundle import redact

logger = logging.getLogger(__name__)

REPLAY_SCHEMA_VERSION = 1
MAX_STEPS = 400

_PHASE_LABELS = {
    "Phase_Beginning": "Beginning",
    "Phase_Main1": "Main 1",
    "Phase_Combat": "Combat",
    "Phase_Main2": "Main 2",
    "Phase_Ending": "Ending",
}
_STEP_LABELS = {
    "Step_Untap": "Untap",
    "Step_Upkeep": "Upkeep",
    "Step_Draw": "Draw",
    "Step_BeginCombat": "Begin Combat",
    "Step_DeclareAttack": "Declare Attackers",
    "Step_DeclareBlock": "Declare Blockers",
    "Step_CombatDamage": "Combat Damage",
    "Step_FirstStrikeDamage": "First Strike",
    "Step_EndCombat": "End Combat",
    "Step_End": "End Step",
    "Step_Cleanup": "Cleanup",
}


def should_upload_replay(replay_mode: Any, autopilot: bool | None) -> bool:
    """Return True if the account's opt-in *replay_mode* covers this match."""
    mode = str(replay_mode or "off").strip().lower()
    if mode == "all":
        return True
    if mode == "autopilot":
        return bool(autopilot)
    return False


def _phase_label(phase: str, step: str) -> str:
    if step in _STEP_LABELS:
        return _STEP_LABELS[step]
    if phase in _PHASE_LABELS:
        return _PHASE_LABELS[phase]
    raw = (step or phase or "").replace("Step_", "").replace("Phase_", "")
    return raw or "Turn"


def _extract_scryfall_art(scryfall_cache: Any, gid: int, name: str) -> dict[str, str]:
    """Pull image_uris and metadata from local ScryfallCache without network calls."""
    if scryfall_cache is None:
        return {}
    raw: dict[str, Any] | None = None
    with contextlib.suppress(Exception):
        arena_idx = getattr(scryfall_cache, "_arena_index", None)
        if isinstance(arena_idx, dict) and gid > 0:
            raw = arena_idx.get(gid)
        if raw is None and name:
            name_idx = getattr(scryfall_cache, "_name_index", None)
            if isinstance(name_idx, dict):
                raw = name_idx.get(name.casefold())
    if not isinstance(raw, dict):
        return {}
    faces = raw.get("card_faces") if isinstance(raw.get("card_faces"), list) else []
    uris = raw.get("image_uris") if isinstance(raw.get("image_uris"), dict) else {}
    if not uris and faces and isinstance(faces[0], dict):
        uris = faces[0].get("image_uris") if isinstance(faces[0].get("image_uris"), dict) else {}
    oracle = str(raw.get("oracle_text") or "")
    mana_cost = str(raw.get("mana_cost") or "")
    if not oracle and faces:
        oracle = "\n---\n".join(
            str(f.get("oracle_text") or "") for f in faces if isinstance(f, dict) and f.get("oracle_text")
        )
    if not mana_cost and faces and isinstance(faces[0], dict):
        mana_cost = str(faces[0].get("mana_cost") or "")
    colors = "".join(c for c in (raw.get("colors") or raw.get("color_identity") or []) if c in "WUBRG")[:5]
    return {
        "name": str(raw.get("name") or name or "")[:120],
        "cost": mana_cost[:60],
        "type": str(raw.get("type_line") or "")[:120],
        "power": str(raw.get("power") or "")[:12],
        "toughness": str(raw.get("toughness") or "")[:12],
        "colors": colors,
        "rarity": str(raw.get("rarity") or "").lower()[:16],
        "text": oracle[:1200],
        "img": str(uris.get("normal") or uris.get("small") or "")[:400],
        "art": str(uris.get("art_crop") or uris.get("normal") or "")[:400],
    }


_TYPE_TOKEN_RE = re.compile(r"\b(?:CardType|SubType|SuperType)_([A-Za-z0-9_]+)")
_CARD_PLACEHOLDER_RE = re.compile(r"Card #\d+")


def _is_placeholder_name(name: Any) -> bool:
    s = str(name or "").strip()
    return is_unknown_card_name(s) or bool(_CARD_PLACEHOLDER_RE.fullmatch(s))


def _clean_enum_tokens(items: Any) -> list[str]:
    if isinstance(items, str):
        iterable: Any = [items]
    elif isinstance(items, (list, tuple, set)):
        iterable = items
    else:
        return []
    out: list[str] = []
    for raw in iterable:
        text = str(raw or "").strip()
        if not text:
            continue
        cleaned = _TYPE_TOKEN_RE.sub(lambda m: m.group(1).replace("_", " "), text).strip()
        if cleaned and cleaned not in out:
            out.append(cleaned)
    return out


def _clean_obj_type_line(obj: dict[str, Any], *, is_token: bool) -> str:
    raw_tl = str(obj.get("type_line") or "").strip()
    if raw_tl:
        cleaned = _TYPE_TOKEN_RE.sub(lambda m: m.group(1).replace("_", " "), raw_tl).strip()
        if is_token and "Token" not in cleaned:
            return f"Token {cleaned}"[:120]
        return cleaned[:120]
    ctypes = _clean_enum_tokens(obj.get("card_types"))
    subs = _clean_enum_tokens(obj.get("subtypes"))
    prefix = "Token " if (is_token and "Token" not in " ".join(ctypes)) else ""
    base = f"{prefix}{' '.join(ctypes)}".strip()
    if subs and base:
        return f"{base} — {' '.join(subs)}"[:120]
    if subs:
        return f"{prefix}{' '.join(subs)}".strip()[:120]
    return base[:120]


def _synthesize_token_name(gid: int, obj: dict[str, Any]) -> str:
    subs = _clean_enum_tokens(obj.get("subtypes"))
    ctypes = _clean_enum_tokens(obj.get("card_types"))
    noun = " ".join(subs) if subs else (" ".join(ctypes) if ctypes else f"#{gid}")
    p, t = obj.get("power"), obj.get("toughness")
    if p is not None and t is not None:
        return f"{p}/{t} {noun} Token"[:120]
    return f"{noun} Token"[:120]


class LiveReplayRecorder:
    """In-memory lightweight recorder for a single match's board transitions."""

    def __init__(self, *, max_steps: int = MAX_STEPS) -> None:
        self._max_steps = max_steps
        self.reset()

    def reset(self) -> None:
        self.match_id: str = ""
        self._steps: list[dict[str, Any]] = []
        self._cards: dict[str, dict[str, Any]] = {}
        self._non_token_keys: set[str] = set()
        self._last_sig: tuple[Any, ...] | None = None
        self._starting_life: int = 20
        self._first_player: str = ""

    @property
    def step_count(self) -> int:
        return len(self._steps)

    def _register_obj_card(self, obj: dict[str, Any]) -> tuple[str, int | str] | None:
        gid = int(obj.get("grp_id") or obj.get("grpId") or 0)
        raw_name = " ".join(str(obj.get("name") or "").split())[:120]
        name = "" if _is_placeholder_name(raw_name) else raw_name
        is_token = str(obj.get("object_kind") or "").upper() == "TOKEN" or "Token" in str(
            obj.get("type_line") or ""
        )
        if gid <= 0 and not name:
            return None
        if not name and is_token:
            name = _synthesize_token_name(gid, obj)
        key = str(gid) if gid > 0 else f"n:{name.lower()}"
        if not is_token:
            self._non_token_keys.add(key)
        if key not in self._cards:
            entry: dict[str, Any] = {
                "name": name or f"Card #{gid}",
                "cost": str(obj.get("mana_cost") or "")[:60],
                "type": _clean_obj_type_line(obj, is_token=is_token),
                "power": str(obj["power"]) if obj.get("power") is not None else "",
                "toughness": str(obj["toughness"]) if obj.get("toughness") is not None else "",
                "colors": "".join(c for c in (obj.get("colors") or []) if c in "WUBRG")[:5],
                "rarity": str(obj.get("rarity") or "").lower()[:16],
                "text": str(obj.get("oracle_text") or "")[:1200],
                "img": "",
                "art": "",
            }
            if is_token and key not in self._non_token_keys:
                entry["is_token"] = True
            self._cards[key] = entry
        else:
            existing = self._cards[key]
            existing_name = str(existing.get("name") or "")
            if not is_token:
                existing.pop("is_token", None)
                if name and (_is_placeholder_name(existing_name) or existing_name.endswith(" Token")):
                    existing["name"] = name
                if str(existing.get("type") or "").startswith("Token "):
                    clean_type = _clean_obj_type_line(obj, is_token=False)
                    if clean_type:
                        existing["type"] = clean_type
            elif name and _is_placeholder_name(existing_name):
                existing["name"] = name
        return key, (gid if gid > 0 else key)

    def record_snapshot(self, state: dict[str, Any] | None) -> bool:
        """Record a compact frame if the visible board state meaningfully changed."""
        if not isinstance(state, dict) or len(self._steps) >= self._max_steps:
            return False
        mid = str(state.get("match_id") or "").strip()
        if not mid:
            return False
        if self.match_id and mid != self.match_id:
            self.reset()
        self.match_id = mid

        raw_ti = state.get("turn_info") or state.get("turn") or {}
        ti = raw_ti if isinstance(raw_ti, dict) else {}
        turn = int(ti.get("turn_number") or 0)
        if turn <= 0:
            return False
        local_seat = int(state.get("local_seat_id") or 1)
        active_seat = int(ti.get("active_player") or local_seat)
        active = "you" if active_seat == local_seat else "opp"
        if not self._first_player and turn == 1:
            self._first_player = active
        phase_raw = str(ti.get("phase") or "")
        step_raw = str(ti.get("step") or "")
        phase = _phase_label(phase_raw, step_raw)

        you_life = self._starting_life
        opp_life = self._starting_life
        for p in state.get("players") or []:
            if not isinstance(p, dict):
                continue
            lt = p.get("life_total")
            if lt is None:
                continue
            val = int(lt)
            if turn == 1 and not self._steps and val in (20, 25, 40):
                self._starting_life = val
            if p.get("is_local") or p.get("seat_id") == local_seat:
                you_life = val
            else:
                opp_life = val

        zones = state.get("zones") or {}

        def _compact_list(objs: list[Any]) -> list[dict[str, Any]]:
            out: list[dict[str, Any]] = []
            for o in objs or []:
                if not isinstance(o, dict):
                    continue
                reg = self._register_obj_card(o)
                if reg is None:
                    continue
                _k, gid_val = reg
                out.append({"iid": int(o.get("instance_id") or len(out)), "gid": gid_val})
            return out

        my_bf: list[dict[str, Any]] = []
        opp_bf: list[dict[str, Any]] = []
        for o in zones.get("battlefield") or []:
            if not isinstance(o, dict):
                continue
            reg = self._register_obj_card(o)
            if reg is None:
                continue
            _k, gid_val = reg
            tline = str(o.get("type_line") or "")
            ctypes = [str(ct) for ct in (o.get("card_types") or [])]
            is_land = ("Land" in tline or "CardType_Land" in ctypes) and (
                "Creature" not in tline and "CardType_Creature" not in ctypes
            )
            perm: dict[str, Any] = {
                "iid": int(o.get("instance_id") or 0),
                "gid": gid_val,
                "land": is_land,
            }
            if o.get("is_tapped"):
                perm["tapped"] = True
            if o.get("has_summoning_sickness"):
                perm["sick"] = True
            if o.get("power") is not None:
                perm["p"] = o["power"]
            if o.get("toughness") is not None:
                perm["t"] = o["toughness"]
            if o.get("damage"):
                perm["dmg"] = int(o["damage"])
            if o.get("is_attacking") or str(o.get("attack_state") or "") in (
                "AttackState_Attacking",
                "AttackState_Declared",
            ):
                perm["atk"] = True
            blk_ids = o.get("blocking_ids") or o.get("block_attacker_ids")
            if isinstance(blk_ids, list) and blk_ids:
                perm["blk"] = [int(x) for x in blk_ids if isinstance(x, int)]
            ctrs = o.get("counters")
            if isinstance(ctrs, dict) and ctrs:
                perm["ctr"] = {str(k)[:24]: int(v) for k, v in ctrs.items() if int(v or 0) > 0}
            ctrl = o.get("controller_seat_id") or o.get("owner_seat_id")
            if ctrl == local_seat:
                my_bf.append(perm)
            else:
                opp_bf.append(perm)
        my_bf.sort(key=lambda x: (1 if x.get("land") else 0, str(x["gid"]), x["iid"]))
        opp_bf.sort(key=lambda x: (1 if x.get("land") else 0, str(x["gid"]), x["iid"]))

        my_hand = _compact_list(zones.get("my_hand") or [])
        opp_rev = _compact_list(state.get("revealed_in_opponent_hand") or [])
        my_gy = _compact_list(
            [
                o
                for o in (zones.get("graveyard") or [])
                if isinstance(o, dict) and o.get("owner_seat_id") == local_seat
            ]
        )
        opp_gy = _compact_list(
            [
                o
                for o in (zones.get("graveyard") or [])
                if isinstance(o, dict) and o.get("owner_seat_id") != local_seat
            ]
        )
        my_ex = _compact_list(
            [
                o
                for o in (zones.get("exile") or [])
                if isinstance(o, dict) and o.get("owner_seat_id") == local_seat
            ]
        )
        opp_ex = _compact_list(
            [
                o
                for o in (zones.get("exile") or [])
                if isinstance(o, dict) and o.get("owner_seat_id") != local_seat
            ]
        )
        my_cmd = _compact_list(
            [
                o
                for o in (zones.get("command") or [])
                if isinstance(o, dict) and o.get("owner_seat_id") == local_seat
            ]
        )
        opp_cmd = _compact_list(
            [
                o
                for o in (zones.get("command") or [])
                if isinstance(o, dict) and o.get("owner_seat_id") != local_seat
            ]
        )
        stack: list[dict[str, Any]] = []
        for o in zones.get("stack") or []:
            if not isinstance(o, dict):
                continue
            reg = self._register_obj_card(o)
            if reg is None:
                continue
            _k, gid_val = reg
            ctrl = o.get("controller_seat_id") or o.get("owner_seat_id")
            stack.append(
                {
                    "iid": int(o.get("instance_id") or len(stack)),
                    "gid": gid_val,
                    "ctrl": "you" if ctrl == local_seat else "opp",
                    "ability": str(o.get("object_kind") or "").lower() == "ability",
                }
            )

        lib_raw = zones.get("library_count")
        you_lib = int(lib_raw) if str(lib_raw or "").isdigit() else 0
        opp_lib_raw = zones.get("opponent_library_count")
        opp_lib = int(opp_lib_raw) if str(opp_lib_raw or "").isdigit() else 0
        opp_hand_n = int(zones.get("opponent_hand_count") or 0)

        sig = (
            turn,
            active,
            phase,
            you_life,
            opp_life,
            tuple(c["iid"] for c in my_hand),
            opp_hand_n,
            tuple(
                (
                    p["iid"],
                    bool(p.get("tapped")),
                    p.get("p"),
                    p.get("t"),
                    p.get("dmg", 0),
                    bool(p.get("atk")),
                    tuple(p.get("blk") or ()),
                    tuple(sorted((p.get("ctr") or {}).items())),
                )
                for p in my_bf
            ),
            tuple(
                (
                    p["iid"],
                    bool(p.get("tapped")),
                    p.get("p"),
                    p.get("t"),
                    p.get("dmg", 0),
                    bool(p.get("atk")),
                    tuple(p.get("blk") or ()),
                    tuple(sorted((p.get("ctr") or {}).items())),
                )
                for p in opp_bf
            ),
            tuple(s["iid"] for s in stack),
            len(my_gy),
            len(opp_gy),
        )
        if sig == self._last_sig:
            return False

        you_snap = {
            "life": you_life,
            "lib": you_lib,
            "hand": my_hand,
            "bf": my_bf,
            "gy": my_gy,
            "ex": my_ex,
            "cmd": my_cmd,
        }
        opp_snap = {
            "life": opp_life,
            "lib": opp_lib,
            "hand_n": opp_hand_n,
            "hand_rev": opp_rev,
            "bf": opp_bf,
            "gy": opp_gy,
            "ex": opp_ex,
            "cmd": opp_cmd,
        }
        prev = self._steps[-1] if self._steps else None
        events = self._diff_events(prev, you_snap, opp_snap, stack, turn, active, phase)

        self._steps.append(
            {
                "i": len(self._steps),
                "t": turn,
                "active": active,
                "phase": phase,
                "phase_raw": phase_raw,
                "step_raw": step_raw,
                "you": you_snap,
                "opp": opp_snap,
                "stack": stack,
                "events": events,
                "coach": None,
            }
        )
        self._last_sig = sig
        return True

    def _card_name(self, gid: Any) -> str:
        c = self._cards.get(str(gid))
        return (c or {}).get("name") or f"Card #{gid}"

    def _diff_events(
        self,
        prev: dict[str, Any] | None,
        you_snap: dict[str, Any],
        opp_snap: dict[str, Any],
        stack: list[dict[str, Any]],
        turn: int,
        active: str,
        phase: str,
    ) -> list[dict[str, Any]]:
        if prev is None:
            return [{"kind": "start", "actor": active, "text": f"Turn {turn} begins"}]
        out: list[dict[str, Any]] = []
        if turn != prev["t"]:
            who = "Your" if active == "you" else "Opponent's"
            out.append({"kind": "turn", "actor": active, "text": f"Turn {turn} — {who} turn"})
        for side, label, cur_s, prev_s in (
            ("you", "You", you_snap, prev["you"]),
            ("opp", "Opponent", opp_snap, prev["opp"]),
        ):
            prev_bf = {p["iid"] for p in prev_s.get("bf") or []}
            for p in cur_s.get("bf") or []:
                if p["iid"] not in prev_bf:
                    cname = self._card_name(p["gid"])
                    if p.get("land"):
                        out.append(
                            {
                                "kind": "land",
                                "actor": side,
                                "gid": p["gid"],
                                "text": f"{label} played {cname}",
                            }
                        )
                    else:
                        out.append(
                            {
                                "kind": "enter",
                                "actor": side,
                                "gid": p["gid"],
                                "text": f"{label} put {cname} onto the battlefield",
                            }
                        )
            prev_atk = {p["iid"] for p in prev_s.get("bf") or [] if p.get("atk")}
            new_atk = [p for p in cur_s.get("bf") or [] if p.get("atk") and p["iid"] not in prev_atk]
            if new_atk:
                names = ", ".join(self._card_name(p["gid"]) for p in new_atk[:4])
                out.append(
                    {
                        "kind": "combat",
                        "actor": side,
                        "gid": new_atk[0]["gid"],
                        "text": f"{label} attacked with {names}",
                    }
                )
            if cur_s["life"] != prev_s["life"]:
                diff = cur_s["life"] - prev_s["life"]
                sign = "+" if diff > 0 else ""
                out.append(
                    {
                        "kind": "life",
                        "actor": side,
                        "text": f"{label} life: {prev_s['life']} → {cur_s['life']} ({sign}{diff})",
                    }
                )
        prev_stack = {s["iid"] for s in prev.get("stack") or []}
        for s in stack:
            if s["iid"] not in prev_stack:
                cname = self._card_name(s["gid"])
                who = "You" if s["ctrl"] == "you" else "Opponent"
                verb = "activated" if s.get("ability") else "cast"
                out.append(
                    {"kind": "cast", "actor": s["ctrl"], "gid": s["gid"], "text": f"{who} {verb} {cname}"}
                )
        if not out and phase != prev.get("phase"):
            out.append({"kind": "phase", "actor": active, "text": f"Phase: {phase}"})
        return out[:8]

    def build_payload(
        self,
        *,
        match_id: str,
        result: str,
        format_name: str = "",
        deck_name: str = "",
        deck_colors: str = "",
        opponent_colors: str = "",
        autopilot: bool | None = None,
        advice_history: list[dict[str, Any]] | None = None,
        scryfall_cache: Any = None,
        tier: str = "light",
    ) -> dict[str, Any] | None:
        """Finalize, enrich card art from local ScryfallCache, and redact the replay payload."""
        if not self._steps:
            return None

        # Attach brief per-turn coach summary without verbose prompts
        if advice_history:
            by_turn: dict[int, dict[str, str]] = {}
            for adv in advice_history:
                if not isinstance(adv, dict):
                    continue
                t = int(adv.get("turn") or 0)
                text = str(adv.get("advice") or adv.get("text") or "").strip()
                if t > 0 and text and t not in by_turn:
                    by_turn[t] = {
                        "chosen": str(adv.get("chosen") or "")[:200],
                        "summary": text[:320],
                        "kind": str(adv.get("trigger") or "coach")[:40],
                    }
            used: set[int] = set()
            for st in self._steps:
                t = st["t"]
                if t not in used and t in by_turn:
                    used.add(t)
                    st["coach"] = by_turn[t]

        # Enrich deduplicated cards from local ScryfallCache (0 network calls)
        cards_out: dict[str, dict[str, Any]] = {}
        for key, entry in self._cards.items():
            merged = dict(entry)
            try:
                gid = int(key)
            except ValueError:
                gid = 0
            art_meta = _extract_scryfall_art(scryfall_cache, gid, merged.get("name", ""))
            for k, v in art_meta.items():
                if v and not merged.get(k):
                    merged[k] = v
            cards_out[key] = merged

        payload = {
            "v": REPLAY_SCHEMA_VERSION,
            "match_id": str(match_id or self.match_id),
            "tier": tier,
            "meta": {
                "result": str(result or "unknown").strip().lower(),
                "format_name": str(format_name or "").strip(),
                "deck_name": str(deck_name or "").strip(),
                "deck_colors": str(deck_colors or "").upper()[:5],
                "opponent_colors": str(opponent_colors or "").upper()[:5],
                "autopilot": autopilot,
                "turns": max((s["t"] for s in self._steps), default=0),
                "played_at": time.time(),
                "starting_life": self._starting_life,
                "first_player": self._first_player or "you",
            },
            "cards": cards_out,
            "steps": self._steps,
        }
        return redact(payload)
