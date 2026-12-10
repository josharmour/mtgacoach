"""Unified card database interface with fallback chain.

Provides a common protocol for card lookups across multiple data sources
(MTGA local DB, MTGJSON, Scryfall) and a FallbackCardDatabase that tries
each source in order until a result is found.
"""

import copy
import logging
import re
import threading
from dataclasses import dataclass, field, is_dataclass, replace
from typing import Any, Protocol, runtime_checkable

from arenamcp.card_facts.source_identity import single_face_source

logger = logging.getLogger(__name__)

# MTGA's ``Cards.Types`` column is a comma-separated list of numeric CardType
# enum ids ("5" = Land, "1,2" = Artifact Creature).  It used to be handed to
# callers as ``CardInfo.type_line``, which made a lookup that had produced
# nothing useful indistinguishable from a real answer: ``"land" in type_line``
# is False for "5", so a battlefield full of Plains rendered as "Mana: 0" and
# every affordability tag in the prompt was wrong.  Nothing may present one of
# these as a type line.
_NUMERIC_TYPE_CODE_RE = re.compile(r"^\s*\d+(?:\s*,\s*\d+)*\s*$")


def is_bogus_type_line(type_line: str | None) -> bool:
    """True if ``type_line`` is a placeholder/encoding artefact, not a type line.

    A real type line always contains a word ("Land", "Creature — Spider").
    A bare number, or a comma-separated list of numbers, is MTGA's internal
    type-code encoding leaking through and must be treated as *unknown*
    rather than as data.
    """
    if not type_line:
        return False  # empty is honestly-unknown, handled separately
    return bool(_NUMERIC_TYPE_CODE_RE.match(type_line))


def is_unknown_card_name(name: str | None) -> bool:
    """Match lookup sentinels, not real names such as Unknown Shores."""
    return not name or bool(
        re.fullmatch(r"Unknown(?: Card)?(?:[_ ]#?\d+|#\d+|_?\s*\(\d+\))?", name, re.IGNORECASE)
    )


@dataclass
class CardInfo:
    """Unified card data returned by all card database implementations.

    This is the common currency for card lookups across all sources.
    Fields that a source cannot provide are left as their defaults.
    """

    name: str
    oracle_text: str = ""
    type_line: str = ""
    mana_cost: str = ""
    cmc: float = 0.0
    colors: list[str] = field(default_factory=list)
    arena_id: int = 0
    scryfall_uri: str = ""
    source: str = ""  # Which database provided this result
    keywords: list[str] = field(default_factory=list)
    produced_mana: list[str] = field(default_factory=list)
    color_identity: list[str] = field(default_factory=list)
    related_tokens: list[str] = field(default_factory=list)
    legalities: dict[str, str] = field(default_factory=dict)
    rarity: str = ""
    power: str = ""
    toughness: str = ""
    related_faces: list[dict[str, Any]] = field(default_factory=list)
    is_token: bool = False
    linked_face_ids: list[int] = field(default_factory=list)
    card_faces: list[dict[str, Any]] = field(default_factory=list)
    layout: str | None = None
    single_face_source: bool = True


@runtime_checkable
class CardDatabase(Protocol):
    """Protocol for card database implementations.

    Any class implementing get_card_by_arena_id and get_card_by_name
    with the correct signatures satisfies this protocol.
    """

    def get_card_by_arena_id(self, arena_id: int) -> CardInfo | None:
        """Look up a card by MTGA arena_id / grp_id.

        Args:
            arena_id: The MTGA arena ID of the card.

        Returns:
            CardInfo if found, None otherwise.
        """
        ...

    def get_card_by_name(self, name: str) -> CardInfo | None:
        """Look up a card by name.

        Args:
            name: The card name to search for.

        Returns:
            CardInfo if found, None otherwise.
        """
        ...


