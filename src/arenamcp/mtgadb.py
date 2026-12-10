"""MTGA local card database reader using SQLite.

Reads card data directly from MTGA's installed CardDatabase SQLite file,
providing complete coverage of all Arena cards including tokens and
special versions that Scryfall may not have arena_id mappings for.
"""

import contextlib
import glob
import logging
import os
import re
import sqlite3
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


@dataclass
class MTGACard:
    """Card data from MTGA's local database.

    ``types`` is MTGA's raw ``Cards.Types`` column: a comma-separated list of
    numeric CardType enum ids ("5" = Land, "2" = Creature, "1,2" = Artifact
    Creature).  It is NOT a type line and must never be presented as one — a
    permanent whose type line reads "5" is invisible to every ``"land" in
    type_line`` check in the codebase, which is how battlefield lands came to
    render as 0 available mana.  ``type_line`` is the real, localized printed
    type line ("Basic Land — Plains"), resolved from ``TypeTextId`` /
    ``SubtypeTextId``; it is empty only when the localization is genuinely
    missing, so an empty value is an honest "unknown" rather than a lie.
    """

    grp_id: int
    name: str
    types: str
    power: str
    toughness: str
    colors: str
    is_token: bool
    expansion_code: str
    oracle_text: str = ""
    type_line: str = ""
    mana_cost: str = ""
    rarity: str = ""
    linked_face_ids: list[int] = field(default_factory=list)


# Common MTGA installation paths
MTGA_PATHS = [
    # Steam
    Path(os.environ.get("ProgramFiles(x86)", "C:/Program Files (x86)")) / "Steam/steamapps/common/MTGA",
    # Epic Games
    Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "Epic Games/MagicTheGathering",
    # Standalone installer
    Path(os.environ.get("ProgramFiles(x86)", "C:/Program Files (x86)")) / "Wizards of the Coast/MTGA",
    Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "Wizards of the Coast/MTGA",
    # WSL — same install, mounted via /mnt/c. Lets eval/dev tooling running
    # under Linux resolve the same DB the Windows desktop app uses.
    Path("/mnt/c/Program Files/Wizards of the Coast/MTGA"),
    Path("/mnt/c/Program Files (x86)/Wizards of the Coast/MTGA"),
    Path("/mnt/c/Program Files (x86)/Steam/steamapps/common/MTGA"),
    Path("/mnt/c/Program Files/Epic Games/MagicTheGathering"),
    # Linux native Steam/Flatpak paths
    Path.home() / ".steam/steam/steamapps/common/MTGA",
    Path.home() / ".local/share/Steam/steamapps/common/MTGA",
    Path.home() / ".var/app/com.valvesoftware.Steam/.local/share/Steam/steamapps/common/MTGA",
    # macOS native Steam — MTGA_Data (incl. Downloads/Raw card DB) sits next
    # to MTGA.app in the Steam common dir (verified on real hardware).
    Path.home() / "Library/Application Support/Steam/steamapps/common/MTGA",
    # macOS Epic Games (native build, same layout)
    Path("/Users/Shared/Epic Games/MagicTheGathering"),
    # macOS direct (non-Steam) install: com.wizards.mtga IS the data folder —
    # it holds Downloads/Raw directly, without an MTGA_Data level (same
    # convention the 17Lands tools use).
    Path.home() / "Library/Application Support/com.wizards.mtga",
]


def _darwin_crossover_paths() -> list[Path]:
    """MTGA install dirs inside CrossOver bottles (Windows build on macOS)."""
    bottles = Path.home() / "Library/Application Support/CrossOver/Bottles"
    paths: list[Path] = []
    for win_dir in (
        "Program Files/Wizards of the Coast/MTGA",
        "Program Files (x86)/Wizards of the Coast/MTGA",
        "Program Files (x86)/Steam/steamapps/common/MTGA",
    ):
        paths.extend(Path(p) for p in glob.glob(str(bottles / "*" / "drive_c" / win_dir)))
    return paths


