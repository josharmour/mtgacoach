"""Canonical Limited letter grades (A+..F) and display metadata.

Matches the 13-step z-score grading scale served by the mtgacoach.com Limited
Hub so overlay badges, draft evaluations, set primers, and spoken commentary
all report identical card grades.
"""

from __future__ import annotations

import math
import statistics
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

GRADE_STEPS: tuple[str, ...] = (
    "A+",
    "A",
    "A-",
    "B+",
    "B",
    "B-",
    "C+",
    "C",
    "C-",
    "D+",
    "D",
    "D-",
    "F",
)
VALID_GRADES: frozenset[str] = frozenset(GRADE_STEPS)
_GRADE_RANK: dict[str, int] = {grade: len(GRADE_STEPS) - idx for idx, grade in enumerate(GRADE_STEPS)}

# Exact 13-step z-score cutoffs matching website/limited_hub.py.
GRADE_THRESHOLDS: tuple[tuple[float, str], ...] = (
    (2.0, "A+"),
    (1.6, "A"),
    (1.2, "A-"),
    (0.85, "B+"),
    (0.5, "B"),
    (0.18, "B-"),
    (-0.15, "C+"),
    (-0.48, "C"),
    (-0.82, "C-"),
    (-1.18, "D+"),
    (-1.55, "D"),
    (-1.95, "D-"),
)

DEFAULT_MEAN_WR: float = 0.55
DEFAULT_STD_WR: float = 0.035
MIN_STD_WR: float = 0.015


@dataclass(frozen=True)
class GradeTierMeta:
    """Visual tier bucket and hex colors for a letter grade badge."""

    bucket: str  # "a" | "b" | "c" | "d" | "none"
    fg: str
    bg: str
    border: str
    accent: str

    def to_dict(self) -> dict[str, str]:
        return {
            "bucket": self.bucket,
            "fg": self.fg,
            "bg": self.bg,
            "border": self.border,
            "accent": self.accent,
        }

    def __getitem__(self, key: str) -> str:
        if key in ("bucket", "fg", "bg", "border", "accent"):
            return getattr(self, key)
        raise KeyError(key)

    def get(self, key: str, default: Any = None) -> Any:
        if key in ("bucket", "fg", "bg", "border", "accent"):
            return getattr(self, key)
        return default

    def __contains__(self, key: object) -> bool:
        return key in ("bucket", "fg", "bg", "border", "accent")


# Display hex palette aligned with limited_hub.css and dark desktop theme:
# A: emerald-gold, B: teal/blue, C: slate-amber, D/F: muted crimson/gray.
_TIER_META: dict[str, GradeTierMeta] = {
    "a": GradeTierMeta(
        bucket="a",
        fg="#5ce071",
        bg="#142b1d",
        border="#3fb950",
        accent="#e0b84c",
    ),
    "b": GradeTierMeta(
        bucket="b",
        fg="#58c4dc",
        bg="#132531",
        border="#39a0c5",
        accent="#58a6ff",
    ),
    "c": GradeTierMeta(
        bucket="c",
        fg="#e2b96f",
        bg="#24221d",
        border="#9a7d46",
        accent="#d29922",
    ),
    "d": GradeTierMeta(
        bucket="d",
        fg="#ff7b72",
        bg="#2a191a",
        border="#b84a45",
        accent="#f85149",
    ),
    "none": GradeTierMeta(
        bucket="none",
        fg="#9aa5b1",
        bg="#1b2027",
        border="#313a45",
        accent="#6e7681",
    ),
}


def _finite_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) else None


def normalize_grade(grade: Any) -> str:
    """Return a canonical grade string in ``A+``..``F``, or ``""`` if invalid."""
    text = str(grade or "").strip().upper()
    return text if text in VALID_GRADES else ""


def grade_rank(grade: Any) -> int:
    """Numeric sort rank for a grade (``A+`` = 13 down to ``F`` = 1, unrated = 0)."""
    return _GRADE_RANK.get(normalize_grade(grade), 0)


def compute_distribution(win_rates: Iterable[float | None]) -> tuple[float, float]:
    """Compute ``(mean_wr, std_wr)`` across finite rated cards with standard floors."""
    rated = [val for raw in win_rates if (val := _finite_float(raw)) is not None]
    mean_wr = statistics.mean(rated) if rated else DEFAULT_MEAN_WR
    std_wr = statistics.pstdev(rated) if len(rated) >= 2 else DEFAULT_STD_WR
    if std_wr < MIN_STD_WR:
        std_wr = DEFAULT_STD_WR
    return mean_wr, std_wr


def grade_from_z(z_score: float | None) -> str:
    """Map a finite z-score onto the 13-step ``A+``..``F`` scale (``""`` if invalid)."""
    z = _finite_float(z_score)
    if z is None:
        return ""
    for cutoff, label in GRADE_THRESHOLDS:
        if z >= cutoff:
            return label
    return "F"


