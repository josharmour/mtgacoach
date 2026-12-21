"""Game-state model types for arenamcp.

Enums and dataclasses extracted from arenamcp.gamestate (2026-07-23) —
pure data types with no dependency on the GameState state machine.
Re-exported from arenamcp.gamestate for backwards compatibility.
"""

from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from arenamcp.player_protection import (
    PROTECTION_FROM_EVERYTHING_ABILITY_GRP_IDS,
    active_player_protection,
)


class ZoneType(Enum):
    """Zone types in MTGA."""

    BATTLEFIELD = "ZoneType_Battlefield"
    HAND = "ZoneType_Hand"
    GRAVEYARD = "ZoneType_Graveyard"
    EXILE = "ZoneType_Exile"
    LIBRARY = "ZoneType_Library"
    STACK = "ZoneType_Stack"
    LIMBO = "ZoneType_Limbo"
    COMMAND = "ZoneType_Command"
    PENDING = "ZoneType_Pending"
    REVEALED = "ZoneType_Revealed"
    UNKNOWN = "Unknown"


class GameObjectKind(Enum):
    """Game object types from GRE protobuf (GameObjectType enum)."""

    NONE = "GameObjectType_None"
    CARD = "GameObjectType_Card"
    TOKEN = "GameObjectType_Token"
    ABILITY = "GameObjectType_Ability"
    EMBLEM = "GameObjectType_Emblem"
    SPLIT_CARD = "GameObjectType_SplitCard"
    SPLIT_LEFT = "GameObjectType_SplitLeft"
    SPLIT_RIGHT = "GameObjectType_SplitRight"
    REVEALED_CARD = "GameObjectType_RevealedCard"
    TRIGGER_HOLDER = "GameObjectType_TriggerHolder"
    ADVENTURE = "GameObjectType_Adventure"
    MDFC_BACK = "GameObjectType_MDFCBack"
    DISTURB_BACK = "GameObjectType_DisturbBack"
    BOON = "GameObjectType_Boon"
    PROTOTYPE_FACET = "GameObjectType_PrototypeFacet"
    ROOM_LEFT = "GameObjectType_RoomLeft"
    ROOM_RIGHT = "GameObjectType_RoomRight"
    OMEN = "GameObjectType_Omen"
    UNKNOWN = "Unknown"