def find_mtga_database() -> Path | None:
    """Find the most recent MTGA CardDatabase SQLite file.

    Searches common installation paths and returns the newest database file found.
    This handles cases where multiple installations exist (some stale) or
    multiple DB versions exist in the folder.

    Returns:
        Path to the database file, or None if not found.
    """
    candidates = []

    # 1. Start with MTGA_PATHS
    search_paths = list(MTGA_PATHS)
    import sys

    if sys.platform == "darwin":
        search_paths.extend(_darwin_crossover_paths())

    # 2. Check settings for mtga_install_dir (imported locally to avoid circular dependencies)
    try:
        from arenamcp.settings import get_settings

        settings_path_str = get_settings().get("mtga_install_dir")
        if settings_path_str:
            settings_path = Path(settings_path_str)
            if settings_path not in search_paths:
                search_paths.insert(0, settings_path)
    except Exception as e:
        logger.debug(f"Could not read mtga_install_dir from settings: {e}")

    for base_path in search_paths:
        # Standard layout has an MTGA_Data level; the macOS direct-install
        # data folder (com.wizards.mtga) holds Downloads/Raw directly.
        for raw_dir in (
            base_path / "MTGA_Data" / "Downloads" / "Raw",
            base_path / "Downloads" / "Raw",
        ):
            if not raw_dir.exists():
                continue
            # Find the CardDatabase file (name includes hash)
            pattern = str(raw_dir / "Raw_CardDatabase_*.mtga")
            matches = glob.glob(pattern)
            for match in matches:
                p = Path(match)
                with contextlib.suppress(Exception):
                    candidates.append((p.stat().st_mtime, p))

    if not candidates:
        logger.warning("MTGA CardDatabase not found in common locations")
        return None

    # Sort by modification time descending (newest first)
    candidates.sort(key=lambda x: x[0], reverse=True)

    best_path = candidates[0][1]
    logger.info(f"Found MTGA database: {best_path} (timestamp: {candidates[0][0]})")
    return best_path


