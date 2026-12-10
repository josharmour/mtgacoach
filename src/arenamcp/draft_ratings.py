"""17Lands set-level rating normalization and unrated-card priors for Limited evaluation."""

from __future__ import annotations

import statistics
from dataclasses import dataclass
from typing import Any

from arenamcp.limited_rules import rules_profile
from arenamcp.set_primer import SetPrimer

PLAYABLE_Z = -0.75
UNPLAYABLE_Z = -1.5
UNPLAYABLE_CREDIT = 0.25

UNRATED_PRIOR = -1.0
UNRATED_RARE_PRIOR = {"M": 0.2, "R": 0.0}
UNRATED_WALKER_BODY_PRIOR = 0.4
RARELY_PLAYED_PRIOR = -1.4
RARELY_PLAYED_RATE = 0.35
RARELY_PLAYED_SHARE = 0.45
ALSA_FIT_MIN_CARDS = 30
UNRATED_ALSA_MIN, UNRATED_ALSA_MAX = -1.0, 1.2
YOUNG_FORMAT_GAMES = 500


@dataclass
class _SetStats:
    median_games: dict[str, float]
    game_wr_mean: float | None
    game_wr_sd: float | None
    alsa_fit: tuple[float, float] | None = None
    young: bool = False


def _format_games(card: Any) -> int:
    """Games in the event's own format."""
    own = getattr(card, "format_games", None)
    return card.games if own is None else own


def _alsa_fit(rated: list[Any]) -> tuple[float, float] | None:
    """Least-squares line baseline ~ ALSA over rated cards."""
    points = [(card.alsa, card.baseline) for card in rated if getattr(card, "alsa", None)]
    if len(points) < ALSA_FIT_MIN_CARDS:
        return None
    xs = [x for x, _ in points]
    ys = [y for _, y in points]
    spread = statistics.pvariance(xs)
    if spread <= 0:
        return None
    mean_x, mean_y = statistics.fmean(xs), statistics.fmean(ys)
    slope = sum((x - mean_x) * (y - mean_y) for x, y in points) / len(points) / spread
    if slope >= 0:
        return None
    return mean_y - slope * mean_x, slope


def _set_stats(primer: SetPrimer | None) -> _SetStats:
    """Typical rated card distributions per rarity for judging unrated cards."""
    if primer is None:
        return _SetStats({}, None, None)
    rated = [card for card in primer.cards.values() if card.baseline is not None]
    median_games = {}
    for rarity in {card.rarity for card in rated}:
        games = [_format_games(card) for card in rated if card.rarity == rarity and _format_games(card) > 0]
        if len(games) >= 3:
            median_games[rarity] = float(statistics.median(games))
    fit = _alsa_fit(rated)
    own = [card.format_games for card in rated if getattr(card, "format_games", None) is not None]
    young = len(own) >= 10 and statistics.median(own) < YOUNG_FORMAT_GAMES
    game_wrs = [card.game_wr for card in rated if card.game_wr is not None]
    if len(game_wrs) >= 10 and statistics.pstdev(game_wrs) > 0:
        return _SetStats(median_games, statistics.fmean(game_wrs), statistics.pstdev(game_wrs), fit, young)
    return _SetStats(median_games, None, None, fit, young)


def _rarely_played(card: Any, stats: _SetStats) -> str | None:
    """Why an unrated card looks like one drafters leave out, or None."""
    if card.play_rate is not None:
        if card.play_rate < RARELY_PLAYED_RATE:
            return f"{card.play_rate:.0%} of drafted copies played"
        return None
    median = stats.median_games.get(card.rarity)
    games = _format_games(card)
    if median and games / median < RARELY_PLAYED_SHARE:
        return f"{games / median:.0%} of a typical card's games"
    return None


def _unrated_prior(card: Any, stats: _SetStats) -> tuple[float, str]:
    """Prior quality score for an unrated card using ALSA or rarity."""
    if card.rarity in UNRATED_RARE_PRIOR or stats.young:
        alsa = getattr(card, "alsa", None)
        if alsa and stats.alsa_fit:
            intercept, slope = stats.alsa_fit
            z = max(UNRATED_ALSA_MIN, min(UNRATED_ALSA_MAX, intercept + slope * alsa))
            return round(z, 3), f"unrated; drafters take it around pick {alsa:.1f}"
        if card.rarity in UNRATED_RARE_PRIOR:
            cmc = getattr(card, "cmc", None)
            if (
                not alsa
                and getattr(card, "game_wr", None) is None
                and "planeswalker" in str(card.types).lower()
                and cmc is not None
                and 0 < cmc <= 6
                and rules_profile({"type_line": card.types, "oracle_text": card.oracle})["unconditional_body"]
            ):
                return UNRATED_WALKER_BODY_PRIOR, "unrated; estimated standalone planeswalker/body prior"
            return UNRATED_RARE_PRIOR[card.rarity], "unrated rare; rarity prior"
    return UNRATED_PRIOR, "unrated; assumed below average"


def card_value(card: Any, stats: _SetStats) -> tuple[float, str, bool]:
    """Return ``(base_score_in_z_units, reason, rated)`` for a primer card."""
    if card.baseline is not None:
        return card.baseline, f"GIH {card.gih_wr:.1%} (z {card.baseline:+.2f})", True
    if "Land" in card.types and not card.colors and card.rarity in {"C", ""}:
        return -2.0, "basic/utility land", False
    rarely = _rarely_played(card, stats)
    if rarely:
        return RARELY_PLAYED_PRIOR, f"unrated; rarely played ({rarely})", False
    prior, prior_reason = _unrated_prior(card, stats)
    if card.game_wr is not None and stats.game_wr_sd and stats.game_wr_mean is not None:
        sd = stats.game_wr_sd
        noise = card.game_wr * (1.0 - card.game_wr) / max(1, card.games)
        weight = sd * sd / (sd * sd + noise)
        prior_wr = stats.game_wr_mean + prior * sd
        estimate = prior_wr + weight * (card.game_wr - prior_wr)
        z = max(-2.0, min(1.5, (estimate - stats.game_wr_mean) / sd))
        reason = f"unrated; game win rate {card.game_wr:.1%} over {card.games} games"
        if "drafters" in prior_reason:
            reason += ", " + prior_reason.removeprefix("unrated; ")
        return round(z, 3), reason, False
    return prior, prior_reason, False