class ScryfallAdapter:
    """Adapts ScryfallCache to the CardDatabase protocol."""

    def __init__(self, scryfall_cache: Any) -> None:
        self._cache = scryfall_cache

    def get_card_by_arena_id(self, arena_id: int) -> CardInfo | None:
        card = self._cache.get_card_by_arena_id(arena_id)
        if card is None:
            return None
        return CardInfo(
            name=card.name or "",
            oracle_text=card.oracle_text or "",
            type_line=card.type_line or "",
            mana_cost=card.mana_cost or "",
            cmc=card.cmc or 0.0,
            colors=card.colors or [],
            arena_id=card.arena_id or 0,
            scryfall_uri=card.scryfall_uri or "",
            source="scryfall",
            card_faces=getattr(card, "card_faces", []),
            single_face_source=single_face_source(card),
            layout=getattr(card, "layout", None),
            rarity=getattr(card, "rarity", ""),
            power=getattr(card, "power", ""),
            toughness=getattr(card, "toughness", ""),
            color_identity=list(getattr(card, "color_identity", None) or []),
            legalities=dict(getattr(card, "legalities", None) or {}),
        )

    def get_card_by_name(self, name: str) -> CardInfo | None:
        card = self._cache.get_card_by_name(name)
        if card is None:
            return None
        return CardInfo(
            name=card.name or "",
            oracle_text=card.oracle_text or "",
            type_line=card.type_line or "",
            mana_cost=card.mana_cost or "",
            cmc=card.cmc or 0.0,
            colors=card.colors or [],
            arena_id=card.arena_id or 0,
            scryfall_uri=card.scryfall_uri or "",
            source="scryfall",
            card_faces=getattr(card, "card_faces", []),
            single_face_source=single_face_source(card),
            layout=getattr(card, "layout", None),
            rarity=getattr(card, "rarity", ""),
            power=getattr(card, "power", ""),
            toughness=getattr(card, "toughness", ""),
            color_identity=list(getattr(card, "color_identity", None) or []),
            legalities=dict(getattr(card, "legalities", None) or {}),
        )


class MTGJSONAdapter:
    """Adapts MTGJSONDatabase to the CardDatabase protocol."""

    def __init__(self, mtgjson_db: Any) -> None:
        self._db = mtgjson_db

    def get_card_by_arena_id(self, arena_id: int) -> CardInfo | None:
        if not self._db.available:
            return None
        # MTGJSONDatabase uses get_card() for arena_id lookups
        card = self._db.get_card(arena_id)
        if card is None:
            return None
        return CardInfo(
            name=card.name or "",
            oracle_text=card.oracle_text or "",
            type_line=card.type_line or "",
            mana_cost=card.mana_cost or "",
            cmc=card.cmc or 0.0,
            colors=card.colors or [],
            arena_id=card.arena_id or 0,
            source="mtgjson",
            single_face_source=single_face_source(card),
            layout=getattr(card, "layout", None),
        )

    def get_card_by_name(self, name: str) -> CardInfo | None:
        if not self._db.available:
            return None
        card = self._db.get_card_by_name(name)
        if card is None:
            return None
        return CardInfo(
            name=card.name or "",
            oracle_text=card.oracle_text or "",
            type_line=card.type_line or "",
            mana_cost=card.mana_cost or "",
            cmc=card.cmc or 0.0,
            colors=card.colors or [],
            arena_id=card.arena_id or 0,
            source="mtgjson",
            single_face_source=single_face_source(card),
            layout=getattr(card, "layout", None),
        )


