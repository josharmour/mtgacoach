"""17lands draft statistics with JSON download and caching."""

import json
import logging
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import requests

from arenamcp.cache_utils import FileCache
from arenamcp.draft_grades import grade_rows
from arenamcp.limited_formats import (  # noqa: F401  (re-exported)
    alchemy_expansion,
    draft_format_from_event,
    ratings_expansion,
    ratings_format,
    use_event_expansion,
)

logger = logging.getLogger(__name__)

# Cache configuration
CACHE_DIR = Path.home() / ".arenamcp" / "cache" / "17lands"
CACHE_MAX_AGE_HOURS = 24
SEVENTEEN_LANDS_URL = "https://www.17lands.com/card_ratings/data"
SEVENTEEN_LANDS_COLOR_URL = "https://www.17lands.com/color_ratings/data"
# Pre-aggregated CC BY 4.0 17Lands Public Dataset ratings served by mtgacoach.com
# (full GIH WR, GP WR, OH WR, IWD, ALSA, ATA, play_rate, and color-pair stats).
HOSTED_RATINGS_BASE_URL = "https://mtgacoach.com/v1/limited/sets"
# A full Limited set (>= 100 cards) with fewer than 35% rated cards indicates a
# thin rolling-window response (e.g. only 1 day of games) rather than full data.
MIN_HEALTHY_RATED_RATIO = 0.35
# Re-probe the hosted bundle for a still-thin cache after 30 minutes (e.g. transient outage or day-1 rollout).
_HOSTED_THIN_RETRY_S = 1800.0

# Mapping from color letter sets (sorted) to 17lands color_name keys.
# 17lands formats names like "Mono-White (W)", "Azorius (WU)", "Bant (WUG)".
# We parse on the parenthesized letters instead of the archetype name.
COLOR_LETTERS = ("W", "U", "B", "R", "G")

# Alchemy pair rates replace the base set's once this many two-color games exist.
MIN_ALCHEMY_PAIR_GAMES = 1000


_WIN_RATE_FIELDS = (
    "ever_drawn_win_rate",
    "ever_drawn_game_count",
    "drawn_improvement_win_rate",
    "win_rate",
    "game_count",
    "opening_hand_win_rate",
    "drawn_win_rate",
    "never_drawn_win_rate",
)