@dataclass
class GameObject:
    """A game object (card, token, ability, etc.) in the game."""

    instance_id: int
    grp_id: int
    zone_id: int
    owner_seat_id: int
    controller_seat_id: int | None = None
    visibility: str | None = None
    # GRE GameObjectInfo.viewers: seats explicitly authorized to inspect a
    # Visibility_Private object (e.g. Heist, Thoughtseize, face-down exile).
    viewers: list[int] = field(default_factory=list)
    card_types: list[str] = field(default_factory=list)
    subtypes: list[str] = field(default_factory=list)
    power: int | None = None
    toughness: int | None = None
    is_tapped: bool = False
    # For abilities: instance_id of the source permanent
    parent_instance_id: int | None = None
    # For summoning sickness tracking
    turn_entered_battlefield: int = -1
    # True only if this object entered the battlefield via the "play land"
    # action (ZoneTransferReason.PlayLand). Lands put onto the battlefield by
    # spells/abilities (Rampant Growth → "Put", Goldspan → "Resolve" cast,
    # etc.) leave this False so they aren't counted as the turn's land drop.
    entered_via_play_land: bool = False
    # Whether this permanent entered the battlefield via resolving a cast spell
    # (ZoneTransfer category == "Resolve") vs being put/returned/flickered onto
    # the battlefield (False). None when battlefield entry provenance is unknown.
    entered_from_cast: bool | None = None
    # Combat status
    is_attacking: bool = False
    is_blocking: bool = False
    # What an attacker attacks (GameObjectInfo.attackInfo.targetId): a seat id
    # for a player, an instance id for a planeswalker or battle.
    attack_target_id: int | None = None
    # GameObjectInfo.hasSummoningSickness: under its controller's control
    # since before their most recent turn began? (haste still lets it attack)
    summoning_sickness: bool = False
    # GRE object kind (Card, Token, Ability, Emblem, MDFC, etc.)
    object_kind: GameObjectKind = GameObjectKind.UNKNOWN
    # Counters on this object: {"counter_type": count}
    counters: dict[str, int] = field(default_factory=dict)
    # ── Phase 1 turbo-charge fields (from GRE annotations) ──
    # Modified stats (actual values after continuous effects)
    modified_power: int | None = None
    modified_toughness: int | None = None
    modified_cost: str | None = None
    modified_colors: list[str] | None = None
    modified_types: list[str] | None = None
    modified_name: str | None = None
    # Granted/lost abilities
    granted_abilities: list[str] = field(default_factory=list)
    removed_abilities: list[str] = field(default_factory=list)
    # Turn-specific state
    damaged_this_turn: bool = False
    # GameObjectInfo.damage: damage marked on it now (cleared at cleanup)
    damage: int = 0
    crewed_this_turn: bool = False
    saddled_this_turn: bool = False
    # Phasing
    is_phased_out: bool = False
    # Class/Saga level
    class_level: int | None = None
    # Copy source
    copied_from_grp_id: int | None = None
    # Targeting info: list of instance_ids this object is targeting
    targeting: list[int] = field(default_factory=list)
    # Color production (mana abilities)
    color_production: list[str] = field(default_factory=list)
    # Combat keywords the object has now (printed or granted), from its GRE abilities
    keywords: list[str] = field(default_factory=list)
    # Every ability grpId the object has now, printed and granted alike, one
    # entry per instance (GameObjectInfo.uniqueAbilities). A Skyward Spider
    # wearing Sheltered by Ghosts lists ward {2} (141939) twice (2026-10-19).
    ability_grp_ids: list[int] = field(default_factory=list)
    native_abilities_incomplete: bool = False
    # Persistent LinkInfo choices, keyed by the choosing ability grpId. A
    # control change does not change the chosen player; a zone change does.
    chosen_player_links: dict[int, int] = field(default_factory=dict)
    # GameObjectInfo.isFacedown (Morph, Disguise, Manifest, Cloak; grpId 3 for the opponent's),
    # and why, from the FaceDown annotation's REASON (ReasonFaceDown: 6 = Disguise).
    face_down: bool = False
    face_down_reason: int | None = None
    # An attacker's fate once blocks are declared (GameObjectInfo.blockState on the attacker:
    # BlockState_Blocked / BlockState_Unblocked): True / False, None before blocks or for a
    # non-attacker. Sneak returns an *unblocked* attacker (ledger #156, match be1a945f).
    is_blocked: bool | None = None
    # A token's creator (ledger #185): the card (GameObjectInfo.objectSourceGrpId), and from the
    # TokenCreated annotation the creating ability (the affector's grpId) and the permanent it
    # belongs to (the affector's parentId). Lagomos's Elemental is sacrificed at the next end
    # step by the ability that made it; the token's own text says nothing (token_lifetime.py).
    token_source_grp_id: int | None = None
    token_creator_ability_grp_id: int | None = None
    token_creator_id: int | None = None

    # None means absent in an old snapshot; [] is authoritative nonlegendary.
    super_types: list[str] | None = None

    def to_dict(self) -> dict:
        """Convert to simple dict for snapshot serialization."""
        result = {
            "instance_id": self.instance_id,
            "grp_id": self.grp_id,
            "zone_id": self.zone_id,
            "owner_seat_id": self.owner_seat_id,
            "controller_seat_id": self.controller_seat_id,
            "visibility": self.visibility,
            "card_types": self.card_types,
            "subtypes": self.subtypes,
            "power": self.power,
            "toughness": self.toughness,
            "is_tapped": self.is_tapped,
            "turn_entered_battlefield": self.turn_entered_battlefield,
            "is_attacking": self.is_attacking,
            "is_blocking": self.is_blocking,
            "object_kind": self.object_kind.name,
        }
        if self.super_types is not None:
            result["super_types"] = list(self.super_types)
        if self.viewers:
            result["viewers"] = list(self.viewers)
        if self.counters:
            result["counters"] = self.counters
        if self.is_attacking and self.attack_target_id is not None:
            result["attack_target_id"] = self.attack_target_id
        if self.summoning_sickness:
            result["summoning_sickness"] = True
        if self.parent_instance_id is not None:
            result["parent_instance_id"] = self.parent_instance_id
        # Phase 1 turbo-charge fields — only include when set to keep payloads lean
        if self.modified_power is not None:
            result["modified_power"] = self.modified_power
        if self.modified_toughness is not None:
            result["modified_toughness"] = self.modified_toughness
        if self.modified_cost is not None:
            result["modified_cost"] = self.modified_cost
        if self.modified_colors is not None:
            result["modified_colors"] = self.modified_colors
        if self.modified_types:
            result["modified_types"] = self.modified_types
        if self.modified_name:
            result["modified_name"] = self.modified_name
        if self.granted_abilities:
            result["granted_abilities"] = self.granted_abilities
        if self.keywords:
            result["keywords"] = list(self.keywords)
        if self.native_abilities_incomplete:
            result["native_abilities_incomplete"] = True
        if self.ability_grp_ids:
            result["ability_grp_ids"] = list(self.ability_grp_ids)
        if self.chosen_player_links:
            result["chosen_player_links"] = dict(self.chosen_player_links)
            protected = active_player_protection(self.chosen_player_links, self.ability_grp_ids)
            if protected:
                result["protection_from_players"] = protected
        if self.is_blocked is not None and self.is_attacking:
            result["is_blocked"] = self.is_blocked
        if self.removed_abilities:
            result["removed_abilities"] = self.removed_abilities
        if self.damaged_this_turn:
            result["damaged_this_turn"] = True
        if self.damage:
            result["damage"] = self.damage
        if self.crewed_this_turn:
            result["crewed_this_turn"] = True
        if self.saddled_this_turn:
            result["saddled_this_turn"] = True
        if self.is_phased_out:
            result["is_phased_out"] = True
        if self.entered_via_play_land:
            result["entered_via_play_land"] = True
        if self.entered_from_cast is not None:
            result["entered_from_cast"] = self.entered_from_cast
        if self.class_level is not None:
            result["class_level"] = self.class_level
        if self.copied_from_grp_id is not None:
            result["copied_from_grp_id"] = self.copied_from_grp_id
        if self.targeting:
            result["targeting"] = self.targeting
        if self.color_production:
            result["color_production"] = self.color_production
        if self.face_down:
            result["face_down"] = True
            if self.face_down_reason is not None:
                result["face_down_reason"] = self.face_down_reason
        for key in ("token_source_grp_id", "token_creator_ability_grp_id", "token_creator_id"):
            value = getattr(self, key)
            if value:
                result[key] = value
        return result