class MTGADatabaseAdapter:
    """Adapts MTGADatabase to the CardDatabase protocol.

    Also exposes MTGA-specific features (ability text, batch lookups)
    that don't fit the generic protocol.

    A miss returns ``None``.  A hit never returns a numeric type code in
    ``type_line`` — it returns MTGA's real localized type line, or "" if the
    localization is missing.  Both of those are honest; "5" was not.
    """

    def __init__(self, mtga_db: Any) -> None:
        self._db = mtga_db

    @property
    def available(self) -> bool:
        """Check if the underlying MTGA database is available."""
        return self._db.available

    @staticmethod
    def _type_line(card: Any) -> str:
        """Real localized type line, never MTGA's numeric ``Types`` codes."""
        type_line = (getattr(card, "type_line", "") or "").strip()
        if is_bogus_type_line(type_line):
            logger.debug(
                "MTGA DB gave a numeric type code (%r) for grp_id %s — reporting unknown",
                type_line,
                getattr(card, "grp_id", "?"),
            )
            return ""
        return type_line

    @staticmethod
    def _colors(card: Any) -> list[str]:
        color_codes = {"1": "W", "2": "U", "3": "B", "4": "R", "5": "G"}
        colors = [color.strip().upper() for color in (card.colors or "").split(",")]
        return [
            color_codes.get(color, color)
            for color in colors
            if color in color_codes or color in {"W", "U", "B", "R", "G"}
        ]

    def get_card_by_arena_id(self, arena_id: int) -> CardInfo | None:
        if not self._db.available:
            return None
        card = self._db.get_card(arena_id)
        if card is None:
            return None
        return self._card_info(card)

    def _card_info(self, card: Any) -> CardInfo:
        from arenamcp.mana import mana_cost_to_cmc

        related_faces = []
        ids = getattr(card, "linked_face_ids", [])
        linked_ids = [gid for gid in ids if type(gid) is int and gid > 0] if type(ids) is list else []
        for grp_id in linked_ids:
            face = self._db.get_card(grp_id)
            if face is not None:
                related_faces.append(
                    {
                        "grp_id": face.grp_id,
                        "name": face.name,
                        "type_line": self._type_line(face),
                        "mana_cost": face.mana_cost,
                        "oracle_text": face.oracle_text,
                    }
                )
        mana_cost = getattr(card, "mana_cost", "") or ""
        return CardInfo(
            name=card.name or "",
            oracle_text=card.oracle_text or "",
            type_line=self._type_line(card),
            mana_cost=mana_cost,
            cmc=float(mana_cost_to_cmc(mana_cost)),
            colors=self._colors(card),
            arena_id=card.grp_id,
            source="mtgadb",
            rarity=getattr(card, "rarity", ""),
            power=getattr(card, "power", ""),
            toughness=getattr(card, "toughness", ""),
            related_faces=related_faces,
            linked_face_ids=linked_ids,
            single_face_source=single_face_source(card),
            layout=getattr(card, "layout", None),
            is_token=bool(getattr(card, "is_token", False)),
        )

    def get_card_by_name(self, name: str) -> CardInfo | None:
        """MTGA local DB does not support name-based lookups."""
        return None

    def get_ability_text(self, ability_id: int) -> str | None:
        """Look up text for an ability ID (MTGA-specific)."""
        return self._db.get_ability_text(ability_id)

    def get_prompt_text(self, prompt_id: int) -> str | None:
        """English template of a GRE prompt id (MTGA-specific)."""
        getter = getattr(self._db, "get_prompt_text", None)
        return getter(prompt_id) if callable(getter) else None

    def get_cards_batch(self, grp_ids: list[int]) -> dict[int, Any]:
        """Batch lookup (MTGA-specific). Returns raw MTGACard objects."""
        return self._db.get_cards_batch(grp_ids)

    def prewarm_cards(self, grp_ids: list[int]) -> dict[int, CardInfo]:
        """Pre-warm MTGA database card cache for GrpIds."""
        cards = self._db.prewarm_cards(grp_ids)
        res = {}
        for grp_id, card in cards.items():
            res[grp_id] = self._card_info(card)
        return res

    @property
    def raw(self) -> Any:
        """Access the underlying MTGADatabase for MTGA-specific operations."""
        return self._db


class NullCardDatabase:
    """No-op card database used when all initializations fail."""

    def get_card_by_arena_id(self, arena_id: int) -> CardInfo | None:
        return None

    def get_card_by_name(self, name: str) -> CardInfo | None:
        return None


