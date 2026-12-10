"""Scryfall card database with bulk data caching and API fallback."""

import json
import logging
import os
import time
from dataclasses import dataclass, field
from json import JSONDecodeError
from pathlib import Path
from typing import Any

import requests

from arenamcp.cache_utils import FileCache
from arenamcp.card_db import is_unknown_card_name
from arenamcp.card_facts.source_identity import single_face_source

logger = logging.getLogger(__name__)

# Cache configuration
CACHE_DIR = Path.home() / ".arenamcp" / "cache" / "scryfall"
BULK_DATA_URL = "https://api.scryfall.com/bulk-data"

# Scryfall rejects requests without a descriptive User-Agent + Accept
# header (HTTP 400) — observed live 2026-06-09 when EVERY endpoint
# (bulk-data, /cards/arena, /cards/named) started returning 400 and the
# missing negative-cache on that path produced a 25-lookup/second hammer
# loop. See https://scryfall.com/docs/api (Required Headers).
_SCRYFALL_HEADERS = {
    "User-Agent": "mtgacoach/2.3 (+https://github.com/josharmour/mtgacoach)",
    "Accept": "application/json",
}
CACHE_MAX_AGE_HOURS = 24
API_RATE_LIMIT_MS = 100

_CRAFT_RARITY_PRIORITY = {"common": 4, "uncommon": 3, "rare": 2, "mythic": 1}
_ARENA_LEGALITY_FORMATS = (
    "standard",
    "historic",
    "timeless",
    "brawl",
    "standardbrawl",
    "alchemy",
    "pioneer",
    "explorer",
)
_NON_PLAYABLE_LAYOUTS = frozenset({"token", "double_faced_token", "emblem", "art_series"})


def _name_index_rank(card: dict[str, Any]) -> tuple[int, int, int, int]:
    """Rank Scryfall printings so Arena-playable English craftable prints win."""
    has_arena = 1 if int(card.get("arena_id") or 0) > 0 else 0
    is_en = 1 if card.get("lang") == "en" else 0
    is_playable = 0 if card.get("layout") in _NON_PLAYABLE_LAYOUTS else 1
    rarity_rank = _CRAFT_RARITY_PRIORITY.get(str(card.get("rarity") or "").lower(), 0)
    return (has_arena, is_en, is_playable, rarity_rank)


@dataclass
class ScryfallCard:
    """Scryfall card data with commonly used fields."""

    name: str
    oracle_text: str
    type_line: str
    mana_cost: str
    cmc: float
    colors: list[str]
    arena_id: int
    scryfall_uri: str
    rarity: str = ""  # "common", "uncommon", "rare", "mythic"
    power: str = ""  # Creature power (string because of "*" values)
    toughness: str = ""
    card_faces: list[dict] = field(default_factory=list)
    layout: str | None = None
    single_face_source: bool = True
    color_identity: list[str] = field(default_factory=list)
    legalities: dict[str, str] = field(default_factory=dict)