def is_object_visible_to_seat(obj: Any, seat_id: int | None) -> bool:
    """Return True when ``obj`` is legally visible to ``seat_id``.

    Fails closed on face-down objects, sentinel prints (``grp_id <= 4``), and
    ``Visibility_Hidden``. Public objects are visible; private objects with an
    explicit GRE ``viewers`` list are visible only to seats listed there (for
    both opponent cards revealed via Heist/hand inspection and owned private
    cards); private/unspecified owned objects without an explicit ``viewers``
    list remain visible to their owner.
    """
    if obj is None:
        return False
    if getattr(obj, "face_down", False):
        return False
    if getattr(obj, "face_down_reason", None) not in (None, 0, ""):
        return False
    raw_grp_id = getattr(obj, "grp_id", 0)
    if isinstance(raw_grp_id, bool):
        return False
    try:
        grp_id = int(raw_grp_id or 0)
    except (TypeError, ValueError):
        return False
    if grp_id <= 4:
        return False
    visibility = getattr(obj, "visibility", None)
    if visibility == "Visibility_Hidden":
        return False
    if visibility == "Visibility_Public":
        return True
    if type(seat_id) is not int or seat_id <= 0:
        return False
    raw_viewers = getattr(obj, "viewers", None)
    if visibility == "Visibility_Private":
        if raw_viewers:
            return any(type(viewer) is int and viewer == seat_id for viewer in raw_viewers)
        return getattr(obj, "owner_seat_id", None) == seat_id
    return getattr(obj, "owner_seat_id", None) == seat_id and not raw_viewers