class FallbackCardDatabase:
    """Card database that tries multiple sources in order.

    The default fallback chain is:
    1. MTGJSON (most complete oracle text, updated daily)
    2. MTGA local DB (has newest cards, tokens, digital-only)
    3. Scryfall (API fallback, rate-limited)

    For arena_id lookups, sources are tried in order. If a source returns
    a card without oracle_text, additional sources are consulted to enrich it.
    Name-based lookups follow the same pattern.
    """

    def __init__(self, sources: list[CardDatabase] | None = None) -> None:
        """Initialize with a list of CardDatabase sources.

        Args:
            sources: Ordered list of card databases to try. If None,
                     must be set later via set_sources().
        """
        self._sources: list[CardDatabase] = sources or []
        # Keep typed references for source-specific features
        self._mtga_adapter: MTGADatabaseAdapter | None = None
        for src in self._sources:
            if isinstance(src, MTGADatabaseAdapter):
                self._mtga_adapter = src
                break

    @property
    def sources(self) -> list[CardDatabase]:
        """Return the list of configured sources."""
        return list(self._sources)

    @staticmethod
    def _same_identity(left: str, right: str) -> bool:
        """Require the same named face; numeric IDs are not cross-source identity.

        Do not match a front face to a back face or to combined ``A // B``
        text. Exact combined names still match each other. Unknown names do
        not establish identity, even if both sources use the same placeholder.
        """
        left, right = " ".join(left.split()), " ".join(right.split())
        if is_unknown_card_name(left) or is_unknown_card_name(right):
            return False
        return left.casefold() == right.casefold()

    @staticmethod
    def _is_token(card: CardInfo) -> bool:
        if getattr(card, "is_token", False):
            return True
        return "token" in (card.type_line or "").lower()

    @staticmethod
    def _needs_enrichment(card: CardInfo) -> bool:
        """Check whether a card result is missing critical fields.

        Older MTGA databases may lack mana costs or localized types, which
        can be filled from MTGJSON/Scryfall by name.
        """
        if not card.mana_cost:
            # Lands and tokens legitimately have no mana cost, but non-land cards should
            card_types = getattr(card, "card_types", []) or []
            is_land = (
                any("land" in ct.lower() for ct in card_types) or "land" in (card.type_line or "").lower()
            )
            if not is_land and not FallbackCardDatabase._is_token(card):
                return True
        # A numeric type code is not a type line (defence in depth — the MTGA
        # adapter already refuses to emit one).
        if is_bogus_type_line(card.type_line):
            return True
        return bool(not card.type_line)

    def _enrich_from_name(self, card: CardInfo) -> None:
        """Fill in missing mana_cost / type_line / cmc by name lookup."""
        if is_unknown_card_name(card.name):
            return
        name_result = self.get_card_by_name(card.name)
        if name_result is None:
            return
        if not single_face_source(name_result):
            card.single_face_source = False
        # Tokens share names across cards with different abilities (e.g. a
        # vanilla 2/2 Wolf token from Ranger Class vs a Deathtouch Wolf token),
        # and mtgadb already resolved this token's exact AbilityIds.
        is_mtga_token = self._is_token(card) and card.source == "mtgadb"
        if not card.oracle_text and name_result.oracle_text and not is_mtga_token:
            card.oracle_text = name_result.oracle_text
        if self._needs_enrichment(card):
            # Only accept a type line that IS one. Enrichment previously took
            # any truthy value, so a source returning a numeric type code could
            # overwrite a correctly resolved type line with a meaningless one.
            if name_result.type_line and not is_bogus_type_line(name_result.type_line):
                card.type_line = name_result.type_line
            if name_result.mana_cost:
                card.mana_cost = name_result.mana_cost
            if name_result.cmc and not card.cmc:
                card.cmc = name_result.cmc
            if name_result.colors and not card.colors:
                card.colors = name_result.colors

    def get_card_by_arena_id(self, arena_id: int) -> CardInfo | None:
        """Look up a card by arena_id, trying each source in order.

        If a source returns a result without oracle_text, continues
        checking remaining sources and merges in the oracle_text.
        After all sources are tried, enriches missing fields (mana_cost,
        type_line) via name-based lookup.
        """
        best: CardInfo | None = None

        for source in self._sources:
            try:
                result = source.get_card_by_arena_id(arena_id)
            except Exception as exc:
                logger.debug(
                    "Card lookup failed in %s for arena_id %d: %s",
                    type(source).__name__,
                    arena_id,
                    exc,
                )
                continue

            if result is None:
                continue

            if best is None:
                best = result
            elif not self._same_identity(best.name, result.name):
                # Arena and third-party IDs can collide (Island vs Plains).
                # Never graft another card/face's rules or costs onto best.
                continue

            if best is not result and not single_face_source(result):
                best.single_face_source = False
            # If we have oracle_text AND don't need enrichment, we're done
            if best.oracle_text and not self._needs_enrichment(best):
                # A complete third-party front can conceal the installed Arena
                # print's linked face. Consult only the local reader, never an API.
                native = self.get_raw_mtgadb()
                if isinstance(source, MTGJSONAdapter) and native is not None:
                    if not native.available:
                        best.single_face_source = False
                        return best
                    try:
                        local = native.get_card(arena_id)
                    except (OSError, ValueError, RuntimeError):
                        local = None
                        best.single_face_source = False
                    if local is not None and (
                        not self._same_identity(best.name, local.name) or not single_face_source(local)
                    ):
                        best.single_face_source = False
                return best

            # Merge oracle_text from this source into best
            if result.oracle_text and not best.oracle_text:
                best.oracle_text = result.oracle_text
            # Merge other fields if they're better
            if result.type_line and (not best.type_line or self._needs_enrichment(best)):
                if not is_bogus_type_line(result.type_line):
                    best.type_line = result.type_line
            if result.mana_cost and not best.mana_cost:
                best.mana_cost = result.mana_cost
            if result.cmc and not best.cmc:
                best.cmc = result.cmc
            if result.colors and not best.colors:
                best.colors = result.colors
            if result.scryfall_uri and not best.scryfall_uri:
                best.scryfall_uri = result.scryfall_uri

        # Enrich missing fields (mana_cost, type_line) via name lookup
        if best and self._needs_enrichment(best):
            self._enrich_from_name(best)

        # Last resort: if we have a name but no oracle_text at all (skip tokens
        # resolved by mtgadb, whose empty oracle_text means a vanilla token).
        if (
            best
            and not best.oracle_text
            and not is_unknown_card_name(best.name)
            and not (self._is_token(best) and best.source == "mtgadb")
        ):
            self._enrich_from_name(best)

        return best

    @staticmethod
    def _clone_card_result(card: Any) -> Any:
        """Return a shallow clone so merging never mutates source-owned objects."""
        if is_dataclass(card) and not isinstance(card, type):
            return replace(card)
        return copy.copy(card)

    @staticmethod
    def _str_field(card: Any, attr: str) -> str:
        val = getattr(card, attr, "")
        return val if isinstance(val, str) else ""

    @staticmethod
    def _int_field(card: Any, attr: str) -> int:
        val = getattr(card, attr, 0)
        if isinstance(val, bool) or not isinstance(val, (int, float, str)):
            return 0
        try:
            return int(val)
        except (TypeError, ValueError):
            return 0

    def _is_name_result_complete(self, card: Any) -> bool:
        """True when a name lookup already has rules, type/cost, Arena ID, rarity, and legalities."""
        if not self._str_field(card, "oracle_text"):
            return False
        type_line = self._str_field(card, "type_line")
        if not type_line or is_bogus_type_line(type_line):
            return False
        try:
            if self._needs_enrichment(card):
                return False
        except (AttributeError, TypeError):
            return False
        if self._int_field(card, "arena_id") <= 0:
            return False
        if not self._str_field(card, "rarity"):
            return False
        legalities = getattr(card, "legalities", None)
        if not isinstance(legalities, dict) or not legalities:
            return False
        return True

    def get_card_by_name(self, name: str) -> CardInfo | None:
        """Look up a card by name, merging missing fields across identity-matched sources."""
        best: CardInfo | None = None
        cloned = False

        for source in self._sources:
            try:
                result = source.get_card_by_name(name)
            except Exception as exc:
                logger.debug(
                    "Card name lookup failed in %s for '%s': %s",
                    type(source).__name__,
                    name,
                    exc,
                )
                continue

            if result is None or not self._same_identity(name, result.name):
                continue

            if best is None:
                best = result
                if self._is_name_result_complete(best):
                    return best
                continue

            if not cloned:
                best = self._clone_card_result(best)
                cloned = True

            if not single_face_source(result):
                best.single_face_source = False

            res_aid = self._int_field(result, "arena_id")
            if res_aid > 0 and self._int_field(best, "arena_id") <= 0:
                best.arena_id = res_aid

            res_rarity = self._str_field(result, "rarity")
            if res_rarity and not self._str_field(best, "rarity"):
                best.rarity = res_rarity

            res_legalities = getattr(result, "legalities", None)
            best_legalities = getattr(best, "legalities", None)
            if (
                isinstance(res_legalities, dict)
                and res_legalities
                and not (isinstance(best_legalities, dict) and best_legalities)
            ):
                best.legalities = dict(res_legalities)

            res_ci = getattr(result, "color_identity", None)
            best_ci = getattr(best, "color_identity", None)
            if (
                isinstance(res_ci, (list, tuple, set))
                and res_ci
                and not (isinstance(best_ci, (list, tuple, set)) and best_ci)
            ):
                best.color_identity = list(res_ci)

            res_oracle = self._str_field(result, "oracle_text")
            if res_oracle and not self._str_field(best, "oracle_text"):
                best.oracle_text = res_oracle

            res_type = self._str_field(result, "type_line")
            best_type = self._str_field(best, "type_line")
            if (
                res_type
                and not is_bogus_type_line(res_type)
                and (not best_type or is_bogus_type_line(best_type))
            ):
                best.type_line = res_type

            res_cost = self._str_field(result, "mana_cost")
            if res_cost and not self._str_field(best, "mana_cost"):
                best.mana_cost = res_cost

            res_cmc = getattr(result, "cmc", 0.0)
            best_cmc = getattr(best, "cmc", 0.0)
            if (
                isinstance(res_cmc, (int, float))
                and not isinstance(res_cmc, bool)
                and res_cmc
                and not (isinstance(best_cmc, (int, float)) and not isinstance(best_cmc, bool) and best_cmc)
            ):
                best.cmc = res_cmc

            res_colors = getattr(result, "colors", None)
            best_colors = getattr(best, "colors", None)
            if (
                isinstance(res_colors, (list, tuple, set))
                and res_colors
                and not (isinstance(best_colors, (list, tuple, set)) and best_colors)
            ):
                best.colors = list(res_colors)

            res_uri = self._str_field(result, "scryfall_uri")
            if res_uri and not self._str_field(best, "scryfall_uri"):
                best.scryfall_uri = res_uri

            res_power = self._str_field(result, "power")
            if res_power and not self._str_field(best, "power"):
                best.power = res_power

            res_toughness = self._str_field(result, "toughness")
            if res_toughness and not self._str_field(best, "toughness"):
                best.toughness = res_toughness

            res_kw = getattr(result, "keywords", None)
            best_kw = getattr(best, "keywords", None)
            if (
                isinstance(res_kw, (list, tuple, set))
                and res_kw
                and not (isinstance(best_kw, (list, tuple, set)) and best_kw)
            ):
                best.keywords = list(res_kw)

            res_prod = getattr(result, "produced_mana", None)
            best_prod = getattr(best, "produced_mana", None)
            if (
                isinstance(res_prod, (list, tuple, set))
                and res_prod
                and not (isinstance(best_prod, (list, tuple, set)) and best_prod)
            ):
                best.produced_mana = list(res_prod)

            res_faces = getattr(result, "card_faces", None)
            best_faces = getattr(best, "card_faces", None)
            if (
                isinstance(res_faces, (list, tuple))
                and res_faces
                and not (isinstance(best_faces, (list, tuple)) and best_faces)
            ):
                best.card_faces = list(res_faces)

            res_layout = self._str_field(result, "layout")
            if res_layout and not self._str_field(best, "layout"):
                best.layout = res_layout

            if self._is_name_result_complete(best):
                return best

        return best

    def get_ability_text(self, ability_id: int) -> str | None:
        """Look up ability text (delegates to MTGA adapter if available)."""
        if self._mtga_adapter:
            return self._mtga_adapter.get_ability_text(ability_id)
        return None

    def get_prompt_text(self, prompt_id: int) -> str | None:
        """English template of a GRE prompt id (delegates to the MTGA adapter if available)."""
        if self._mtga_adapter:
            return self._mtga_adapter.get_prompt_text(prompt_id)
        return None

    def prewarm_cards(self, grp_ids: list[int]) -> dict[int, CardInfo]:
        """Pre-warm card database lookups for GrpIds across sources."""
        if self._mtga_adapter:
            return self._mtga_adapter.prewarm_cards(grp_ids)
        return {}

    def get_raw_mtgadb(self) -> Any | None:
        """Get the underlying MTGADatabase for MTGA-specific operations.

        Returns None if MTGA database is not available.
        """
        if self._mtga_adapter:
            return self._mtga_adapter.raw
        return None