def compute_grade_and_z(
    gih_wr: float | None,
    mean_wr: float = DEFAULT_MEAN_WR,
    std_wr: float = DEFAULT_STD_WR,
) -> tuple[str, float | None]:
    """Compute ``(grade, z_score)`` for a single card's GIH win rate.

    Returns ``("", None)`` when ``gih_wr`` is ``None`` or non-finite — never
    fabricates a placeholder ``"C"`` grade for unrated cards.
    """
    wr = _finite_float(gih_wr)
    if wr is None:
        return "", None
    mean_val = _finite_float(mean_wr)
    if mean_val is None:
        mean_val = DEFAULT_MEAN_WR
    std_val = _finite_float(std_wr)
    if std_val is None:
        std_val = DEFAULT_STD_WR
    z = (wr - mean_val) / std_val if std_val > 1e-6 else 0.0
    for cutoff, label in GRADE_THRESHOLDS:
        if z >= cutoff:
            return label, round(z, 3)
    return "F", round(z, 3)


def resolve_card_grade(
    gih_wr: float | None,
    *,
    explicit_grade: Any = "",
    explicit_z: float | None = None,
    mean_wr: float = DEFAULT_MEAN_WR,
    std_wr: float = DEFAULT_STD_WR,
) -> tuple[str, float | None]:
    """Resolve ``(grade, z_score)``, preferring valid hosted ``explicit_grade``."""
    norm_grade = normalize_grade(explicit_grade)
    norm_z = _finite_float(explicit_z)
    wr = _finite_float(gih_wr)

    if norm_grade:
        if norm_z is not None:
            return norm_grade, round(norm_z, 3)
        if wr is not None:
            _, computed_z = compute_grade_and_z(wr, mean_wr, std_wr)
            return norm_grade, computed_z
        return norm_grade, None

    if wr is not None:
        return compute_grade_and_z(wr, mean_wr, std_wr)

    if norm_z is not None:
        return grade_from_z(norm_z), round(norm_z, 3)

    return "", None


def _row_gih_wr(row: Mapping[str, Any], wr_keys: tuple[str, ...]) -> float | None:
    for key in wr_keys:
        if key in row:
            val = _finite_float(row.get(key))
            if val is not None:
                return val
    return None


def grade_rows(
    rows: Sequence[Mapping[str, Any]],
    *,
    wr_keys: tuple[str, ...] = ("ever_drawn_win_rate", "gih_wr"),
) -> list[tuple[str, float | None]]:
    """Compute ``(grade, z_score)`` for every row in a set, preserving valid explicit grades."""
    if not rows:
        return []
    wrs = [_row_gih_wr(row, wr_keys) if isinstance(row, Mapping) else None for row in rows]
    mean_wr, std_wr = compute_distribution(wrs)
    out: list[tuple[str, float | None]] = []
    for row, wr in zip(rows, wrs, strict=True):
        if not isinstance(row, Mapping):
            out.append(("", None))
            continue
        out.append(
            resolve_card_grade(
                wr,
                explicit_grade=row.get("grade"),
                explicit_z=row.get("z_score"),
                mean_wr=mean_wr,
                std_wr=std_wr,
            )
        )
    return out


def grade_tier_meta(grade: Any) -> GradeTierMeta:
    """Return tier bucket (``a``/``b``/``c``/``d``/``none``) and display hex colors."""
    norm = normalize_grade(grade)
    if not norm:
        return _TIER_META["none"]
    lead = norm[0]
    if lead == "A":
        return _TIER_META["a"]
    if lead == "B":
        return _TIER_META["b"]
    if lead == "C":
        return _TIER_META["c"]
    if lead in ("D", "F"):
        return _TIER_META["d"]
    return _TIER_META["none"]


def format_grade_wr(
    grade: Any,
    gih_wr: float | None,
    *,
    style: str = "full",
) -> str:
    """Format a card's letter grade and GIH win rate for UI pills or narration.

    Styles:
    - ``"full"``: ``"B+ (57.9% GIH WR)"``
    - ``"compact"``: ``"B+ · 57.9%"``
    - ``"spoken"``: ``"B+, 57.9% GIH win rate"``
    """
    norm = normalize_grade(grade)
    wr = _finite_float(gih_wr)
    pct = f"{wr * 100:.1f}%" if wr is not None else ""

    if style == "compact":
        if norm and pct:
            return f"{norm} · {pct}"
        return norm or pct

    if style == "spoken":
        if norm and pct:
            return f"{norm}, {pct} GIH win rate"
        if norm:
            return norm
        if pct:
            return f"{pct} GIH win rate"
        return ""

    # Default "full"
    if norm and pct:
        return f"{norm} ({pct} GIH WR)"
    if norm:
        return norm
    if pct:
        return f"{pct} GIH WR"
    return ""