@dataclass
class Zone:
    """A game zone (battlefield, hand, etc.)."""

    zone_id: int
    zone_type: ZoneType
    owner_seat_id: int | None = None
    object_instance_ids: list[int] = field(default_factory=list)
    # Missing GRE membership is different from an explicitly empty zone.
    object_ids_known: bool = False

    def to_dict(self) -> dict:
        """Convert to simple dict for snapshot."""
        return {
            "zone_id": self.zone_id,
            "zone_type": self.zone_type.name,  # Enum to string
            "owner_seat_id": self.owner_seat_id,
            "object_instance_ids": self.object_instance_ids,
            "object_ids_known": self.object_ids_known,
        }


@dataclass
class Player:
    """A player in the game."""

    seat_id: int
    life_total: int = 20
    lands_played: int = 0
    mana_pool: dict[str, int] = field(default_factory=dict)
    team_id: int | None = None
    status: str = ""
    # PlayerInfo.controllerSeatId: another seat while that player controls
    # this one's turn (Emrakul, the Promised End / Mindslaver).
    controller_seat_id: int | None = None
    # Life gained, summed from the log's AnnotationType_ModifiedLife gains
    # ("where X is the amount of life you gained this turn", "for every 3
    # life you gained this game"). The turn counter resets on each new turn.
    life_gained_this_turn: int = 0
    life_gained_this_game: int = 0
    counters: dict[str, int] = field(default_factory=dict)
    has_enduring_story: bool | None = None  # public persistent Storied designation
    # Player-targeted abilities granted by GRE AnnotationType_AddAbility
    # (e.g. grpId 266 = Protection from Everything).
    ability_grp_ids: list[int] = field(default_factory=list)
    # PlayerInfo.mulliganCount from GRE GameStateMessage / MulliganReq (None until observed).
    mulligan_count: int | None = None

    def to_dict(self) -> dict:
        ability_grp_ids = sorted(self.ability_grp_ids)
        result = {
            "seat_id": self.seat_id,
            "life_total": self.life_total,
            "life_gained_this_turn": self.life_gained_this_turn,
            "life_gained_this_game": self.life_gained_this_game,
            "counters": dict(self.counters),
            "lands_played": self.lands_played,
            "mana_pool": self.mana_pool,
            "has_enduring_story": self.has_enduring_story,
            "team_id": self.team_id,
            "status": self.status,
            "controller_seat_id": self.controller_seat_id,
            "ability_grp_ids": ability_grp_ids,
            "protection_from_everything": bool(
                PROTECTION_FROM_EVERYTHING_ABILITY_GRP_IDS.intersection(ability_grp_ids)
            ),
        }
        if self.mulligan_count is not None:
            result["mulligan_count"] = self.mulligan_count
        return result


@dataclass
class TurnInfo:
    """Current turn information."""

    turn_number: int = 0
    active_player: int = 0
    priority_player: int = 0
    phase: str = ""
    step: str = ""
    # turnInfo.decisionPlayer: whose decision the pending request is — the
    # opponent's seat when we answer for them during a controlled turn.
    decision_player: int = 0

    def to_dict(self) -> dict:
        return {
            "turn_number": self.turn_number,
            "active_player": self.active_player,
            "priority_player": self.priority_player,
            "phase": self.phase,
            "step": self.step,
            "decision_player": self.decision_player,
        }


def _parse_zone_type(value: Any) -> ZoneType:
    """Best-effort ZoneType parser for persisted checkpoint data."""
    if isinstance(value, ZoneType):
        return value
    if isinstance(value, str):
        member = ZoneType.__members__.get(value)
        if member is not None:
            return member
        try:
            return ZoneType(value)
        except ValueError:
            pass
    return ZoneType.UNKNOWN


def _parse_object_kind(value: Any) -> GameObjectKind:
    """Best-effort GameObjectKind parser for persisted checkpoint data."""
    if isinstance(value, GameObjectKind):
        return value
    if isinstance(value, str):
        member = GameObjectKind.__members__.get(value)
        if member is not None:
            return member
        try:
            return GameObjectKind(value)
        except ValueError:
            pass
    return GameObjectKind.UNKNOWN