def create_card_database(
    scryfall_cache: Any | None = None,
    mtgjson_db: Any | None = None,
    mtga_db: Any | None = None,
) -> FallbackCardDatabase:
    """Create a FallbackCardDatabase with the standard source order.

    The default order is: MTGJSON -> MTGA local DB -> Scryfall.
    Sources that are None are skipped.

    Args:
        scryfall_cache: A ScryfallCache instance (or _NullScryfallCache).
        mtgjson_db: A MTGJSONDatabase instance.
        mtga_db: A MTGADatabase instance.

    Returns:
        Configured FallbackCardDatabase.
    """
    sources: list[CardDatabase] = []

    if mtgjson_db is not None:
        sources.append(MTGJSONAdapter(mtgjson_db))

    if mtga_db is not None:
        sources.append(MTGADatabaseAdapter(mtga_db))

    if scryfall_cache is not None:
        sources.append(ScryfallAdapter(scryfall_cache))

    return FallbackCardDatabase(sources)


# ---------------------------------------------------------------------------
# Fail-closed loader for prompt / corpus / dataset builders
# ---------------------------------------------------------------------------


class CardDatabaseUnavailable(RuntimeError):
    """A card source a builder depends on could not be loaded.

    Raised instead of returning a partially-populated database, because a
    builder that carries on produces records that *look* fine: a battlefield
    whose lands did not resolve renders "Mana: 0" and mis-tags every card's
    affordability, which is indistinguishable from a real 0-mana board.
    """