def merge_alchemy_rows(alchemy: list[dict[str, Any]], base: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Alchemy rows, with base-set win rates for paper cards the Alchemy data hides.

    Pick order (ALSA/ATA) always comes from the Alchemy format; only rows whose
    win rates are hidden take the base set's win rates and sample sizes.
    """
    base_by_name = {str(row.get("name") or "").lower(): row for row in base}
    merged: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in alchemy:
        name = str(row.get("name") or "").lower()
        seen.add(name)
        paper = base_by_name.get(name)
        if row.get("ever_drawn_win_rate") is None and paper and paper.get("ever_drawn_win_rate") is not None:
            # The sample sizes travel with the rates they belong to; the format's own
            # count stays, so a 6-day-old Alchemy card is not "rarely played" next
            # to paper cards carrying weeks of base-set games.
            own_games = row.get("ever_drawn_game_count") or 0
            row = dict(row) | {key: paper.get(key) for key in _WIN_RATE_FIELDS}
            row["format_game_count"] = own_games
            row["win_rates_from"] = "base"
        merged.append(row)
    merged.extend(row for name, row in base_by_name.items() if name and name not in seen)
    return merged


def merge_public_catalog_rows(
    rows: list[dict[str, Any]], catalog_cards: dict[str, dict[str, Any]]
) -> list[dict[str, Any]]:
    """Fill in GIH/GP/IWD/ALSA/play_rate from precomputed 17Lands public game data when live API omits them."""
    if not catalog_cards:
        return rows
    by_name = {str(name).lower(): card for name, card in catalog_cards.items()}
    merged: list[dict[str, Any]] = []
    for row in rows:
        name = str(row.get("name") or "").lower()
        cat = by_name.get(name)
        if cat is not None:
            updates: dict[str, Any] = {}
            if row.get("ever_drawn_win_rate") is None:
                gih_wr = cat.get("gih_wr")
                gp_wr = cat.get("gp_wr")
                games = int(cat.get("gih_games") or 0)
                if gih_wr is not None or gp_wr is not None:
                    updates.update(
                        {
                            "ever_drawn_win_rate": gih_wr,
                            "ever_drawn_game_count": games,
                            "win_rate": gp_wr,
                            "game_count": int(cat.get("gp_games") or games),
                        }
                    )
            if row.get("opening_hand_win_rate") is None and cat.get("oh_wr") is not None:
                updates["opening_hand_win_rate"] = cat.get("oh_wr")
            if row.get("drawn_improvement_win_rate") is None and cat.get("iwd") is not None:
                updates["drawn_improvement_win_rate"] = cat.get("iwd")
            if row.get("play_rate") is None and cat.get("play_rate") is not None:
                updates["play_rate"] = cat.get("play_rate")
            if row.get("avg_seen") is None and cat.get("alsa") is not None:
                updates["avg_seen"] = cat.get("alsa")
            if row.get("avg_pick") is None and cat.get("ata") is not None:
                updates["avg_pick"] = cat.get("ata")
            if updates:
                row = dict(row) | updates
        merged.append(row)
    return merged


def _rows_are_thin(rows: list[dict[str, Any]]) -> bool:
    """True when card-rating rows lack full-set coverage (rotated or thin 1-day window)."""
    rated = sum(1 for row in rows if row.get("ever_drawn_win_rate") is not None)
    if rated < 20:
        return True
    if len(rows) >= 100 and rated < int(len(rows) * MIN_HEALTHY_RATED_RATIO):
        return True
    return False


_STATIC_META_FIELDS = ("color", "rarity", "types", "url", "url_back")
_EXTRA_RATING_FIELDS = ("avg_seen", "avg_pick", "play_rate")


def _row_has_usable_mtga_ids(rows: list[dict[str, Any]]) -> bool:
    """True when hosted rows carry usable Arena mtga_ids for set_primer.collect_set_cards()."""
    if not rows:
        return False
    with_id = sum(1 for row in rows if isinstance(row, dict) and int(row.get("mtga_id") or 0) > 0)
    return with_id >= min(len(rows), max(20, int(len(rows) * 0.5)))


def _merge_hosted_onto_existing(
    existing_rows: list[dict[str, Any]], hosted_rows: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Combine hosted public ratings with existing card rows, preserving authoritative mtga_id/meta."""
    exact_by_name: dict[str, dict[str, Any]] = {}
    front_by_name: dict[str, dict[str, Any]] = {}
    for row in existing_rows:
        if not isinstance(row, dict):
            continue
        name = str(row.get("name") or "").strip().lower()
        if not name:
            continue
        exact_by_name[name] = row
        front = name.split("//", 1)[0].strip()
        if front and front not in front_by_name:
            front_by_name[front] = row

    merged: list[dict[str, Any]] = []
    seen_existing: set[int] = set()
    for hrow in hosted_rows:
        if not isinstance(hrow, dict):
            continue
        name = str(hrow.get("name") or "").strip().lower()
        if not name:
            continue
        front = name.split("//", 1)[0].strip()
        erow = exact_by_name.get(name) or front_by_name.get(front)
        out = dict(hrow)
        if erow is not None:
            seen_existing.add(id(erow))
            if int(out.get("mtga_id") or 0) <= 0 and int(erow.get("mtga_id") or 0) > 0:
                out["mtga_id"] = int(erow["mtga_id"])
            for field in _STATIC_META_FIELDS:
                if not out.get(field) and erow.get(field):
                    out[field] = erow[field]
            if out.get("ever_drawn_win_rate") is None and erow.get("ever_drawn_win_rate") is not None:
                for field in _WIN_RATE_FIELDS:
                    if out.get(field) is None and erow.get(field) is not None:
                        out[field] = erow[field]
            for field in _EXTRA_RATING_FIELDS:
                if out.get(field) is None and erow.get(field) is not None:
                    out[field] = erow[field]
            if not out.get("grade") and erow.get("grade"):
                out["grade"] = erow["grade"]
            if out.get("z_score") is None and erow.get("z_score") is not None:
                out["z_score"] = erow["z_score"]
        merged.append(out)

    for row in existing_rows:
        if isinstance(row, dict) and id(row) not in seen_existing:
            merged.append(dict(row))
    return merged


def _parse_color_key(color_name: str) -> str | None:
    """Extract parenthesized color letters from a 17lands color_name string."""
    if "(" not in color_name or ")" not in color_name:
        return None
    letters = color_name[color_name.index("(") + 1 : color_name.index(")")].strip().upper()
    if not letters or not all(c in COLOR_LETTERS for c in letters):
        return None
    # Normalize to WUBRG order
    return "".join(c for c in COLOR_LETTERS if c in letters)


@dataclass
class DraftStats:
    """17lands draft statistics for a card."""

    name: str
    set_code: str
    gih_wr: float | None  # Games in Hand Win Rate (0.0-1.0)
    alsa: float | None  # Average Last Seen At
    iwd: float | None  # Improvement When Drawn
    games_in_hand: int  # Sample size for GIH WR
    grade: str = ""  # Canonical A+..F letter grade ("" when unrated)
    z_score: float | None = None  # Within-set GIH WR z-score


@dataclass
class ColorPairStats:
    """17lands win rate and popularity for a color combination."""

    color_key: str  # Normalized WUBRG-ordered letters, e.g. "WU", "BRG"
    wins: int
    games: int
    win_rate: float  # wins/games (0.0-1.0), or overall baseline if games == 0


class DraftStatsCache:
    """17lands draft statistics with JSON download and caching.

    Downloads and caches 17lands card ratings by set, providing
    GIH WR, ALSA, and IWD metrics for draft card evaluation.
    """

    def __init__(self, cache_dir: Path | None = None):
        """Initialize the cache.

        Args:
            cache_dir: Directory for cache files. Defaults to ~/.arenamcp/cache/17lands/
        """
        self._cache_dir = cache_dir or CACHE_DIR
        self._file_cache = FileCache(self._cache_dir, ttl_seconds=CACHE_MAX_AGE_HOURS * 3600)

        # In-memory cache: {(expansion, draft_format): {card_name_lower: DraftStats}}
        self._stats_cache: dict[tuple[str, str], dict[str, DraftStats]] = {}
        # In-memory cache: {(expansion, draft_format): list[dict[str, Any]]}
        self._raw_cache: dict[tuple[str, str], list[dict[str, Any]]] = {}
        # In-memory cache: {(expansion, draft_format): {color_key: ColorPairStats}}
        self._color_cache: dict[tuple[str, str], dict[str, ColorPairStats]] = {}
        # Track last hosted ratings attempt time per (expansion, draft_format) to rate-limit retries
        self._hosted_attempted: dict[tuple[str, str], float] = {}

    def _get_cache_path(self, set_code: str, draft_format: str = "PremierDraft") -> Path:
        """Get path to the cached JSON file for a set and draft format."""
        return self._cache_dir / f"{set_code.upper()}_{draft_format}.json"

    def _is_cache_stale(self, set_code: str, draft_format: str = "PremierDraft") -> bool:
        """Check if the cache file is older than CACHE_MAX_AGE_HOURS."""
        cache_path = self._get_cache_path(set_code, draft_format)
        return not self._file_cache.is_cache_valid(cache_path)

    def _hosted_ratings_url(self, set_code: str, draft_format: str) -> str:
        base = (
            os.environ.get("ARENAMCP_LIMITED_RATINGS_BASE_URL", HOSTED_RATINGS_BASE_URL).strip().rstrip("/")
        )
        if not base:
            return ""
        return f"{base}/{set_code.upper()}/ratings?format={draft_format}"

    def _write_hosted_cache(
        self,
        expansion: str,
        draft_format: str,
        cards: list[dict[str, Any]],
        comb_pairs: list[dict[str, Any]] | None = None,
    ) -> None:
        """Persist hosted card ratings and optional combined color pairs, clearing stale memory state."""
        rated = sum(
            1 for row in cards if isinstance(row, dict) and row.get("ever_drawn_win_rate") is not None
        )
        try:
            self._cache_dir.mkdir(parents=True, exist_ok=True)
            cache_path = self._get_cache_path(expansion, draft_format)
            cache_path.write_text(json.dumps(cards), encoding="utf-8")
            if isinstance(comb_pairs, list) and comb_pairs:
                cpath = self._get_color_cache_path(expansion, True, draft_format)
                cpath.write_text(json.dumps(comb_pairs), encoding="utf-8")
                self._color_cache.pop((expansion, draft_format), None)
            logger.info(
                f"Cached hosted 17lands public ratings for {expansion} ({draft_format}): "
                f"{rated}/{len(cards)} rated cards -> {cache_path}"
            )
        except Exception as e:
            logger.debug(f"Failed writing hosted ratings cache for {expansion}: {e}")

    def _download_hosted_bundle(
        self,
        set_code: str,
        draft_format: str = "PremierDraft",
        *,
        write_cache: bool = True,
        require_mtga_ids: bool = True,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]] | None] | None:
        """Fetch pre-aggregated CC BY 4.0 17Lands public-dataset ratings from mtgacoach.com.

        Populates both the card-ratings cache and the combined color-pair cache in
        one small (~40 KB) request. Returns None on any failure or non-bundle response
        so callers degrade cleanly to direct 17Lands/local-catalog fallbacks.
        """
        expansion = set_code.upper()
        key = (expansion, draft_format)
        self._hosted_attempted[key] = time.monotonic()
        url = self._hosted_ratings_url(expansion, draft_format)
        if not url:
            return None
        try:
            response = requests.get(url, timeout=15)
            response.raise_for_status()
            payload = response.json()
        except Exception as e:
            logger.debug(f"Hosted 17lands ratings for {expansion} ({draft_format}) unavailable: {e}")
            return None

        if not isinstance(payload, dict) or payload.get("ok") is not True:
            return None
        cards = payload.get("cards")
        if not isinstance(cards, list) or not cards:
            return None
        rated = sum(
            1 for row in cards if isinstance(row, dict) and row.get("ever_drawn_win_rate") is not None
        )
        if rated < 20:
            return None
        if require_mtga_ids and not _row_has_usable_mtga_ids(cards):
            logger.debug(
                f"Hosted 17lands ratings for {expansion} ({draft_format}) missing mtga_id metadata; "
                "deferring to 17lands card list merge"
            )
            return None

        raw_pairs = payload.get("color_pairs_combined")
        comb_pairs = raw_pairs if (isinstance(raw_pairs, list) and raw_pairs) else None
        if write_cache:
            self._write_hosted_cache(expansion, draft_format, cards, comb_pairs)
        return cards, comb_pairs

    def _download_set_data(self, set_code: str, draft_format: str = "PremierDraft") -> list[dict[str, Any]]:
        """Download card ratings JSON (hosted public-dataset bundle first, then 17lands API).

        Args:
            set_code: Set code like 'DSK', 'BLB', etc.
            draft_format: Draft format like 'PremierDraft', 'TradDraft', 'PickTwoDraft'.

        Returns:
            List of card data dicts in 17lands schema.

        Raises:
            requests.RequestException: If download fails.
        """
        expansion = set_code.upper()
        hosted = self._download_hosted_bundle(
            expansion, draft_format, write_cache=False, require_mtga_ids=False
        )
        if hosted is not None:
            hosted_cards, comb_pairs = hosted
            if _row_has_usable_mtga_ids(hosted_cards):
                self._write_hosted_cache(expansion, draft_format, hosted_cards, comb_pairs)
                return hosted_cards

        url = f"{SEVENTEEN_LANDS_URL}?expansion={expansion}&format={draft_format}"
        logger.info(f"Downloading 17lands data from {url}...")

        response = requests.get(url, timeout=30)
        response.raise_for_status()

        data = response.json()

        if hosted is not None and isinstance(data, list):
            hosted_cards, comb_pairs = hosted
            merged = _merge_hosted_onto_existing(data, hosted_cards)
            cur_rated = sum(
                1 for r in data if isinstance(r, dict) and r.get("ever_drawn_win_rate") is not None
            )
            new_rated = sum(
                1 for r in merged if isinstance(r, dict) and r.get("ever_drawn_win_rate") is not None
            )
            if new_rated > cur_rated:
                data = merged
                self._write_hosted_cache(expansion, draft_format, data, comb_pairs)
                return data

        # Save to cache
        self._cache_dir.mkdir(parents=True, exist_ok=True)
        cache_path = self._get_cache_path(expansion, draft_format)
        cache_path.write_text(json.dumps(data), encoding="utf-8")
        logger.info(f"Cached 17lands data to {cache_path}")

        return data

    def _parse_json(self, cards_data: list[dict[str, Any]], set_code: str) -> dict[str, DraftStats]:
        """Parse 17lands JSON into DraftStats dict keyed by lowercase card name.

        17lands JSON fields:
        - name: Card name
        - avg_seen: ALSA (Average Last Seen At)
        - ever_drawn_win_rate: GIH WR (Games in Hand Win Rate)
        - ever_drawn_game_count: Number of games for GIH WR
        - drawn_improvement_win_rate: IWD (Improvement When Drawn)
        """
        result: dict[str, DraftStats] = {}
        computed_grades = grade_rows(cards_data)

        for card, (grade, z_score) in zip(cards_data, computed_grades, strict=True):
            name = card.get("name", "").strip()
            if not name:
                continue

            # Parse win rates (already as decimals 0.0-1.0, or null)
            gih_wr = card.get("ever_drawn_win_rate")
            alsa = card.get("avg_seen")
            iwd = card.get("drawn_improvement_win_rate")
            games_in_hand = card.get("ever_drawn_game_count") or 0

            stats = DraftStats(
                name=name,
                set_code=set_code.upper(),
                gih_wr=gih_wr,
                alsa=alsa,
                iwd=iwd,
                games_in_hand=games_in_hand,
                grade=grade,
                z_score=z_score,
            )

            result[name.lower()] = stats

        logger.info(f"Parsed {len(result)} cards from 17lands data for {set_code}")
        return result

    def _needs_thin_retry(self, key: tuple[str, str]) -> bool:
        raw = self._raw_cache.get(key)
        if not raw or len(raw) < 100 or not _rows_are_thin(raw):
            return False
        last_try = self._hosted_attempted.get(key)
        return last_try is None or (time.monotonic() - last_try) >= _HOSTED_THIN_RETRY_S

    def _load_set(self, set_code: str) -> dict[str, DraftStats]:
        """Load set data from cache or download if needed."""
        set_code = set_code.upper()
        expansion = ratings_expansion(set_code)
        draft_format = ratings_format(set_code)
        key = (expansion, draft_format)

        # Check in-memory cache first unless thin cached rows are due for a hosted retry
        needs_retry = self._needs_thin_retry(key) or (
            expansion != set_code and self._needs_thin_retry((set_code, draft_format))
        )
        if key in self._stats_cache and not needs_retry:
            return self._stats_cache[key]

        # Parse and cache in memory
        self._stats_cache[key] = self._parse_json(self.get_raw_ratings(set_code), set_code)
        return self._stats_cache[key]

    def _expansion_rows(self, expansion: str, draft_format: str = "PremierDraft") -> list[dict[str, Any]]:
        expansion = expansion.upper()
        key = (expansion, draft_format)
        cache_path = self._get_cache_path(expansion, draft_format)
        valid = cache_path.exists() and not self._is_cache_stale(expansion, draft_format)
        if valid and key in self._raw_cache and not self._needs_thin_retry(key):
            return self._raw_cache[key]
        if valid and key in self._raw_cache:
            rows = self._raw_cache[key]
        elif valid:
            logger.info(f"Loading cached 17lands data from {cache_path}")
            with open(cache_path, encoding="utf-8") as f:
                rows = json.load(f)
        else:
            rows = self._download_set_data(expansion, draft_format)

        # If a full-size cached file (>= 100 cards) has thin ratings (e.g. old 1-day
        # /card_ratings/data cache with only 44/336 commons or 0/290 rotated cards),
        # try upgrading it from the hosted public-dataset bundle (rate-limited by
        # _HOSTED_THIN_RETRY_S) while preserving existing mtga_id/static metadata and
        # only overwriting disk when hosted strictly increases rated card coverage.
        last_try = self._hosted_attempted.get(key)
        can_retry_hosted = last_try is None or (time.monotonic() - last_try) >= _HOSTED_THIN_RETRY_S
        if len(rows) >= 100 and _rows_are_thin(rows) and can_retry_hosted:
            hosted = self._download_hosted_bundle(
                expansion, draft_format, write_cache=False, require_mtga_ids=False
            )
            if hosted is not None:
                hosted_cards, comb_pairs = hosted
                merged = _merge_hosted_onto_existing(rows, hosted_cards)
                cur_rated = sum(
                    1 for r in rows if isinstance(r, dict) and r.get("ever_drawn_win_rate") is not None
                )
                new_rated = sum(
                    1 for r in merged if isinstance(r, dict) and r.get("ever_drawn_win_rate") is not None
                )
                if new_rated > cur_rated:
                    rows = merged
                    self._write_hosted_cache(expansion, draft_format, rows, comb_pairs)
                    self._stats_cache.pop(key, None)

        if _rows_are_thin(rows):
            # Rotated or thinly rated sets: user cache first, then packaged catalog,
            # else a background rebuild from 17lands' public game data.
            try:
                from arenamcp import seventeenlands_catalog

                catalog_cards = seventeenlands_catalog.resolve_catalog(expansion, self._cache_dir)
            except Exception as e:
                logger.debug(f"Public catalog fallback for {expansion} unavailable: {e}")
                catalog_cards = None
            if catalog_cards:
                rows = merge_public_catalog_rows(rows, catalog_cards)
        self._raw_cache[key] = rows
        return rows

    def get_raw_ratings(self, set_code: str) -> list[dict[str, Any]]:
        """The 17lands rows for the current event's format (mtga_id, ATA, ALSA, GIH, IWD...).

        For an Alchemy event the rows are the Alchemy expansion's, with base-set win
        rates filled in where 17lands still hides them.
        """
        set_code = set_code.upper()
        expansion = ratings_expansion(set_code)
        draft_format = ratings_format(set_code)
        rows = self._expansion_rows(expansion, draft_format)
        if expansion == set_code:
            return rows
        try:
            base = self._expansion_rows(set_code, draft_format)
        except requests.RequestException as e:
            logger.warning(f"Base-set 17lands data for {set_code} unavailable: {e}")
            return rows
        return merge_alchemy_rows(rows, base)

    def load_set(self, set_code: str) -> None:
        """Pre-load a set's data into memory.

        Args:
            set_code: Set code like 'DSK', 'BLB', etc.
        """
        self._load_set(set_code)

    def get_draft_rating(self, card_name: str, set_code: str) -> DraftStats | None:
        """Get draft statistics for a card.

        Args:
            card_name: Card name (case-insensitive)
            set_code: Set code like 'DSK', 'BLB', etc.

        Returns:
            DraftStats with GIH WR, ALSA, IWD metrics, or None if not found.
        """
        try:
            set_data = self._load_set(set_code)
        except requests.RequestException as e:
            logger.warning(f"Failed to load 17lands data for {set_code}: {e}")
            return None

        return set_data.get(card_name.lower())

    # -- Color-pair win rates -----------------------------------------------

    def _get_color_cache_path(
        self,
        set_code: str,
        combine_splash: bool = True,
        draft_format: str = "PremierDraft",
    ) -> Path:
        # "Combined": each pair includes its splash decks; the split rows (pure,
        # "+ Splash", three-color summaries) stay in the original file.
        suffix = "ColorRatingsCombined" if combine_splash else "ColorRatings"
        if draft_format and draft_format != "PremierDraft":
            return self._cache_dir / f"{set_code.upper()}_{draft_format}_{suffix}.json"
        return self._cache_dir / f"{set_code.upper()}_{suffix}.json"

    def _download_color_data(
        self,
        set_code: str,
        combine_splash: bool = True,
        draft_format: str = "PremierDraft",
    ) -> list[dict[str, Any]]:
        """Download per-color-pair win rates from 17lands.

        Pair strength uses ``combine_splash`` (splash decks counted in their
        pair). 2026-10-13: the pure two-color rows left out ~60% of BG decks
        (they splash) and ranked it 6th; combined it is 3rd, as the post-release
        guides and the 17lands rankings have it. The split rows are kept for
        opponent deck priors (``opponent_tricks``).
        """
        url = (
            f"{SEVENTEEN_LANDS_COLOR_URL}?expansion={set_code.upper()}"
            f"&event_type={draft_format}&start_date=2020-01-01&end_date=2099-12-31"
            + ("&combine_splash=true" if combine_splash else "")
        )
        logger.info(f"Downloading 17lands color data from {url}...")
        response = requests.get(url, timeout=30)
        response.raise_for_status()
        data = response.json()
        self._cache_dir.mkdir(parents=True, exist_ok=True)
        cache_path = self._get_color_cache_path(set_code, combine_splash, draft_format)
        cache_path.write_text(json.dumps(data), encoding="utf-8")
        logger.info(f"Cached 17lands color data to {cache_path}")
        return data

    def _parse_color_data(self, raw: list[dict[str, Any]]) -> dict[str, ColorPairStats]:
        result: dict[str, ColorPairStats] = {}
        for row in raw:
            name = row.get("color_name", "")
            if row.get("is_summary"):
                continue
            # "Azorius (WU) + Splash" parses to the same letters as "Azorius (WU)"
            # and used to overwrite it, so every pair rate was its splash variant.
            if "splash" in name.lower() or str(row.get("short_name") or "").endswith("+"):
                continue
            key = _parse_color_key(name)
            if key is None:
                continue
            wins = int(row.get("wins") or 0)
            games = int(row.get("games") or 0)
            if games <= 0:
                continue
            result[key] = ColorPairStats(
                color_key=key,
                wins=wins,
                games=games,
                win_rate=wins / games,
            )
        return result

    def _load_color_data(self, set_code: str) -> dict[str, ColorPairStats]:
        set_code = set_code.upper()
        expansion = ratings_expansion(set_code)
        draft_format = ratings_format(set_code)
        key = (expansion, draft_format)
        if key in self._color_cache:
            return self._color_cache[key]
        parsed = self._load_expansion_colors(expansion, draft_format)
        if expansion != set_code and sum(p.games for p in parsed.values() if len(p.color_key) == 2) < (
            MIN_ALCHEMY_PAIR_GAMES
        ):
            logger.info(f"{expansion} has too few games for pair win rates; using {set_code}")
            parsed = self._load_expansion_colors(set_code, draft_format)
        self._color_cache[key] = parsed
        return parsed

    def _load_expansion_colors(
        self, set_code: str, draft_format: str = "PremierDraft"
    ) -> dict[str, ColorPairStats]:
        cache_path = self._get_color_cache_path(set_code, True, draft_format)
        if cache_path.exists() and self._file_cache.is_cache_valid(cache_path):
            try:
                with open(cache_path, encoding="utf-8") as f:
                    raw = json.load(f)
            except Exception as e:
                logger.warning(f"Failed to read cached color data for {set_code}: {e}")
                raw = self._download_color_data(set_code, True, draft_format)
        else:
            raw = self._download_color_data(set_code, True, draft_format)

        parsed = self._parse_color_data(raw)
        logger.info(f"Loaded {len(parsed)} color-pair entries for {set_code} ({draft_format})")
        return parsed

    def get_color_rows(self, set_code: str, combine_splash: bool = False) -> list[dict[str, Any]] | None:
        """17lands color-rating rows as served (split rows by default), cached on disk."""
        base = set_code.upper()
        expansion = ratings_expansion(base)
        draft_format = ratings_format(base)
        path = self._get_color_cache_path(expansion, combine_splash, draft_format)
        try:
            if path.exists() and self._file_cache.is_cache_valid(path):
                rows = json.loads(path.read_text(encoding="utf-8"))
            else:
                rows = self._download_color_data(expansion, combine_splash, draft_format)
        except Exception as e:
            logger.debug(f"Color rows for {expansion} ({draft_format}) unavailable: {e}")
            return None
        return rows if isinstance(rows, list) else None

    def get_color_pair_stats(self, set_code: str) -> dict[str, ColorPairStats]:
        """Return per-color-pair win rates for a set (splash decks counted in their pair).

        Keyed by normalized WUBRG-ordered color letters (e.g. "WU", "BRG").
        Empty dict if the lookup fails.
        """
        try:
            return self._load_color_data(set_code)
        except requests.RequestException as e:
            logger.warning(f"Failed to load 17lands color data for {set_code}: {e}")
            return {}
        except Exception as e:
            logger.debug(f"Color data load failed for {set_code}: {e}")
            return {}