class MTGADatabase:
    """Reader for MTGA's local CardDatabase SQLite file.

    Provides fast lookups by GrpId (arena_id) with complete coverage
    of all Arena cards.
    """

    # MTGA Cards.Rarity column values -> wildcard rarity names
    # (1 = basic land, 2 = common, 3 = uncommon, 4 = rare, 5 = mythic)
    RARITY_NAMES = {
        1: "common",
        2: "common",
        3: "uncommon",
        4: "rare",
        5: "mythic",
    }

    def __init__(self, db_path: Path | None = None):
        """Initialize the database reader.

        Args:
            db_path: Path to CardDatabase file. Auto-detects if not provided.
        """
        self._db_path = db_path or find_mtga_database()
        self._conn: sqlite3.Connection | None = None
        self._conn_lock = threading.RLock()
        self._card_cache: dict[int, MTGACard] = {}
        self._rarity_cache: dict[str, str | None] = {}
        self._prompt_cache: dict[int, str | None] = {}
        self._linked_conjurations_cache: dict[int, list[tuple[int, int]]] = {}
        # Lowercased English title -> [(grp_id, expansion)], built on first use.
        self._name_index: dict[str, list[tuple[int, str]]] | None = None
        self._available = False
        self._error_count = 0  # Track consecutive errors for reconnection
        # Whether this DB build exposes the printed-type-line localization
        # columns. Probed rather than assumed so a schema change degrades to
        # "no type line" instead of making every card lookup fail.
        self._has_ability_loyalty = False
        self._has_type_text_cols = False
        self._card_columns: set[str] = set()

        self._connect()

    def _connect(self) -> None:
        """Open a read-only SQLite connection to the MTGA database."""
        with self._conn_lock:
            if self._conn:
                with contextlib.suppress(Exception):
                    self._conn.close()

            self._conn = None
            self._available = False
            self._error_count = 0
            self._card_cache.clear()
            self._rarity_cache.clear()
            self._linked_conjurations_cache.clear()

            if not self._db_path or not self._db_path.exists():
                logger.warning("MTGA database not available")
                return

            try:
                # Use non-URI mode to avoid path encoding issues on Windows
                # (spaces, backslashes in "C:\Program Files (x86)\..." break URI mode)
                self._conn = sqlite3.connect(str(self._db_path), check_same_thread=False)
                # Open as read-only via PRAGMA
                self._conn.execute("PRAGMA query_only = true;")
                self._conn.execute("PRAGMA read_uncommitted = true;")
                self._conn.row_factory = sqlite3.Row
                self._available = True
                try:
                    self._has_ability_loyalty = any(
                        row["name"] == "LoyaltyCost"
                        for row in self._conn.execute("PRAGMA table_info(Abilities)")
                    )
                    cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(Cards)")}
                    self._card_columns = cols
                    self._has_type_text_cols = {"TypeTextId", "SubtypeTextId"} <= cols
                    if not self._has_type_text_cols:
                        logger.warning(
                            "MTGA database has no TypeTextId/SubtypeTextId columns — "
                            "card type lines will be reported as unknown"
                        )
                except Exception as e:
                    logger.warning(f"Could not probe MTGA Cards schema: {e}")
                    self._has_type_text_cols = False
                logger.info("MTGA database connected")
            except Exception as e:
                logger.error(f"Failed to open MTGA database: {e}")

    @property
    def available(self) -> bool:
        """Check if the database is available."""
        return self._available

    def _resolve_oracle_text(self, ability_ids_str: str | None) -> str:
        """Resolve full oracle text from AbilityIds string.

        Args:
            ability_ids_str: Comma-separated 'AbilityGrpId:TextId' string.

        Returns:
            Combined oracle text for the card.
        """
        if not ability_ids_str:
            return ""

        with self._conn_lock:
            if not self._available or not self._conn:
                return ""

            try:
                requested = []
                for pair in str(ability_ids_str).split(","):
                    parts = pair.split(":")
                    if len(parts) >= 2 and parts[1].strip().isdigit():
                        ability = int(parts[0]) if parts[0].strip().isdigit() else 0
                        requested.append((len(requested), ability, int(parts[1])))
                if not requested:
                    return ""
                values = ", ".join("(?, ?, ?)" for _ in requested)
                loyalty = "a.LoyaltyCost" if self._has_ability_loyalty else "NULL"
                abilities = "LEFT JOIN Abilities a ON a.Id = r.ability" if self._has_ability_loyalty else ""
                cursor = self._conn.execute(
                    f"""
                    WITH requested(seq, ability, loc) AS (VALUES {values})
                    SELECT l.Loc, {loyalty} AS loyalty FROM requested r
                    JOIN Localizations_enUS l ON l.LocId = r.loc AND l.Formatted = 1
                    {abilities} ORDER BY r.seq
                    """,
                    [v for row in requested for v in row],
                )
                texts = []
                for row in cursor:
                    if row["Loc"]:
                        line = row["Loc"].replace("<nobr>", "").replace("</nobr>", "")
                        cost = row["loyalty"]
                        texts.append(f"[{cost}]: {line}" if cost is not None and cost != "" else line)
                return "\n".join(texts)

            except Exception as e:
                logger.warning(f"Failed to resolve oracle text: {e}")
                return ""

    def _type_col_sql(self) -> str:
        """SELECT fragment for the type-line columns, or "" if absent."""
        return (
            ",\n                        c.TypeTextId,\n                        c.SubtypeTextId"
            if self._has_type_text_cols
            else ""
        )

    def _type_line_from_row(self, row: Any) -> str:
        """Printed type line for a Cards row, or "" when unavailable."""
        if not self._has_type_text_cols:
            return ""
        return self._resolve_type_line(row["TypeTextId"], row["SubtypeTextId"])

    def _extra_card_sql(self) -> str:
        return "".join(
            f", c.{column}" if column in self._card_columns else f", NULL AS {column}"
            for column in ("OldSchoolManaText", "Rarity", "LinkedFaceGrpIds")
        )

    def _extra_card_fields(self, row: Any) -> dict[str, Any]:
        raw_cost = row["OldSchoolManaText"] or ""
        symbols = re.findall(r"o(\([^()]+\)|\d+|[WUBRGCXYZS])", raw_cost)
        mana_cost = "".join("{" + symbol.strip("()") + "}" for symbol in symbols)
        return {
            "mana_cost": mana_cost,
            "rarity": self.RARITY_NAMES.get(row["Rarity"], ""),
            "linked_face_ids": [
                int(grp_id)
                for grp_id in (row["LinkedFaceGrpIds"] or "").split(",")
                if grp_id.strip().isdigit()
            ],
        }

    def _resolve_type_line(self, type_text_id: Any, subtype_text_id: Any) -> str:
        """Resolve the printed type line from MTGA's localization table.

        MTGA stores the *rendered* type line in ``Localizations_enUS`` and
        points at it from ``Cards.TypeTextId`` / ``Cards.SubtypeTextId``, so
        the real answer is available locally and needs no network lookup.
        Formatted to match MTGJSON ("Basic Land — Plains", em dash U+2014)
        so the two sources are interchangeable to downstream string checks.

        Returns "" when the localization is missing — callers must treat an
        empty type line as unknown, never as a card with no types.
        """
        ids = [int(v) for v in (type_text_id, subtype_text_id) if v]
        if not ids:
            return ""

        with self._conn_lock:
            if not self._available or not self._conn:
                return ""
            try:
                placeholders = ",".join("?" * len(ids))
                cursor = self._conn.execute(
                    f"SELECT LocId, Loc FROM Localizations_enUS "  # noqa: S608 - ints only
                    f"WHERE LocId IN ({placeholders}) AND Formatted = 1",
                    ids,
                )
                by_id = {row["LocId"]: (row["Loc"] or "").strip() for row in cursor.fetchall()}
            except Exception as e:
                logger.warning(f"Failed to resolve type line: {e}")
                return ""

        types = by_id.get(int(type_text_id)) if type_text_id else ""
        subtypes = by_id.get(int(subtype_text_id)) if subtype_text_id else ""
        if types and subtypes:
            return f"{types} — {subtypes}"
        return types or subtypes or ""

    def cached_cards(self, grp_ids: set[int]) -> dict[int, MTGACard]:
        """Read native prints already resolved by Arena's normal lookups without waiting for SQLite."""
        if not self._conn_lock.acquire(blocking=False):
            return {}
        try:
            return {gid: self._card_cache[gid] for gid in grp_ids if gid in self._card_cache}
        finally:
            self._conn_lock.release()

    def get_card(self, grp_id: int) -> MTGACard | None:
        """Look up a card by GrpId (arena_id).

        Args:
            grp_id: The MTGA GrpId / arena_id

        Returns:
            MTGACard with card data, or None if not found.
        """
        grp_id = int(grp_id)
        with self._conn_lock:
            if grp_id in self._card_cache:
                return self._card_cache[grp_id]

            if not self._available or not self._conn:
                return None

            try:
                cursor = self._conn.execute(
                    f"""
                    SELECT
                        c.GrpId,
                        l.Loc as Name,
                        c.Types,
                        c.Power,
                        c.Toughness,
                        c.Colors,
                        c.IsToken,
                        c.ExpansionCode,
                        c.AbilityIds,
                        c.Order_Title
                        {self._type_col_sql()}
                        {self._extra_card_sql()}
                    FROM Cards c
                    LEFT JOIN Localizations_enUS l ON c.TitleId = l.LocId AND l.Formatted = 1
                    WHERE c.GrpId = ?
                """,  # noqa: S608 - _type_col_sql is a fixed literal, not user input
                    (grp_id,),
                )

                row = cursor.fetchone()
                if row:
                    oracle_text = self._resolve_oracle_text(row["AbilityIds"])
                    type_line = self._type_line_from_row(row)
                    name = row["Name"] or row["Order_Title"] or f"Unknown_({grp_id})"
                    # Strip HTML tags that MTGA injects into hyphenated names
                    if "<" in name:
                        name = re.sub(r"<[^>]+>", "", name)

                    self._error_count = 0
                    card = MTGACard(
                        grp_id=row["GrpId"],
                        name=name,
                        types=row["Types"],
                        power=row["Power"] or "",
                        toughness=row["Toughness"] or "",
                        colors=row["Colors"] or "",
                        is_token=bool(row["IsToken"]),
                        expansion_code=row["ExpansionCode"] or "",
                        oracle_text=oracle_text,
                        type_line=type_line,
                        **self._extra_card_fields(row),
                    )
                    self._card_cache[grp_id] = card
                    return card
            except Exception as e:
                self._error_count += 1
                if self._error_count <= 3:
                    logger.error(f"Database query error for grp_id {grp_id}: {e}")
                if self._error_count >= 5:
                    logger.warning("MTGA database: too many errors, attempting reconnect")
                    self._connect()

        return None

    def get_cards_batch(self, grp_ids: list[int]) -> dict[int, MTGACard]:
        """Look up multiple cards at once.

        Args:
            grp_ids: List of GrpIds to look up

        Returns:
            Dict mapping grp_id to MTGACard for found cards.
        """
        clean_ids = [int(grp_id) for grp_id in grp_ids if grp_id]
        if not clean_ids:
            return {}

        with self._conn_lock:
            results: dict[int, MTGACard] = {}
            missing_ids: list[int] = []

            for gid in clean_ids:
                if gid in self._card_cache:
                    results[gid] = self._card_cache[gid]
                else:
                    missing_ids.append(gid)

            if not missing_ids:
                return results

            if not self._available or not self._conn:
                return results

            try:
                placeholders = ",".join("?" * len(missing_ids))
                cursor = self._conn.execute(
                    f"""
                    SELECT
                        c.GrpId,
                        l.Loc as Name,
                        c.Types,
                        c.Power,
                        c.Toughness,
                        c.Colors,
                        c.IsToken,
                        c.ExpansionCode,
                        c.AbilityIds,
                        c.Order_Title
                        {self._type_col_sql()}
                        {self._extra_card_sql()}
                    FROM Cards c
                    LEFT JOIN Localizations_enUS l ON c.TitleId = l.LocId AND l.Formatted = 1
                    WHERE c.GrpId IN ({placeholders})
                """,  # noqa: S608 - placeholders/_type_col_sql are fixed literals
                    missing_ids,
                )

                for row in cursor.fetchall():
                    oracle_text = self._resolve_oracle_text(row["AbilityIds"])
                    type_line = self._type_line_from_row(row)
                    name = row["Name"] or row["Order_Title"] or f"Unknown_({row['GrpId']})"
                    # Strip HTML tags that MTGA injects into hyphenated names
                    if "<" in name:
                        name = re.sub(r"<[^>]+>", "", name)

                    card = MTGACard(
                        grp_id=row["GrpId"],
                        name=name,
                        types=row["Types"],
                        power=row["Power"] or "",
                        toughness=row["Toughness"] or "",
                        colors=row["Colors"] or "",
                        is_token=bool(row["IsToken"]),
                        expansion_code=row["ExpansionCode"] or "",
                        oracle_text=oracle_text,
                        type_line=type_line,
                        **self._extra_card_fields(row),
                    )
                    self._card_cache[card.grp_id] = card
                    results[card.grp_id] = card
                self._error_count = 0
            except Exception as e:
                self._error_count += 1
                logger.error(f"Batch query error: {e}")
                if self._error_count >= 5:
                    logger.warning("MTGA database: too many batch-query errors, attempting reconnect")
                    self._connect()

        return results

    def prewarm_cards(self, grp_ids: list[int]) -> dict[int, MTGACard]:
        """Pre-warm in-memory card cache for a batch of GrpIds.

        Executes a single SQLite batch query for any GrpIds not currently in cache,
        eliminating card resolution overhead during turn triggers and decision prompts.

        Args:
            grp_ids: List of GrpIds to pre-warm.

        Returns:
            Dict mapping grp_id to MTGACard for all pre-warmed cards.
        """
        clean_ids = [int(g) for g in grp_ids if g]
        if not clean_ids:
            return {}

        with self._conn_lock:
            return self.get_cards_batch(clean_ids)

    def deck_price_prints(self) -> list[tuple[int, str, str]]:
        """Collect primary, non-token, collectible print identities from the installed Arena catalog."""
        with self._conn_lock:
            if not self._available or self._conn is None:
                return []
            cols = {r[1] for r in self._conn.execute("PRAGMA table_info(Cards)").fetchall()}
            cube_filter = (
                " AND (c.DigitalReleaseSet IS NULL OR c.DigitalReleaseSet NOT LIKE 'CUBE-%')"
                if "DigitalReleaseSet" in cols
                else ""
            )
            rows = self._conn.execute(
                f"""
                SELECT c.GrpId, COALESCE(plain.Loc, display.Loc), c.Rarity
                FROM Cards c
                LEFT JOIN Localizations_enUS plain ON plain.LocId=c.TitleId AND plain.Formatted=0
                LEFT JOIN Localizations_enUS display ON display.LocId=c.TitleId AND display.Formatted=1
                WHERE c.IsPrimaryCard=1 AND c.IsToken=0 AND c.Rarity BETWEEN 1 AND 5{cube_filter}
                """
            )
            return [(gid, name, self.RARITY_NAMES[rarity]) for gid, name, rarity in rows if name]

    def unlimited_copy_card_names(self) -> set[str]:
        """Return English names of Arena cards with AlternateDeckLimit > 4 (e.g. Hare Apparent)."""
        with self._conn_lock:
            if not self._available or self._conn is None:
                return set()
            cols = {r[1] for r in self._conn.execute("PRAGMA table_info(Cards)").fetchall()}
            if "AlternateDeckLimit" not in cols:
                return set()
            rows = self._conn.execute(
                """
                SELECT DISTINCT COALESCE(plain.Loc, display.Loc)
                FROM Cards c
                LEFT JOIN Localizations_enUS plain ON plain.LocId=c.TitleId AND plain.Formatted=0
                LEFT JOIN Localizations_enUS display ON display.LocId=c.TitleId AND display.Formatted=1
                WHERE c.IsPrimaryCard=1 AND c.IsToken=0 AND c.AlternateDeckLimit > 4
                """
            )
            return {str(r[0]) for r in rows if r and r[0]}

    def get_rarity_by_name(self, name: str) -> str | None:
        """Look up a card's rarity by English name.

        Uses the lowest rarity among non-token printings (the cheapest
        craftable version, matching Arena wildcard costs). Misses are
        cached so repeated lookups of unknown names stay free.

        Args:
            name: English card name.

        Returns:
            'common', 'uncommon', 'rare', or 'mythic', or None if not found.
        """
        key = (name or "").strip().lower()
        if not key:
            return None

        with self._conn_lock:
            if key in self._rarity_cache:
                return self._rarity_cache[key]

            if not self._available or not self._conn:
                return None

            try:
                cursor = self._conn.execute(
                    """
                    SELECT MIN(c.Rarity) as Rarity
                    FROM Cards c
                    JOIN Localizations_enUS l ON c.TitleId = l.LocId AND l.Formatted = 1
                    WHERE l.Loc = ? COLLATE NOCASE
                      AND c.IsToken = 0
                      AND c.Rarity >= 1
                """,
                    (name.strip(),),
                )
                row = cursor.fetchone()
                self._error_count = 0
                rarity = None
                if row and row["Rarity"] is not None:
                    rarity = self.RARITY_NAMES.get(row["Rarity"])
                self._rarity_cache[key] = rarity
                return rarity
            except Exception as e:
                self._error_count += 1
                if self._error_count <= 3:
                    logger.error(f"Rarity lookup error for '{name}': {e}")
                if self._error_count >= 5:
                    logger.warning("MTGA database: too many errors, attempting reconnect")
                    self._connect()

        return None

    def grp_ids_by_name(self, name: str, expansion: str | None = None) -> list[int]:
        """Non-token GrpIds printed with this English name, ``expansion``'s printings first.

        For tools that only know card names (17Lands public game data). A
        double-faced or split name ("Front // Back") also matches its front
        face. The name index is built once per connection; misses return [].
        """
        key = re.sub(r"\s+", " ", (name or "").split(" // ")[0]).strip().lower()
        if not key:
            return []
        with self._conn_lock:
            if self._name_index is None:
                self._name_index = {}
                if not self._available or not self._conn:
                    return []
                try:
                    rows = self._conn.execute(
                        """
                        SELECT c.GrpId, c.ExpansionCode, l.Loc
                        FROM Cards c
                        JOIN Localizations_enUS l ON c.TitleId = l.LocId AND l.Formatted = 1
                        WHERE c.IsToken = 0
                    """
                    ).fetchall()
                except Exception as e:
                    logger.warning(f"Name index query failed: {e}")
                    return []
                for row in rows:
                    title = re.sub(r"<[^>]+>", "", row["Loc"] or "").strip().lower()
                    if title:
                        self._name_index.setdefault(title, []).append(
                            (int(row["GrpId"]), str(row["ExpansionCode"] or ""))
                        )
            matches = self._name_index.get(key, [])
        wanted = (expansion or "").upper()
        ordered = sorted(matches, key=lambda item: (item[1].upper() != wanted, -item[0]))
        return [grp_id for grp_id, _expansion in ordered]

    def clear_cache(self) -> None:
        """Clear internal in-memory card lookup cache."""
        with self._conn_lock:
            self._card_cache.clear()
            self._rarity_cache.clear()
            self._linked_conjurations_cache.clear()
            self._prompt_cache.clear()
            self._name_index = None

    def get_ability_text(self, ability_id: int) -> str | None:
        """Look up text for an ability ID (e.g. stack object).

        Args:
            ability_id: The Ability Id (grp_id of the stack object).

        Returns:
            Review of the ability text, or None if not found.
        """
        with self._conn_lock:
            if not self._available or not self._conn:
                return None

            try:
                # First get TextId from Abilities table
                cursor = self._conn.execute("SELECT TextId FROM Abilities WHERE Id = ?", (int(ability_id),))
                row = cursor.fetchone()

                if not row:
                    return None

                text_id = row["TextId"]

                # Then get text from Localizations
                cursor = self._conn.execute(
                    "SELECT Loc FROM Localizations_enUS WHERE LocId = ? ORDER BY Formatted = 1 DESC",
                    (text_id,),
                )
                loc_row = cursor.fetchone()

                if loc_row:
                    self._error_count = 0
                    return (loc_row["Loc"] or "").replace("<nobr>", "").replace("</nobr>", "")

            except Exception as e:
                self._error_count += 1
                logger.error(f"Ability lookup error for id {ability_id}: {e}")
                if self._error_count >= 5:
                    logger.warning("MTGA database: too many ability lookup errors, attempting reconnect")
                    self._connect()

        return None

    def get_prompt_text(self, prompt_id: int) -> str | None:
        """English template of a GRE prompt id (the ``Prompts`` table), or None.

        GRE requests carry ``prompt.promptId`` ("Exile a card." is 1117), and a
        SelectN of IdType_PromptParameterIndex names each choice only by a prompt
        id ("Lose 3 life" is 1218). The text can be an ICU message
        ("{1, plural, =1 {Discard a card.} ...}") whose parameters
        ``arena_prompts.render_prompt`` fills; markup is removed here. A DB
        build without the table answers None without counting as a lookup error.
        """
        prompt_id = int(prompt_id or 0)
        if prompt_id <= 0:
            return None
        with self._conn_lock:
            if prompt_id in self._prompt_cache:
                return self._prompt_cache[prompt_id]
            if not self._available or not self._conn:
                return None
            try:
                row = self._conn.execute(
                    "SELECT l.Loc FROM Prompts p JOIN Localizations_enUS l ON l.LocId = p.LocId "
                    "WHERE p.Id = ? ORDER BY l.Formatted = 1 DESC LIMIT 1",
                    (prompt_id,),
                ).fetchone()
                if row is None:
                    # Some IdType_PromptParameterIndex choices (e.g. Crucias's
                    # ambitious/expedient: 704023/704024, Khans/Dragons:
                    # 927521/927522) carry Prompts.LocId directly in promptId.
                    row = self._conn.execute(
                        "SELECT l.Loc FROM Prompts p JOIN Localizations_enUS l ON l.LocId = p.LocId "
                        "WHERE p.LocId = ? ORDER BY l.Formatted = 1 DESC LIMIT 1",
                        (prompt_id,),
                    ).fetchone()
            except Exception as e:  # older builds without a Prompts table
                logger.debug(f"Prompt lookup failed for id {prompt_id}: {e}")
                return None
            text = re.sub(r"<[^>]*>", "", str(row["Loc"] or "")).strip() if row else ""
            self._prompt_cache[prompt_id] = text or None
            return text or None

    def get_card_title_id(self, grp_id: int) -> int:
        """The name identifier for a printing (StaticList_CardNames uses TitleId)."""
        with self._conn_lock:
            if not self._available or not self._conn:
                return 0
            try:
                row = self._conn.execute(
                    "SELECT TitleId FROM Cards WHERE GrpId = ?", (int(grp_id),)
                ).fetchone()
                return int(row["TitleId"] or 0) if row else 0
            except (sqlite3.Error, TypeError, ValueError):
                return 0

    def is_card_title_id(self, title_id: int) -> bool:
        """Whether an id names a non-token card, rather than a printing or game object."""
        with self._conn_lock:
            if not self._available or not self._conn:
                return False
            try:
                return (
                    self._conn.execute(
                        "SELECT 1 FROM Cards WHERE TitleId = ? AND IsToken = 0 LIMIT 1", (int(title_id),)
                    ).fetchone()
                    is not None
                )
            except (sqlite3.Error, TypeError, ValueError):
                return False

    def get_card_title_name(self, title_id: int) -> str:
        """English name for a card-name response; empty for an unknown identifier."""
        with self._conn_lock:
            if not self._available or not self._conn:
                return ""
            try:
                row = self._conn.execute(
                    "SELECT l.Loc FROM Localizations_enUS l WHERE l.LocId = ? "
                    "AND EXISTS (SELECT 1 FROM Cards c WHERE c.TitleId = l.LocId AND c.IsToken = 0) "
                    "ORDER BY l.Formatted DESC LIMIT 1",
                    (int(title_id),),
                ).fetchone()
                return re.sub(r"<[^>]*>", "", str(row["Loc"] or "")).strip() if row else ""
            except (sqlite3.Error, TypeError, ValueError):
                return ""

    def get_subtype_names(self) -> dict[int, str]:
        """{SubType enum value: English name} from the ``Enums`` table (1 Angel, 232 Rabbit).

        A "choose a creature type" SelectN (Herald's Horn, ``StaticList_SubTypes``)
        offers these values as its ids (ledger #186). {} when the table is missing.
        """
        with self._conn_lock:
            cached = getattr(self, "_subtype_names", None)
            if cached is not None:
                return dict(cached)
            if not self._available or not self._conn:
                return {}
            try:
                rows = self._conn.execute(
                    "SELECT e.Value AS Value, l.Loc AS Loc FROM Enums e "
                    "JOIN Localizations_enUS l ON l.LocId = e.LocId "
                    "WHERE e.Type = 'SubType' ORDER BY e.Value, l.Formatted DESC"
                ).fetchall()
            except Exception as e:  # older builds without an Enums table
                logger.debug(f"Subtype lookup failed: {e}")
                return {}
            names: dict[int, str] = {}
            for row in rows:
                text = re.sub(r"<[^>]*>", "", str(row["Loc"] or "")).strip()
                if text and int(row["Value"]) not in names:
                    names[int(row["Value"])] = text
            self._subtype_names = names
            return dict(names)

    def get_linked_conjurations(self, grp_id: int) -> list[tuple[int, int]]:
        """Return deduplicated ``(kind, linked_grp_id)`` pairs from Cards.AbilityIdToLinkedConjurations.

        In MTGA's Cards table, ``kind == 1`` marks spellbook entries and ``kind == 2``
        marks direct conjured cards. Returns ``[]`` when unavailable or unlinked.
        """
        try:
            gid = int(grp_id)
        except (TypeError, ValueError):
            return []
        if gid <= 0:
            return []
        with self._conn_lock:
            cached = self._linked_conjurations_cache.get(gid)
            if cached is not None:
                return list(cached)
            if (
                not self._available
                or not self._conn
                or "AbilityIdToLinkedConjurations" not in self._card_columns
            ):
                return []
            try:
                row = self._conn.execute(
                    "SELECT AbilityIdToLinkedConjurations FROM Cards WHERE GrpId = ?",
                    (gid,),
                ).fetchone()
            except Exception as e:
                logger.debug("Linked conjurations lookup failed for grp_id %s: %s", gid, e)
                return []
            raw = str(row["AbilityIdToLinkedConjurations"] or "") if row else ""
            pairs: list[tuple[int, int]] = []
            seen: set[tuple[int, int]] = set()
            for entry in raw.split(","):
                parts = entry.strip().split(":")
                if len(parts) == 3 and parts[1].isdigit() and parts[2].isdigit():
                    pair = (int(parts[1]), int(parts[2]))
                    if pair not in seen:
                        seen.add(pair)
                        pairs.append(pair)
            self._linked_conjurations_cache[gid] = pairs
            return list(pairs)

    def close(self):
        """Close the database connection."""
        with self._conn_lock:
            if self._conn:
                self._conn.close()
                self._conn = None
                self._available = False