def require_card_database(*, allow_network: bool = False) -> FallbackCardDatabase:
    """A **fully loaded** card database, or an exception. Never a degraded one.

    ``get_mtgjson()`` returns immediately and loads in a background daemon
    thread, so a builder that starts rendering prompts right away resolves an
    arbitrary, timing-dependent subset of cards. That race silently corrupted
    20.4% of the on-disk play-decision gate corpus. Every prompt, corpus or
    training-data builder must obtain its database here.

    This is deliberately *not* ``get_card_database()``: that singleton is the
    live-app path, where degrading gracefully is correct because the coach
    must keep running. A corpus builder has the opposite obligation — it must
    stop.

    Args:
        allow_network: Include the Scryfall API fallback. Off by default: a
            built corpus must be reproducible without the network, and
            Scryfall rate-limits at corpus volume.

    Raises:
        CardDatabaseUnavailable: if MTGJSON or the MTGA local DB is missing.
    """
    from arenamcp.mtgadb import MTGADatabase
    from arenamcp.mtgjson import get_mtgjson

    missing: list[str] = []

    mtgjson_db = None
    try:
        mtgjson_db = get_mtgjson(block=True)
        if not mtgjson_db.available:
            missing.append("MTGJSON (load failed or cache absent)")
    except Exception as e:  # noqa: BLE001
        missing.append(f"MTGJSON ({type(e).__name__}: {e})")

    mtga_db = None
    try:
        mtga_db = MTGADatabase()
        if not mtga_db.available:
            missing.append("MTGA local CardDatabase (MTGA install not found)")
    except Exception as e:  # noqa: BLE001
        missing.append(f"MTGA local CardDatabase ({type(e).__name__}: {e})")

    if missing:
        raise CardDatabaseUnavailable(
            "refusing to build with unresolved card facts — unavailable sources: "
            + "; ".join(missing)
            + ". Records built now would carry empty type lines, so battlefield "
            "lands would produce no mana and affordability tags would be wrong."
        )

    scryfall_cache = None
    if allow_network:
        try:
            from arenamcp.scryfall import ScryfallCache

            scryfall_cache = ScryfallCache()
        except Exception as e:  # noqa: BLE001
            logger.warning(f"Scryfall fallback unavailable: {e}")

    return create_card_database(
        scryfall_cache=scryfall_cache,
        mtgjson_db=mtgjson_db,
        mtga_db=mtga_db,
    )


