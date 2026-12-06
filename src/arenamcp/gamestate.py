"""Read-only MTG Arena GRE game-state tracker built from Player.log events."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from arenamcp.card_db import get_card_database

logger = logging.getLogger(__name__)

_ZONE_NAMES = {
    "ZoneType_Hand": "hand",
    "ZoneType_Battlefield": "battlefield",
    "ZoneType_Graveyard": "graveyard",
    "ZoneType_Exile": "exile",
    "ZoneType_Library": "library",
    "ZoneType_Stack": "stack",
    "ZoneType_Command": "command",
}


def _ensure_int_list(raw: Any) -> list[int]:
    """Normalize a single int or iterable of ints into a list[int]."""
    if raw is None:
        return []
    items = raw if isinstance(raw, (list, tuple)) else [raw]
    out: list[int] = []
    for item in items:
        try:
            out.append(int(item))
        except (TypeError, ValueError):
            continue
    return out


@dataclass
class PlayerInfo:
    seat_id: int
    life_total: int = 20
    name: str = ""
    mana_pool: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class TurnInfo:
    turn_number: int = 0
    active_player: int = 0
    priority_player: int = 0
    decision_player: int = 0
    phase: str = ""
    step: str = ""


@dataclass
class GameObject:
    instance_id: int
    grp_id: int
    owner_seat_id: int
    controller_seat_id: int
    zone_id: int
    zone_type: str = ""
    name: str = ""
    type_line: str = ""
    power: int | None = None
    toughness: int | None = None
    is_tapped: bool = False
    is_attacking: bool = False
    has_summoning_sickness: bool = False
    counters: dict[str, int] = field(default_factory=dict)


class GameState:
    """Thread-safe snapshot of the active MTGA match parsed from Player.log."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.reset()

    def reset(self) -> None:
        with self._lock:
            self.match_id: str = ""
            self.local_seat_id: int = 1
            self._local_seat_confirmed: bool = False
            self.players: dict[int, PlayerInfo] = {}
            self.zones: dict[int, dict[str, Any]] = {}
            self.objects: dict[int, GameObject] = {}
            self.turn = TurnInfo()
            self.pending_decision: str = ""
            self.game_over: bool = False
            self.result: str = ""
            self.game_state_id: int = 0
            self._card_name_cache: dict[int, tuple[str, str]] = {}

    def _resolve_card(self, grp_id: int) -> tuple[str, str]:
        if grp_id <= 0:
            return ("Unknown", "")
        cached = self._card_name_cache.get(grp_id)
        if cached is not None:
            return cached
        name = ""
        type_line = ""
        try:
            info = get_card_database().get_card_by_arena_id(grp_id)
            if info and getattr(info, "name", ""):
                name = str(info.name)
                type_line = str(getattr(info, "type_line", "") or "")
        except Exception:
            pass
        if name:
            self._card_name_cache[grp_id] = (name, type_line)
            return name, type_line
        return f"Card #{grp_id}", ""

    def apply_match_room_event(self, payload: dict[str, Any]) -> None:
        room = payload.get("matchGameRoomStateChangedEvent") or payload
        info = room.get("gameRoomInfo") or {}
        cfg = info.get("gameRoomConfig") or {}
        with self._lock:
            mid = str(cfg.get("matchId") or "")
            if mid and mid != self.match_id:
                self.reset()
                self.match_id = mid
            for player_list in (cfg.get("reservedPlayers") or [], info.get("players") or []):
                for p in player_list:
                    if not isinstance(p, dict):
                        continue
                    seat = int(p.get("systemSeatId") or 0)
                    if seat:
                        pi = self.players.setdefault(seat, PlayerInfo(seat_id=seat))
                        if p.get("playerName"):
                            pi.name = str(p["playerName"])
            final_res = (info.get("finalMatchResult") or {}).get("resultList") or []
            if final_res:
                self.game_over = True
                for item in final_res:
                    if int(item.get("winningTeamId") or 0) == self.local_seat_id:
                        self.result = "win"
                        break
                else:
                    self.result = "loss"

    def apply_gre_event(self, payload: dict[str, Any]) -> None:
        root = payload.get("greToClientEvent") or payload
        messages = root.get("greToClientMessages") or []
        if not messages and isinstance(payload.get("gameStateMessage"), dict):
            messages = [
                {"type": "GREMessageType_GameStateMessage", "gameStateMessage": payload["gameStateMessage"]}
            ]
        with self._lock:
            for msg in messages:
                if not isinstance(msg, dict):
                    continue
                mtype = str(msg.get("type") or "")
                seats = msg.get("systemSeatIds") or []
                if len(seats) == 1 and isinstance(seats[0], int) and seats[0] > 0:
                    self.local_seat_id = seats[0]
                    self._local_seat_confirmed = True
                if "Req" in mtype:
                    self.pending_decision = mtype.removeprefix("GREMessageType_")
                elif mtype == "GREMessageType_GameStateMessage" or "gameStateMessage" in msg:
                    gsm = msg.get("gameStateMessage") or {}
                    self._apply_gsm(gsm)
                if mtype == "GREMessageType_GameOverMessage" or msg.get("gameOverInfo"):
                    self.game_over = True

    def _apply_gsm(self, gsm: dict[str, Any]) -> None:
        if gsm.get("type") == "GameStateType_Full":
            self.objects.clear()
            self.zones.clear()

        gs_id = int(gsm.get("gameStateId") or 0)
        if gs_id:
            self.game_state_id = gs_id

        for z in gsm.get("zones") or []:
            zid = int(z.get("zoneId") or 0)
            if not zid:
                continue
            cur = self.zones.setdefault(zid, {"zoneId": zid})
            for key in ("type", "ownerSeatId", "visibility"):
                if key in z:
                    cur[key] = z[key]
            if z.get("objectInstanceIds") is not None:
                cur["objectInstanceIds"] = _ensure_int_list(z["objectInstanceIds"])
                cur["_ids_tracked"] = True

        for p in gsm.get("players") or []:
            seat = int(p.get("systemSeatNumber") or p.get("controllerSeatId") or 0)
            if not seat:
                continue
            pi = self.players.setdefault(seat, PlayerInfo(seat_id=seat))
            if "lifeTotal" in p:
                pi.life_total = int(p["lifeTotal"])
            if "manaPool" in p and isinstance(p["manaPool"], list):
                pi.mana_pool = p["manaPool"]

        turn = gsm.get("turnInfo")
        if isinstance(turn, dict):
            self.turn = TurnInfo(
                turn_number=int(turn.get("turnNumber") or self.turn.turn_number or 0),
                active_player=int(turn.get("activePlayer") or self.turn.active_player or 0),
                priority_player=int(turn.get("priorityPlayer") or self.turn.priority_player or 0),
                decision_player=int(turn.get("decisionPlayer") or turn.get("priorityPlayer") or 0),
                phase=str(turn.get("phase") or ""),
                step=str(turn.get("step") or ""),
            )
            if self.turn.priority_player != self.local_seat_id and self.pending_decision:
                self.pending_decision = ""

        deleted = set(_ensure_int_list(gsm.get("diffDeletedInstanceIds") or []))
        if deleted:
            for z in self.zones.values():
                if "objectInstanceIds" in z:
                    z["objectInstanceIds"] = [iid for iid in z["objectInstanceIds"] if iid not in deleted]
            for iid in deleted:
                self.objects.pop(iid, None)

        for obj in gsm.get("gameObjects") or []:
            iid = int(obj.get("instanceId") or 0)
            if not iid:
                continue
            prev = self.objects.get(iid)
            grp_id = int(
                obj.get("grpId") or obj.get("objectSourceGrpId") or (prev.grp_id if prev else 0) or 0
            )
            zid = int(obj.get("zoneId") or (prev.zone_id if prev else 0) or 0)
            ztype = str((self.zones.get(zid) or {}).get("type") or (prev.zone_type if prev else "") or "")

            # GRE gameObjects emit numeric localization IDs in "name"; only trust non-numeric strings.
            raw_name = obj.get("name")
            name = (
                raw_name.strip()
                if isinstance(raw_name, str) and raw_name.strip() and not raw_name.strip().isdigit()
                else ""
            )
            type_line = prev.type_line if prev and grp_id == prev.grp_id else ""
            if not name and grp_id:
                if prev and prev.grp_id == grp_id and prev.name and not prev.name.startswith("Card #"):
                    name = prev.name
                    type_line = prev.type_line
                else:
                    name, type_line = self._resolve_card(grp_id)

            counters = {}
            for c in obj.get("counters") or []:
                ctype = str(c.get("type") or "")
                if ctype:
                    counters[ctype] = int(c.get("count") or 0)

            power = (obj.get("power") or {}).get("value") if isinstance(obj.get("power"), dict) else None
            tough = (
                (obj.get("toughness") or {}).get("value") if isinstance(obj.get("toughness"), dict) else None
            )
            owner_seat = int(obj.get("ownerSeatId") or (prev.owner_seat_id if prev else 0) or 0)
            controller_seat = int(
                obj.get("controllerSeatId") or (prev.controller_seat_id if prev else 0) or owner_seat or 0
            )
            if not self._local_seat_confirmed and ztype == "ZoneType_Hand" and grp_id > 0 and owner_seat > 0:
                self.local_seat_id = owner_seat
            self.objects[iid] = GameObject(
                instance_id=iid,
                grp_id=grp_id,
                owner_seat_id=owner_seat,
                controller_seat_id=controller_seat,
                zone_id=zid,
                zone_type=ztype,
                name=name or f"Card #{grp_id}",
                type_line=type_line,
                power=power,
                toughness=tough,
                is_tapped=bool(obj.get("isTapped")),
                is_attacking=bool(obj.get("attackState") == "AttackState_Attacking"),
                has_summoning_sickness=bool(obj.get("hasSummoningSickness")),
                counters=counters,
            )

    def _serialize_obj(self, obj: GameObject) -> dict[str, Any]:
        return {
            "instance_id": obj.instance_id,
            "grp_id": obj.grp_id,
            "name": obj.name,
            "type_line": obj.type_line,
            "owner_seat_id": obj.owner_seat_id,
            "controller_seat_id": obj.controller_seat_id,
            "power": obj.power,
            "toughness": obj.toughness,
            "is_tapped": obj.is_tapped,
            "is_attacking": obj.is_attacking,
            "has_summoning_sickness": obj.has_summoning_sickness,
            "counters": dict(obj.counters),
        }

    def get_snapshot(self) -> dict[str, Any]:
        with self._lock:
            local = self.local_seat_id
            opp = next((s for s in self.players if s != local), 2 if local == 1 else 1)

            def _zone_count(ztype: str, owner: int) -> int | None:
                for z in self.zones.values():
                    if z.get("type") != ztype:
                        continue
                    try:
                        z_owner = int(z.get("ownerSeatId") or 0)
                    except (TypeError, ValueError):
                        z_owner = 0
                    if z_owner == owner and z.get("_ids_tracked"):
                        return len(z.get("objectInstanceIds") or [])
                return None

            def zone_items(zkey: str, controller: int | None = None) -> list[dict[str, Any]]:
                out = []
                for obj in self.objects.values():
                    mapped = _ZONE_NAMES.get(obj.zone_type, "")
                    if mapped != zkey:
                        continue
                    z = self.zones.get(obj.zone_id)
                    if z is not None and z.get("_ids_tracked"):
                        if obj.instance_id not in (z.get("objectInstanceIds") or ()):
                            continue
                    if controller is not None and (obj.controller_seat_id or obj.owner_seat_id) != controller:
                        continue
                    out.append(self._serialize_obj(obj))
                return out

            you_p = self.players.get(local, PlayerInfo(seat_id=local))
            opp_p = self.players.get(opp, PlayerInfo(seat_id=opp))

            opp_hand_items = zone_items("hand", opp)
            counted_opp_hand = _zone_count("ZoneType_Hand", opp)
            opp_hand_count = counted_opp_hand if counted_opp_hand is not None else len(opp_hand_items)
            revealed_hand = [c for c in opp_hand_items if int(c.get("grp_id") or 0) > 0]
            if opp_hand_count >= 0 and len(revealed_hand) > opp_hand_count:
                revealed_hand = revealed_hand[-opp_hand_count:] if opp_hand_count > 0 else []

            return {
                "match_id": self.match_id,
                "game_state_id": self.game_state_id,
                "local_seat_id": local,
                "game_over": self.game_over,
                "result": self.result,
                "pending_decision": self.pending_decision,
                "turn": {
                    "turn_number": self.turn.turn_number,
                    "active_player": self.turn.active_player,
                    "priority_player": self.turn.priority_player,
                    "decision_player": self.turn.decision_player,
                    "phase": self.turn.phase,
                    "step": self.turn.step,
                },
                "you": {
                    "seat_id": local,
                    "name": you_p.name or "You",
                    "life": you_p.life_total,
                    "library_count": _zone_count("ZoneType_Library", local),
                    "hand": zone_items("hand", local),
                    "battlefield": zone_items("battlefield", local),
                    "graveyard": zone_items("graveyard", local),
                    "command": zone_items("command", local),
                },
                "opponent": {
                    "seat_id": opp,
                    "name": opp_p.name or "Opponent",
                    "life": opp_p.life_total,
                    "hand_count": opp_hand_count,
                    "library_count": _zone_count("ZoneType_Library", opp),
                    "revealed_hand": revealed_hand,
                    "battlefield": zone_items("battlefield", opp),
                    "graveyard": zone_items("graveyard", opp),
                    "command": zone_items("command", opp),
                },
                "stack": zone_items("stack"),
                "exile": zone_items("exile"),
            }

    def get_zones_debug_summary(self) -> list[dict[str, Any]]:
        """Return compact zone metadata for local debug reports."""
        with self._lock:
            out: list[dict[str, Any]] = []
            for zid in sorted(self.zones):
                z = self.zones[zid]
                ids = list(z.get("objectInstanceIds") or [])
                out.append(
                    {
                        "zone_id": zid,
                        "type": z.get("type") or "",
                        "owner_seat_id": z.get("ownerSeatId"),
                        "visibility": z.get("visibility") or "",
                        "ids_tracked": bool(z.get("_ids_tracked")),
                        "object_count": len(ids),
                        "sample_ids": ids[:10],
                    }
                )
            return out

    def format_board_summary(self) -> str:
        snap = self.get_snapshot()
        t = snap["turn"]
        you = snap["you"]
        opp = snap["opponent"]

        def fmt_perm(c: dict[str, Any]) -> str:
            stats = f" {c['power']}/{c['toughness']}" if c["power"] is not None else ""
            flags = []
            if c.get("is_tapped"):
                flags.append("tapped")
            if c.get("is_attacking"):
                flags.append("attacking")
            suffix = f" ({', '.join(flags)})" if flags else ""
            return f"{c['name']}{stats}{suffix}"

        opp_label = (
            f"Opponent ({opp['name']})" if opp.get("name") and opp["name"] != "Opponent" else "Opponent"
        )
        opp_details = [f"hand: {opp['hand_count']}"]
        if opp.get("library_count") is not None:
            opp_details.append(f"deck: {opp['library_count']}")
        you_deck = f" (deck: {you['library_count']})" if you.get("library_count") is not None else ""

        lines = [
            f"Turn {t['turn_number']} | Phase: {t['phase']} {t['step']} | Priority seat: {t['priority_player']} (You={you['seat_id']})",
            f"Life — You{you_deck}: {you['life']} | {opp_label}: {opp['life']} ({', '.join(opp_details)})",
            "Your Hand: " + (", ".join(c["name"] for c in you["hand"]) or "(empty)"),
            "Your Board: " + (", ".join(fmt_perm(c) for c in you["battlefield"]) or "(empty)"),
            "Opp Board: " + (", ".join(fmt_perm(c) for c in opp["battlefield"]) or "(empty)"),
        ]
        if you.get("command"):
            lines.append("Your Command: " + ", ".join(c["name"] for c in you["command"]))
        if opp.get("command"):
            lines.append("Opp Command: " + ", ".join(c["name"] for c in opp["command"]))
        if opp.get("revealed_hand"):
            lines.append("Opp Revealed Hand: " + ", ".join(c["name"] for c in opp["revealed_hand"]))
        if snap["stack"]:
            lines.append("Stack (top first): " + ", ".join(c["name"] for c in snap["stack"]))
        if snap["pending_decision"]:
            lines.append(f"Pending Decision: {snap['pending_decision']}")
        return "\n".join(lines)


def create_game_state_handler(game_state: GameState) -> Callable[[dict[str, Any]], None]:
    """Build a LogParser handler dispatching GRE and match-room events into ``game_state``."""

    def handle(payload: dict[str, Any]) -> None:
        if "matchGameRoomStateChangedEvent" in payload or "gameRoomInfo" in payload:
            game_state.apply_match_room_event(payload)
        else:
            game_state.apply_gre_event(payload)

    return handle