class ScryfallCache:
    """Scryfall card database with bulk data caching and API fallback.

    Downloads and caches Scryfall bulk data, building an index by arena_id
    for efficient lookups. Falls back to API for cards not in bulk data.
    """

    def __init__(self, cache_dir: Path | None = None):
        """Initialize the cache.

        Args:
            cache_dir: Directory for cache files. Defaults to ~/.arenamcp/cache/scryfall/
        """
        self._cache_dir = cache_dir or CACHE_DIR
        self._file_cache = FileCache(self._cache_dir, ttl_seconds=CACHE_MAX_AGE_HOURS * 3600)

        self._arena_index: dict[int, dict[str, Any]] = {}
        self._name_index: dict[str, dict[str, Any]] = {}
        self._bulk_data_ready = False
        self._last_api_call: float = 0.0
        self._not_found_cache: set[int] = set()  # Negative cache for 404s
        self._name_cache: dict[str, dict[str, Any] | None] = {}  # Session cache for name lookups

        import threading

        self._thread = threading.Thread(target=self._run_background_load, daemon=True)
        self._thread.start()

    def _run_background_load(self) -> None:
        """Run bulk data load/download in a background thread."""
        try:
            self._load_or_download_bulk_data()
        except Exception as e:
            logger.error(f"Scryfall background initialization failed: {e}")
        finally:
            self._bulk_data_ready = True

    def wait_for_bulk_data(self, timeout: float = 5.0) -> bool:
        """Wait briefly for an already-cached bulk data load to finish."""
        if self._bulk_data_ready:
            return True
        if not self._get_bulk_data_path().exists():
            return False
        self._thread.join(timeout=max(0.0, float(timeout)))
        return self._bulk_data_ready

    def _get_bulk_data_path(self) -> Path:
        """Get path to the bulk data JSON file."""
        return self._cache_dir / "default_cards.json"

    def _is_cache_stale(self) -> bool:
        """Check if the cache file is older than CACHE_MAX_AGE_HOURS."""
        bulk_path = self._get_bulk_data_path()
        return not self._file_cache.is_cache_valid(bulk_path)

    def _download_bulk_data(self) -> None:
        """Download bulk data from Scryfall API."""
        logger.info("Fetching bulk data manifest from Scryfall...")

        # Get bulk data manifest
        response = requests.get(BULK_DATA_URL, timeout=30, headers=_SCRYFALL_HEADERS)
        response.raise_for_status()
        manifest = response.json()

        # Find default_cards entry
        download_uri = None
        if isinstance(manifest, dict) and "data" in manifest:
            for entry in manifest.get("data", []):
                if isinstance(entry, dict) and entry.get("type") == "default_cards":
                    download_uri = entry.get("download_uri") or entry.get("jsonl_download_uri")
                    break

        if not download_uri:
            raise ValueError("Could not find 'download_uri' or 'jsonl_download_uri' in bulk data manifest")

        logger.info(f"Downloading bulk data from {download_uri}...")

        # Download the bulk data file
        response = requests.get(download_uri, timeout=300, stream=True, headers=_SCRYFALL_HEADERS)
        response.raise_for_status()

        bulk_path = self._get_bulk_data_path()
        temp_path = bulk_path.with_suffix(".json.tmp")
        with open(temp_path, "wb") as f:
            if download_uri.endswith(".gz"):
                import gzip
                import shutil

                with gzip.GzipFile(fileobj=response.raw) as gz:
                    shutil.copyfileobj(gz, f)
            else:
                for chunk in response.iter_content(chunk_size=65536):
                    f.write(chunk)
            f.flush()
            os.fsync(f.fileno())

        # Atomic swap avoids leaving a truncated cache file on interrupted downloads.
        os.replace(temp_path, bulk_path)

        logger.info(f"Bulk data saved to {bulk_path}")

    def _load_bulk_data(self) -> None:
        """Load bulk data JSON/JSONL and index Arena IDs and exact names."""
        bulk_path = self._get_bulk_data_path()
        logger.debug(f"Loading bulk data from {bulk_path}...")

        temp_index = {}
        name_index = {}

        def index_card(card: dict[str, Any]) -> None:
            arena_id = card.get("arena_id")
            if arena_id is not None:
                temp_index[arena_id] = card
            name = str(card.get("name") or "").casefold()
            if name:
                prev = name_index.get(name)
                if prev is None or _name_index_rank(card) > _name_index_rank(prev):
                    name_index[name] = card

        with open(bulk_path, encoding="utf-8", errors="replace") as f:
            first_char = f.read(1)
            f.seek(0)
            if first_char == "[":
                cards = json.load(f)
                for card in cards:
                    index_card(card)
            else:
                for line in f:
                    line = line.strip()
                    if line:
                        try:
                            card = json.loads(line)
                            index_card(card)
                        except Exception:
                            continue

        self._arena_index = temp_index
        self._name_index = name_index
        self._not_found_cache.clear()
        self._name_cache.clear()
        logger.info("Indexed %d Arena IDs and %d card names", len(temp_index), len(name_index))

    def _load_or_download_bulk_data(self) -> None:
        """Load bulk data from cache or download if stale/missing."""
        bulk_path = self._get_bulk_data_path()
        downloaded = False

        if self._is_cache_stale():
            try:
                self._download_bulk_data()
                downloaded = True
            except Exception as e:
                logger.warning(f"Failed to download bulk data: {e}")
                # If download fails but we have cached data, use it.
                if bulk_path.exists():
                    logger.info("Using stale cached data")
                else:
                    raise

        try:
            self._load_bulk_data()
            return
        except JSONDecodeError as e:
            # Corrupted cache can happen after interrupted writes from older versions.
            logger.warning(f"Corrupted Scryfall cache detected ({bulk_path}): {e}")
        except OSError as e:
            logger.warning(f"Failed reading Scryfall cache ({bulk_path}): {e}")

        # One recovery attempt: redownload and reload.
        try:
            if bulk_path.exists():
                try:
                    bad_path = bulk_path.with_name(f"default_cards.corrupt.{int(time.time())}.json")
                    os.replace(bulk_path, bad_path)
                    logger.warning(f"Moved corrupted cache aside to: {bad_path}")
                except OSError as move_err:
                    logger.warning(f"Could not move corrupted cache file: {move_err}")
            if not downloaded:
                self._download_bulk_data()
            self._load_bulk_data()
        except Exception as e:
            # Keep running without bulk index; API fallback still works.
            logger.error(f"Scryfall cache recovery failed, continuing without bulk index: {e}")
            self._arena_index.clear()

    def _card_dict_to_scryfall_card(self, card: dict[str, Any]) -> ScryfallCard:
        """Convert raw Scryfall JSON dict to ScryfallCard dataclass.

        Handles double-faced cards (DFCs) by extracting oracle_text from card_faces.
        """
        # For DFCs/transform cards, oracle_text is in card_faces, not top level
        oracle_text = card.get("oracle_text", "")
        mana_cost = card.get("mana_cost", "")
        raw_faces = card.get("card_faces", [])
        faces = (
            raw_faces if isinstance(raw_faces, list) and all(isinstance(f, dict) for f in raw_faces) else []
        )

        if not oracle_text and faces:
            # Combine oracle text from all faces
            oracle_parts = []
            for face in faces:
                face_text = face.get("oracle_text", "")
                if face_text:
                    oracle_parts.append(face_text)
            oracle_text = "\n---\n".join(oracle_parts)

            # Get mana cost from front face if not at top level
            if not mana_cost:
                mana_cost = faces[0].get("mana_cost", "")

        return ScryfallCard(
            card_faces=[dict(face) for face in faces],
            layout=card.get("layout"),
            single_face_source=single_face_source(card),
            name=card.get("name", ""),
            oracle_text=oracle_text,
            type_line=card.get("type_line", ""),
            mana_cost=mana_cost,
            cmc=card.get("cmc", 0.0),
            colors=card.get("colors", []),
            arena_id=card.get("arena_id", 0),
            scryfall_uri=card.get("scryfall_uri", ""),
            rarity=card.get("rarity", ""),
            power=card.get("power", "") or (faces[0].get("power", "") if faces else ""),
            toughness=card.get("toughness", "") or (faces[0].get("toughness", "") if faces else ""),
            color_identity=list(card.get("color_identity") or []),
            legalities=dict(card.get("legalities") or {}) if isinstance(card.get("legalities"), dict) else {},
        )

    def _rate_limit_api(self) -> None:
        """Space API calls without depending on adjustments to the system clock."""
        now = time.monotonic()
        elapsed_ms = (now - self._last_api_call) * 1000
        if elapsed_ms < API_RATE_LIMIT_MS:
            sleep_time = (API_RATE_LIMIT_MS - elapsed_ms) / 1000
            time.sleep(sleep_time)
        self._last_api_call = time.monotonic()

    def _fetch_from_api(self, arena_id: int) -> dict[str, Any] | None:
        """Fetch card from Scryfall API by arena_id."""
        self._rate_limit_api()

        url = f"https://api.scryfall.com/cards/arena/{arena_id}"
        logger.debug(f"Fetching card from API: {url}")

        try:
            response = requests.get(url, timeout=10, headers=_SCRYFALL_HEADERS)
            if response.status_code == 404:
                logger.debug(f"Card not found for arena_id {arena_id}")
                return None
            response.raise_for_status()
            return response.json()
        except requests.RequestException as e:
            logger.warning(f"API request failed for arena_id {arena_id}: {e}")
            return None

    def get_card_by_arena_id(self, arena_id: int) -> ScryfallCard | None:
        """Get card data by MTGA arena_id.

        First checks the in-memory index built from bulk data.
        Falls back to Scryfall API for cards not in bulk data.

        Args:
            arena_id: The MTGA arena ID of the card

        Returns:
            ScryfallCard with card data, or None if not found
        """
        # Check in-memory index first
        if arena_id in self._arena_index:
            return self._card_dict_to_scryfall_card(self._arena_index[arena_id])

        # Check negative cache - don't re-fetch known missing cards
        if arena_id in self._not_found_cache:
            return None

        # Fall back to API
        card_data = self._fetch_from_api(arena_id)
        if card_data:
            # Cache for this session
            self._arena_index[arena_id] = card_data
            return self._card_dict_to_scryfall_card(card_data)

        # Add to negative cache to avoid repeated API calls
        self._not_found_cache.add(arena_id)
        logger.debug(f"Added arena_id {arena_id} to not-found cache")
        return None

    def _resolve_arena_printing_from_api(self, card_data: dict[str, Any]) -> dict[str, Any]:
        """When /cards/named returns a paper-only print, prefer an Arena print if available."""
        if int(card_data.get("arena_id") or 0) > 0:
            return card_data
        canon_name = str(card_data.get("name") or "").strip()
        if not canon_name:
            return card_data

        idx_hit = self._name_index.get(canon_name.casefold())
        if idx_hit is not None and int(idx_hit.get("arena_id") or 0) > 0:
            return idx_hit

        games = card_data.get("games") or ()
        legalities = card_data.get("legalities") or {}
        on_arena = "arena" in games or any(
            str(legalities.get(fmt) or "").lower() in {"legal", "restricted", "banned"}
            for fmt in _ARENA_LEGALITY_FORMATS
        )
        if not on_arena:
            return card_data

        self._rate_limit_api()
        safe_name = canon_name.replace('"', '\\"')
        try:
            resp = requests.get(
                "https://api.scryfall.com/cards/search",
                params={"q": f'!"{safe_name}" game:arena', "unique": "prints"},
                timeout=10,
                headers=_SCRYFALL_HEADERS,
            )
            if resp.status_code != 200:
                return card_data
            prints = [
                c
                for c in (resp.json().get("data") or [])
                if isinstance(c, dict)
                and int(c.get("arena_id") or 0) > 0
                and str(c.get("name") or "").casefold() == canon_name.casefold()
            ]
            if prints:
                return max(prints, key=_name_index_rank)
        except requests.RequestException as exc:
            logger.debug("Arena printing search failed for '%s': %s", canon_name, exc)
        return card_data

    def get_card_by_name(self, name: str) -> ScryfallCard | None:
        """Get card data by name using Scryfall API fuzzy search.

        Useful for new sets where arena_id mappings aren't in bulk data yet.

        Args:
            name: The card name to search for

        Returns:
            ScryfallCard with card data, or None if not found
        """
        if is_unknown_card_name(name):
            return None

        card_data = self._name_index.get(name.strip().casefold())
        if card_data is not None:
            return self._card_dict_to_scryfall_card(card_data)

        # Check session cache first
        if name in self._name_cache:
            card_data = self._name_cache[name]
            if card_data:
                return self._card_dict_to_scryfall_card(card_data)
            return None

        self._rate_limit_api()

        # Use fuzzy search which handles minor variations
        url = "https://api.scryfall.com/cards/named"
        params = {"fuzzy": name}
        logger.debug(f"Fetching card by name from API: {name}")

        try:
            response = requests.get(url, params=params, timeout=10, headers=_SCRYFALL_HEADERS)
            if response.status_code == 404:
                logger.debug(f"Card not found by name: {name}")
                self._name_cache[name] = None  # Cache negative result
                return None
            response.raise_for_status()
            card_data = self._resolve_arena_printing_from_api(response.json())

            # Cache the result
            self._name_cache[name] = card_data
            aid = int(card_data.get("arena_id") or 0)
            if aid > 0:
                self._arena_index.setdefault(aid, card_data)
            return self._card_dict_to_scryfall_card(card_data)
        except requests.RequestException as e:
            logger.warning(f"API request failed for name '{name}': {e}")
            # Negative-cache failures too: only 404s were cached before, so
            # a 400/timeout re-fired on EVERY lookup — live 2026-06-09 this
            # produced 1,700+ requests for one card name in ~70 seconds.
            self._name_cache[name] = None
            return None