# ---------------------------------------------------------------------------
# Module-level lazy singleton
# ---------------------------------------------------------------------------
_card_db: FallbackCardDatabase | None = None
_card_db_lock = threading.Lock()


def initialized_card_database() -> FallbackCardDatabase | None:
    """Return an available local catalog without opening or warming its sources."""
    return _card_db


def get_card_database() -> FallbackCardDatabase:
    """Get or create the global FallbackCardDatabase singleton.

    Lazily initializes all three card sources on first call:
      - MTGJSON (via get_mtgjson())
      - MTGA local DB (via MTGADatabase())
      - Scryfall (via ScryfallCache(), with graceful fallback)

    Thread-safe.
    """
    global _card_db
    if _card_db is not None:
        return _card_db

    with _card_db_lock:
        if _card_db is not None:
            return _card_db

        logger.info("Initializing unified card database...")

        # -- MTGJSON --
        mtgjson_db = None
        try:
            from arenamcp.mtgjson import get_mtgjson

            mtgjson_db = get_mtgjson()
        except Exception as e:
            logger.warning(f"MTGJSON init failed: {e}")

        # -- MTGA local DB --
        mtga_db = None
        try:
            from arenamcp.mtgadb import MTGADatabase

            mtga_db = MTGADatabase()
        except Exception as e:
            logger.warning(f"MTGA database init failed: {e}")

        # -- Scryfall --
        scryfall_cache = None
        try:
            from arenamcp.scryfall import ScryfallCache

            scryfall_cache = ScryfallCache()
        except Exception as e:
            logger.warning(f"Scryfall init failed: {e}")

        _card_db = create_card_database(
            scryfall_cache=scryfall_cache,
            mtgjson_db=mtgjson_db,
            mtga_db=mtga_db,
        )
        logger.info(
            "Unified card database ready with %d sources: %s",
            len(_card_db.sources),
            [type(s).__name__ for s in _card_db.sources],
        )
        return _card_db


def set_card_database(db: FallbackCardDatabase) -> None:
    """Replace the global card database singleton (for testing)."""
    global _card_db
    _card_db = db


def reset_card_database() -> None:
    """Reset the global card database singleton (for testing)."""
    global _card_db
    _card_db = None
