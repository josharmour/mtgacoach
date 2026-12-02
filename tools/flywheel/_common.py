"""Shared primitives for the MTGA Coach autonomous self-improvement flywheel.

Provides lossless bundle loading (including v2 packed snapshot expansion),
strict privacy/PII scrubbing aligned with ``tools/decision_benchmark.py`` and
``website/card_facts.py``, binomial Wilson intervals & power math, and
zero-dependency Magic: The Gathering card/state feature helpers.
"""

from __future__ import annotations

import collections
import copy
import gzip
import hashlib
import json
import math
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
DEFAULT_BUNDLES_DIR = Path("~/.arenamcp/match_bundles").expanduser()

UNKNOWN = "unknown"
STARTING_LIFE_DEFAULT = 20
STARTING_LIFE_BRAWL = 25

WUBRG_ORDER = ("W", "U", "B", "R", "G")
_COLOR_NAME_MAP = {
    "white": "W",
    "blue": "U",
    "black": "B",
    "red": "R",
    "green": "G",
    "manacolor_white": "W",
    "manacolor_blue": "U",
    "manacolor_black": "B",
    "manacolor_red": "R",
    "manacolor_green": "G",
    "1": "W",
    "2": "U",
    "3": "B",
    "4": "R",
    "5": "G",
    "w": "W",
    "u": "U",
    "b": "B",
    "r": "R",
    "g": "G",
}
_BASIC_LAND_COLOR = {
    "plains": "W",
    "island": "U",
    "swamp": "B",
    "mountain": "R",
    "forest": "G",
}

DECK_PLAYBOOK_PREFIX_RE = re.compile(r"^DECK PLAYBOOK v\d+:\s*(.*)$")
_MANA_SYMBOL_RE = re.compile(r"\{([^}]+)\}")
_ORACLE_ADD_MANA_RE = re.compile(r"add\s+((?:\{[^}]+\}(?:\s*(?:or|and|,)\s*)?)+)", re.I)

# Strictly private/PII keys stripped from every flywheel export (superset of
# tools/decision_benchmark.py::PRIVATE and website/card_facts.py::_FORBIDDEN_STUDY_PII_KEYS).
PRIVATE_KEYS = frozenset(
    {
        "match_id",
        "arena_match_id",
        "event_id",
        "install_id",
        "account_id",
        "account_ids",
        "user_id",
        "player_id",
        "player_name",
        "player_names",
        "opponent_name",
        "opponent_names",
        "display_name",
        "email",
        "username",
        "usernames",
        "screen_name",
        "license_key",
        "patreon",
        "file_path",
        "replay_path",
        "arena_id",
        "client_id",
        "api_key",
        "admin_key",
    }
)

_NORMALIZED_PRIVATE_KEYS = frozenset(k.lower().replace("_", "").replace("-", "") for k in PRIVATE_KEYS)

_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_POSIX_HOME_RE = re.compile(r"/(?:Users|home)/[^/\s\"']+")
_WIN_HOME_RE = re.compile(r"[A-Za-z]:\\Users\\[^\\\s\"']+")
_SECRET_KEY_RE = re.compile(r"\b(?:sk-[A-Za-z0-9_-]{12,}|ak_[A-Za-z0-9_-]{12,})\b")

# Card role regexes (aligned with arenamcp.mulligan_policy & opponent_tricks).
_REMOVAL_RE = re.compile(
    r"\b(?:destroy|exile)\s+(?:up to \w+\s+)?(?:another\s+|other\s+)?target\s+"
    r"(?:[\w-]+\s+)*?(?:creature|permanent|planeswalker|artifact|enchantment|nonland)\b"
    r"|\bdeals?\s+(?:\d+|x|twice x)\s+damage\s+to\s+(?:any target|target\s+(?:[\w-]+\s+)*?(?:creature|planeswalker))"
    r"|\btarget\s+creature[^.]*\bgets?\s+[-−]\d+/[-−][1-9]"
    r"|\btarget\s+player\s+sacrifices?\b"
    r"|\breturn\s+target\s+(?:[\w-]+\s+)*?(?:creature|nonland permanent)\s+to\s+its\s+owner'?s\s+hand\b"
    r"|\bfights?\s+target\b",
    re.I,
)
_SWEEPER_RE = re.compile(
    r"\b(?:destroy|exile)\s+all\s+(?:other\s+)?(?:creatures|nonland permanents|permanents|artifacts|enchantments)\b"
    r"|\bdeals?\s+(?:\d+|x)\s+damage\s+to\s+each\s+(?:other\s+)?creature\b"
    r"|\ball\s+creatures\s+get\s+[-−]\d+/[-−][1-9]"
    r"|\beach\s+player\s+sacrifices?\s+(?:all|half|two|three)\b"
    r"|\breturn\s+all\s+(?:other\s+)?(?:creatures|nonland permanents)\s+to\s+their\s+owners'?\s+hands?\b",
    re.I,
)
_COUNTERSPELL_RE = re.compile(
    r"\bcounter\s+target\s+(?:[\w-]+\s+)*?(?:spell|activated|triggered)\b",
    re.I,
)
_ENGINE_RE = re.compile(
    r"\b(?:whenever|at the beginning of)\b[^.]*\b(?:draw a card|draw two|draw cards|create a|create two|add \{|put a \+1/\+1|scry|surveil|exile the top)\b"
    r"|\b(?:search your library for a .*?land|you may play an additional land)\b",
    re.I,
)
_COMBAT_TRICK_RE = re.compile(
    r"\btarget\s+creature\s+gets?\s+\+\d+/\+\d+\b"
    r"|\bgains?\s+(?:indestructible|hexproof|first strike|double strike|deathtouch|lifelink|protection)\s+until\s+end\s+of\s+turn\b",
    re.I,
)
_KNOWN_KEYWORDS = (
    "flying",
    "menace",
    "trample",
    "first strike",
    "double strike",
    "deathtouch",
    "lifelink",
    "vigilance",
    "haste",
    "reach",
    "hexproof",
    "ward",
    "indestructible",
    "flash",
    "defender",
)
_EVASION_KEYWORDS = frozenset({"flying", "menace", "trample", "unblockable", "skulk", "shadow", "fear"})
_KEYWORD_RE = re.compile(
    r"\b(" + "|".join(re.escape(k) for k in _KNOWN_KEYWORDS) + r"|can't be blocked)\b",
    re.I,
)


def bootstrap_repo_paths() -> None:
    """Ensure repository root and ``src/`` are on ``sys.path``."""
    for candidate in (str(REPO_ROOT), str(SRC_DIR)):
        if os.path.isdir(candidate) and candidate not in sys.path:
            sys.path.insert(0, candidate)


def normalized_key(key: str) -> str:
    return str(key).lower().replace("_", "").replace("-", "")


def is_private_key(key: str) -> bool:
    return normalized_key(key) in _NORMALIZED_PRIVATE_KEYS


def iter_bundle_paths(directory: str | Path) -> list[Path]:
    """Return sorted ``*.json`` and ``*.json.gz`` paths under *directory*."""
    root_path = Path(directory).expanduser()
    if root_path.is_file():
        return [root_path]
    if not root_path.is_dir():
        return []
    paths: list[Path] = []
    for root, dirs, files in os.walk(root_path):
        dirs.sort()
        for name in sorted(files):
            if name.endswith(".json") or name.endswith(".json.gz"):
                paths.append(Path(root) / name)
    return sorted(paths)


def is_match_bundle(bundle: Any) -> bool:
    """True when *bundle* looks like an MTGA Coach match bundle (not e.g. live_context.json)."""
    return isinstance(bundle, dict) and ("coach_log" in bundle or "packet" in bundle)


def expand_snapshots_safe(bundle: dict[str, Any]) -> dict[str, Any]:
    """Expand compact v2 snapshots in-place/copy using ``arenamcp.snapshot_transport``."""
    bootstrap_repo_paths()
    try:
        from arenamcp.snapshot_transport import expand_bundle_snapshots

        return expand_bundle_snapshots(bundle)
    except Exception:
        return bundle


def load_bundle(path: str | Path, *, expand_snapshots: bool = True) -> dict[str, Any] | None:
    """Load one gzip or plain-JSON match bundle; returns None for non-bundles or corrupt files."""
    p = Path(path)
    try:
        with p.open("rb") as fh:
            magic = fh.read(2)
        opener = gzip.open if magic == b"\x1f\x8b" else open
        with opener(p, "rt", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError, EOFError):
        return None
    if not is_match_bundle(data):
        return None
    if expand_snapshots:
        try:
            data = expand_snapshots_safe(data)
        except (ValueError, TypeError, RecursionError, OverflowError):
            return None
    return data


def bundle_match_id(bundle: dict[str, Any], path: str | Path | None = None) -> str:
    """Return the raw match identifier (used internally for grouping; never exported raw)."""
    for candidate in (
        bundle.get("match_id"),
        bundle.get("arena_match_id"),
        (bundle.get("packet") or {}).get("match_id"),
        (bundle.get("final_state") or {}).get("match_id"),
    ):
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip()
    if path is not None:
        name = Path(path).name
        if name.endswith(".json.gz"):
            return name[:-8]
        if name.endswith(".json"):
            return name[:-5]
        return name
    raw = json.dumps(
        {
            "started_at": bundle.get("started_at"),
            "result": bundle.get("result"),
            "n_decisions": len((bundle.get("packet") or {}).get("decisions") or []),
        },
        sort_keys=True,
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def anonymous_match_group(match_id: str) -> str:
    """Deterministic privacy-safe SHA-256 hash of a match identifier."""
    return hashlib.sha256(str(match_id).encode("utf-8")).hexdigest()


def bundle_result(bundle: dict[str, Any]) -> str:
    """Normalized match/game outcome: ``'win'``, ``'loss'``, ``'draw'``, or ``'unknown'``."""
    raw = (
        bundle.get("result")
        or (bundle.get("packet") or {}).get("result")
        or (bundle.get("final_state") or {}).get("last_game_result")
    )
    val = str(raw or "").strip().lower()
    if val in {"win", "victory", "won"}:
        return "win"
    if val in {"loss", "defeat", "lost"}:
        return "loss"
    if val in {"draw", "tie"}:
        return "draw"
    return UNKNOWN


def bundle_day(bundle: dict[str, Any]) -> str:
    """UTC calendar date ``YYYY-MM-DD`` of bundle creation/start."""
    for key in ("started_at", "created_at"):
        val = bundle.get(key)
        if isinstance(val, (int, float)) and val > 0:
            return datetime.fromtimestamp(float(val), tz=timezone.utc).strftime("%Y-%m-%d")
        if isinstance(val, str) and len(val) >= 10:
            return val[:10]
    return ""


def bundle_format(bundle: dict[str, Any]) -> str:
    """Format name from ``final_state`` or the earliest decision snapshot."""
    fs = bundle.get("final_state") or {}
    fmt = fs.get("format_name") or fs.get("format")
    if isinstance(fmt, str) and fmt.strip():
        return fmt.strip()
    for dec in (bundle.get("packet") or {}).get("decisions") or []:
        st = (dec.get("state_snapshot") or {}).get("state")
        if isinstance(st, dict):
            fmt = st.get("format_name") or st.get("event_id")
            if isinstance(fmt, str) and fmt.strip():
                return fmt.strip()
    return UNKNOWN


def starting_life_for(format_name: str | None) -> int:
    if "brawl" in str(format_name or "").lower():
        return STARTING_LIFE_BRAWL
    return STARTING_LIFE_DEFAULT


def archetype_label(bundle: dict[str, Any]) -> str:
    """Human-readable deck archetype label from playbook header or deck name."""
    strategy = str(((bundle.get("packet") or {}).get("deck_strategy")) or "")
    for line in strategy.splitlines():
        line = line.strip()
        if not line:
            continue
        m = DECK_PLAYBOOK_PREFIX_RE.match(line)
        text = m.group(1) if m else line
        label = text.split(":")[0].strip()
        if label:
            return label
    for key in ("deck_name", "archetype"):
        val = bundle.get(key) or (bundle.get("packet") or {}).get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return UNKNOWN


def compute_deck_identity(bundle: dict[str, Any]) -> tuple[str, str]:
    """Return ``(deck_identity_sha256, deck_name)`` aligned with ``arenamcp.deck_strategy.deck_identity``."""
    deck_name = archetype_label(bundle)
    fmt = bundle_format(bundle)

    # Prefer the exact canonical deck_identity(state) when deck_cards are present.
    candidate_states: list[dict[str, Any]] = []
    fs = bundle.get("final_state")
    if isinstance(fs, dict):
        candidate_states.append(fs)
    for dec in (bundle.get("packet") or {}).get("decisions") or []:
        st = (dec.get("state_snapshot") or {}).get("state")
        if isinstance(st, dict) and st.get("deck_cards"):
            candidate_states.append(st)
            break

    bootstrap_repo_paths()
    for st in candidate_states:
        deck_cards = st.get("deck_cards")
        if isinstance(deck_cards, list) and any(isinstance(g, int) and g > 4 for g in deck_cards):
            try:
                from arenamcp.deck_strategy import deck_identity

                ident = deck_identity(st)
                if ident:
                    return ident, deck_name
            except Exception:
                counts = sorted(
                    collections.Counter(g for g in deck_cards if isinstance(g, int) and g > 4).items()
                )
                cmd_ids = sorted(
                    int(g) for g in (st.get("commander_grp_ids") or []) if isinstance(g, int) and g > 0
                )
                ident = hashlib.sha256(json.dumps([2, counts, cmd_ids]).encode("utf-8")).hexdigest()
                return ident, deck_name

    # Fallback hash over (format, deck_name) when deck_cards aren't recorded.
    fallback_key = f"{fmt.lower()}|{deck_name.lower()}"
    return hashlib.sha256(fallback_key.encode("utf-8")).hexdigest(), deck_name


# ---------------------------------------------------------------------------
# Privacy / PII redaction
# ---------------------------------------------------------------------------


def discover_pii_identities(bundle: dict[str, Any]) -> set[str]:
    """Collect customer/player identity strings from *bundle* for redaction."""
    found: set[str] = set()
    bootstrap_repo_paths()
    try:
        from tools.decision_benchmark import discover_identities

        found.update(str(x) for x in discover_identities(bundle) if x)
    except Exception:
        pass

    def _walk(node: Any, *, in_players: bool = False) -> None:
        if isinstance(node, dict):
            for k, v in node.items():
                nk = normalized_key(k)
                sensitive = is_private_key(k) or (in_players and nk in {"name", "id"})
                if sensitive:
                    # Skip v1 producer role labels ("you", "opponent") and public format aliases.
                    if k == "opponent_name" and v in {"you", "opponent"}:
                        continue
                    if k == "player_names" and isinstance(v, dict) and set(v.values()) <= {"you", "opponent"}:
                        continue
                    if k == "event_id" and isinstance(v, str) and v == node.get("format_name"):
                        continue
                    _collect_scalars(v, found)
                else:
                    _walk(v, in_players=(nk == "players"))
        elif isinstance(node, list):
            for item in node:
                _walk(item, in_players=in_players)

    _walk(bundle)
    # Never treat single characters or generic role words as redactable identities.
    return {
        s
        for s in found
        if len(s) >= 3 and s.lower() not in {"you", "opponent", "win", "loss", "draw", "unknown", "none"}
    }


def _collect_scalars(node: Any, out: set[str]) -> None:
    if isinstance(node, str):
        if node.strip():
            out.add(node.strip())
    elif isinstance(node, (int, float)) and not isinstance(node, bool):
        s = str(node)
        if len(s) >= 5:
            out.add(s)
    elif isinstance(node, dict):
        for v in node.values():
            _collect_scalars(v, out)
    elif isinstance(node, list):
        for v in node:
            _collect_scalars(v, out)


def scrub_text(text: str, identities: set[str] | tuple[str, ...] = ()) -> str:
    """Redact emails, user home paths, API keys, and discovered identity strings from *text*."""
    out = _EMAIL_RE.sub("[redacted_email]", text)
    out = _POSIX_HOME_RE.sub("/[redacted_home]", out)
    out = _WIN_HOME_RE.sub(r"C:\\Users\\[redacted]", out)
    out = _SECRET_KEY_RE.sub("[redacted_key]", out)
    for ident in sorted((i for i in identities if i), key=len, reverse=True):
        out = re.sub(re.escape(ident), "[redacted]", out, flags=re.IGNORECASE)
    return out


def scrub_pii(value: Any, identities: set[str] | tuple[str, ...] = (), *, in_players: bool = False) -> Any:
    """Recursively strip private/PII keys and redact sensitive strings."""
    if isinstance(value, dict):
        cleaned: dict[str, Any] = {}
        for k, v in value.items():
            nk = normalized_key(k)
            if is_private_key(k) or (in_players and nk in {"name", "id"}):
                continue
            cleaned[k] = scrub_pii(v, identities, in_players=(nk == "players"))
        return cleaned
    if isinstance(value, list):
        return [scrub_pii(item, identities, in_players=in_players) for item in value]
    if isinstance(value, str):
        return scrub_text(value, identities)
    return copy.deepcopy(value)


def assert_no_pii(node: Any, *, path: str = "$") -> None:
    """Raise ``ValueError`` if any forbidden private key or unredacted email/path/key remains."""
    if isinstance(node, dict):
        for k, v in node.items():
            if is_private_key(str(k)):
                raise ValueError(f"forbidden PII key {k!r} at {path}")
            assert_no_pii(v, path=f"{path}.{k}")
    elif isinstance(node, list):
        for idx, item in enumerate(node):
            assert_no_pii(item, path=f"{path}[{idx}]")
    elif isinstance(node, str):
        if _EMAIL_RE.search(node):
            raise ValueError(f"unredacted email at {path}")
        if _POSIX_HOME_RE.search(node) or _WIN_HOME_RE.search(node):
            raise ValueError(f"unredacted home path at {path}")
        if _SECRET_KEY_RE.search(node):
            raise ValueError(f"unredacted secret key at {path}")


# ---------------------------------------------------------------------------
# Statistical helpers (stdlib only)
# ---------------------------------------------------------------------------


def wilson_interval(
    wins: int,
    total: int,
    *,
    z: float = 1.959963984540054,
) -> tuple[float, float]:
    """Two-sided Wilson 95% confidence interval for a binomial proportion."""
    if total <= 0:
        return 0.0, 0.0
    n = int(total)
    w = max(0, min(int(wins), n))
    p = w / n
    z2 = z * z
    denom = 1.0 + z2 / n
    center = (p + z2 / (2.0 * n)) / denom
    half = (z * math.sqrt((p * (1.0 - p) + z2 / (4.0 * n)) / n)) / denom
    return max(0.0, center - half), min(1.0, center + half)


def normal_cdf(x: float) -> float:
    return 0.5 * math.erfc(-x / math.sqrt(2.0))


def inverse_normal_cdf(p: float) -> float:
    """Acklam's rational approximation for the standard normal quantile (accurate to ~1e-9)."""
    if p <= 0.0:
        return -math.inf
    if p >= 1.0:
        return math.inf
    if p == 0.5:
        return 0.0
    a = (
        -3.969683028665376e01,
        2.209460984245205e02,
        -2.759285104469687e02,
        1.383577518672690e02,
        -3.066479806614716e01,
        2.506628277459239e00,
    )
    b = (
        -5.447609879822406e01,
        1.615858368580409e02,
        -1.556989798598866e02,
        6.680131188771972e01,
        -1.328068155288572e01,
    )
    c = (
        -7.784894002430293e-03,
        -3.223964580411365e-01,
        -2.400758277161838e00,
        -2.549732539343734e00,
        4.374664141464968e00,
        2.938163982698783e00,
    )
    d = (
        7.784695709041462e-03,
        3.224671290700398e-01,
        2.445134137142996e00,
        3.754408661907416e00,
    )
    p_low = 0.02425
    p_high = 1.0 - p_low
    if p < p_low:
        q = math.sqrt(-2.0 * math.log(p))
        return (((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / (
            (((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1.0
        )
    if p <= p_high:
        q = p - 0.5
        r = q * q
        return (
            (((((a[0] * r + a[1]) * r + a[2]) * r + a[3]) * r + a[4]) * r + a[5])
            * q
            / (((((b[0] * r + b[1]) * r + b[2]) * r + b[3]) * r + b[4]) * r + 1.0)
        )
    q = math.sqrt(-2.0 * math.log(1.0 - p))
    return -(((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / (
        (((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1.0
    )


def two_proportion_z_test(w1: int, n1: int, w2: int, n2: int) -> tuple[float, float]:
    """Two-sided pooled Z-test for H0: p1 == p2. Returns ``(z_stat, p_value)``."""
    if n1 <= 0 or n2 <= 0:
        return 0.0, 1.0
    p1 = w1 / n1
    p2 = w2 / n2
    pooled = (w1 + w2) / (n1 + n2)
    se = math.sqrt(max(0.0, pooled * (1.0 - pooled) * (1.0 / n1 + 1.0 / n2)))
    if se <= 1e-12:
        return 0.0, 1.0
    z = (p1 - p2) / se
    p_val = math.erfc(abs(z) / math.sqrt(2.0))
    return z, min(1.0, max(0.0, p_val))


def required_sample_size_per_arm(
    p0: float,
    p1: float,
    *,
    alpha: float = 0.05,
    power: float = 0.80,
) -> int:
    """Estimated samples per arm to detect difference ``|p1 - p0|`` at ``(alpha, power)``."""
    diff = abs(p1 - p0)
    if diff < 1e-6:
        return 10_000_000
    z_alpha = inverse_normal_cdf(1.0 - alpha / 2.0)
    z_beta = inverse_normal_cdf(power)
    p_bar = 0.5 * (p0 + p1)
    num = (
        z_alpha * math.sqrt(2.0 * p_bar * (1.0 - p_bar))
        + z_beta * math.sqrt(p0 * (1.0 - p0) + p1 * (1.0 - p1))
    ) ** 2
    return max(1, int(math.ceil(num / (diff * diff))))


def achieved_power(
    p0: float,
    p1: float,
    n0: int,
    n1: int,
    *,
    alpha: float = 0.05,
) -> float:
    """Approximate two-sided statistical power for observed arm sizes ``(n0, n1)``."""
    if n0 <= 0 or n1 <= 0:
        return 0.0
    diff = abs(p1 - p0)
    if diff < 1e-9:
        return alpha
    se = math.sqrt(max(1e-12, p0 * (1.0 - p0) / n0 + p1 * (1.0 - p1) / n1))
    z_crit = inverse_normal_cdf(1.0 - alpha / 2.0)
    ncp = diff / se
    return min(1.0, max(0.0, (1.0 - normal_cdf(z_crit - ncp)) + normal_cdf(-z_crit - ncp)))


# ---------------------------------------------------------------------------
# MTG card & game-state parsing helpers
# ---------------------------------------------------------------------------


def parse_mana_cost(mana_cost: str | None) -> tuple[float, set[str], dict[str, int]]:
    """Parse ``'{2}{W}{U}'`` or Arena ``'{o2}{oG}'`` into ``(cmc, colors, pips)``."""
    if not mana_cost or not isinstance(mana_cost, str):
        return 0.0, set(), {}
    cmc = 0.0
    colors: set[str] = set()
    pips: dict[str, int] = {}
    for sym in _MANA_SYMBOL_RE.findall(mana_cost):
        token = sym.strip().upper()
        if token.startswith("O") and len(token) >= 2 and token[1:] not in {"R"}:
            # Arena oracle notation uses {oG}, {o2}, {oT}
            token = token[1:]
        if not token or token in {"X", "Y", "Z", "T", "Q", "E", "S"}:
            continue
        if token.isdigit():
            cmc += float(int(token))
            continue
        if "/" in token:
            parts = token.split("/")
            part_cmc = 1.0
            for part in parts:
                if part.isdigit():
                    part_cmc = max(part_cmc, float(int(part)))
                elif part in WUBRG_ORDER:
                    colors.add(part)
                    pips[part] = pips.get(part, 0) + 1
            cmc += part_cmc
            continue
        if token in WUBRG_ORDER:
            cmc += 1.0
            colors.add(token)
            pips[token] = pips.get(token, 0) + 1
        elif token == "C":
            cmc += 1.0
    return cmc, colors, pips


def _card_type_tokens(card: dict[str, Any]) -> set[str]:
    tokens: set[str] = set()
    for t in card.get("card_types") or ():
        s = str(t).lower().removeprefix("cardtype_")
        tokens.add(s)
    type_line = str(card.get("type_line") or "").lower()
    head = type_line.split("—")[0].split("-")[0]
    for word in re.findall(r"[a-z]+", head):
        tokens.add(word)
    return tokens


def card_is_land(card: dict[str, Any]) -> bool:
    return "land" in _card_type_tokens(card)


def card_is_creature(card: dict[str, Any]) -> bool:
    return "creature" in _card_type_tokens(card)


def card_is_planeswalker(card: dict[str, Any]) -> bool:
    return "planeswalker" in _card_type_tokens(card)


def card_is_instant(card: dict[str, Any]) -> bool:
    return "instant" in _card_type_tokens(card)


def card_is_sorcery(card: dict[str, Any]) -> bool:
    return "sorcery" in _card_type_tokens(card)


def card_is_artifact(card: dict[str, Any]) -> bool:
    return "artifact" in _card_type_tokens(card)


def card_is_enchantment(card: dict[str, Any]) -> bool:
    return "enchantment" in _card_type_tokens(card)


def card_is_legendary(card: dict[str, Any]) -> bool:
    if any("legendary" in str(st).lower() for st in (card.get("super_types") or ())):
        return True
    return "legendary" in _card_type_tokens(card)


def card_mana_value(card: dict[str, Any]) -> float:
    cmc = card.get("cmc")
    if isinstance(cmc, (int, float)) and not isinstance(cmc, bool) and cmc >= 0:
        return float(cmc)
    parsed_cmc, _, _ = parse_mana_cost(card.get("mana_cost"))
    return parsed_cmc


def card_colors(card: dict[str, Any]) -> tuple[str, ...]:
    """Return canonical WUBRG colors associated with *card* (cost, colors field, or land production)."""
    found: set[str] = set()
    for field in ("colors", "color_production"):
        for item in card.get(field) or ():
            mapped = _COLOR_NAME_MAP.get(str(item).strip().lower())
            if mapped:
                found.add(mapped)
    _, cost_colors, _ = parse_mana_cost(card.get("mana_cost"))
    found.update(cost_colors)
    if not found and card_is_land(card):
        subtypes = [str(s).lower() for s in (card.get("subtypes") or ())]
        type_line = str(card.get("type_line") or "").lower()
        for basic, col in _BASIC_LAND_COLOR.items():
            if basic in subtypes or basic in type_line:
                found.add(col)
        oracle = str(card.get("oracle_text") or "")
        for match in _ORACLE_ADD_MANA_RE.findall(oracle):
            _, add_colors, _ = parse_mana_cost(match)
            found.update(add_colors)
    return tuple(c for c in WUBRG_ORDER if c in found)


def canonical_color_pair(colors: set[str] | tuple[str, ...] | list[str]) -> str:
    """Format a set of colors in WUBRG order (e.g. ``'WU'``, ``'BRG'``, or ``'C'``)."""
    ordered = "".join(c for c in WUBRG_ORDER if c in colors)
    return ordered or "C"


def is_mulligan_away(chosen_options: list[Any] | tuple[Any, ...]) -> bool:
    """True only when *chosen_options* represents mulliganing away (NOT ``'mull:keep'``)."""
    if not chosen_options:
        return False
    tokens = [str(c).strip().lower() for c in chosen_options]
    if any("keep" in t or "accept" in t for t in tokens):
        return False
    return any(
        t in {"mull", "mulligan", "mull:mull", "actiontype_mulliganmull"}
        or t.endswith(":mull")
        or t.endswith("_mull")
        or "mulligan" in t
        for t in tokens
    )


def infer_deck_colors_from_cards(cards: list[dict[str, Any]]) -> set[str]:
    """Infer true deck colors from revealed cards without letting rainbow lands force WUBRG.

    Uses all colored nonland spells plus 1-to-3-color lands (basics, duals, triomes).
    Only falls back to 4-5-color any-color lands (Starting Town, Cavern of Souls,
    Command Tower, Everywhere) if no more specific color signal was revealed.
    """
    specific: set[str] = set()
    rainbow_fallback: set[str] = set()
    for card in cards:
        if not isinstance(card, dict):
            continue
        cols = card_colors(card)
        if not cols:
            continue
        if card_is_land(card):
            if len(cols) <= 3:
                specific.update(cols)
            else:
                rainbow_fallback.update(cols)
        else:
            specific.update(cols)
    return specific if specific else rainbow_fallback


def card_keywords(card: dict[str, Any]) -> set[str]:
    kws: set[str] = set()
    for kw in card.get("keywords") or ():
        s = str(kw).strip().lower().removeprefix("keyword_")
        if s:
            kws.add(s)
    oracle = str(card.get("oracle_text") or "")
    for m in _KEYWORD_RE.findall(oracle):
        norm = m.lower()
        kws.add("unblockable" if norm == "can't be blocked" else norm)
    return kws


def card_has_evasion(card: dict[str, Any]) -> bool:
    return bool(card_keywords(card) & _EVASION_KEYWORDS)


def card_is_removal(card: dict[str, Any]) -> bool:
    if card_is_land(card):
        return False
    return bool(_REMOVAL_RE.search(str(card.get("oracle_text") or "")))


def card_is_sweeper(card: dict[str, Any]) -> bool:
    if card_is_land(card):
        return False
    return bool(_SWEEPER_RE.search(str(card.get("oracle_text") or "")))


def card_is_counterspell(card: dict[str, Any]) -> bool:
    if card_is_land(card):
        return False
    return bool(_COUNTERSPELL_RE.search(str(card.get("oracle_text") or "")))


def card_is_combat_trick(card: dict[str, Any]) -> bool:
    if not (card_is_instant(card) or "flash" in card_keywords(card)):
        return False
    return bool(_COMBAT_TRICK_RE.search(str(card.get("oracle_text") or "")))


def card_is_engine(card: dict[str, Any]) -> bool:
    if card_is_land(card):
        return False
    if card_is_planeswalker(card):
        return True
    return bool(_ENGINE_RE.search(str(card.get("oracle_text") or "")))


def extract_seats(state: dict[str, Any]) -> tuple[int | None, int | None]:
    """Extract ``(local_seat_id, opponent_seat_id)`` from a snapshot or final_state dict."""
    local = state.get("local_seat_id")
    opp = state.get("opponent_seat_id")
    players = state.get("players") or []
    if local is None or opp is None:
        for p in players:
            if not isinstance(p, dict):
                continue
            sid = p.get("seat_id")
            if sid is None:
                continue
            if p.get("is_local") is True and local is None:
                local = sid
            elif p.get("is_local") is False and opp is None:
                opp = sid
    if local is not None and opp is None:
        for p in players:
            if isinstance(p, dict) and p.get("seat_id") not in (None, local):
                opp = p.get("seat_id")
                break
    return (int(local) if isinstance(local, int) else None), (int(opp) if isinstance(opp, int) else None)


def extract_life_totals(state: dict[str, Any]) -> tuple[float, float]:
    """Return ``(hero_life, opp_life)`` from *state*, falling back to starting life."""
    local, opp = extract_seats(state)
    default_life = float(starting_life_for(state.get("format_name")))
    hero_life = default_life
    opp_life = default_life
    for p in state.get("players") or []:
        if not isinstance(p, dict):
            continue
        sid = p.get("seat_id")
        lt = p.get("life_total")
        if not isinstance(lt, (int, float)) or isinstance(lt, bool):
            continue
        if local is not None and sid == local:
            hero_life = float(lt)
        elif opp is not None and sid == opp:
            opp_life = float(lt)
        elif local is None and p.get("is_local") is True:
            hero_life = float(lt)
        elif opp is None and p.get("is_local") is False:
            opp_life = float(lt)
    return hero_life, opp_life


def extract_turn_number(state: dict[str, Any]) -> int:
    """Return current turn number from snapshot ``state.turn`` or ``final_state.turn_info``."""
    turn_obj = state.get("turn") or state.get("turn_info") or {}
    if isinstance(turn_obj, dict):
        tn = turn_obj.get("turn_number")
        if isinstance(tn, int) and not isinstance(tn, bool):
            return tn
    tn = state.get("turn_number")
    if isinstance(tn, int) and not isinstance(tn, bool):
        return tn
    return 0


def infer_play_or_draw(decisions: list[dict[str, Any]]) -> str:
    """Infer ``'play'``, ``'draw'``, or ``'unknown'`` from a game's decision snapshots."""
    for dec in decisions:
        st = (dec.get("state_snapshot") or {}).get("state")
        if not isinstance(st, dict):
            continue
        local, _ = extract_seats(st)
        if local is None:
            continue
        turn_obj = st.get("turn") or {}
        if not isinstance(turn_obj, dict):
            continue
        tn = turn_obj.get("turn_number")
        ap = turn_obj.get("active_player")
        if not isinstance(tn, int) or not isinstance(ap, int) or ap <= 0:
            continue
        if tn in (0, 1):
            return "play" if ap == local else "draw"
        if tn == 2:
            return "draw" if ap == local else "play"
    return UNKNOWN


def snapshot_state(snapshot_or_state: dict[str, Any]) -> dict[str, Any]:
    """Unwrap ``{'version': 1, 'state': {...}}`` or return a raw state dict as-is."""
    if not isinstance(snapshot_or_state, dict):
        return {}
    inner = snapshot_or_state.get("state")
    if isinstance(inner, dict):
        return inner
    return snapshot_or_state


def count_untapped_mana(cards: list[dict[str, Any]], seat_id: int | None) -> tuple[int, set[str]]:
    """Count untapped lands + mana rocks/dorks for *seat_id* and their available colors."""
    total = 0
    colors: set[str] = set()
    for c in cards:
        if not isinstance(c, dict):
            continue
        if seat_id is not None and c.get("controller_seat_id") != seat_id:
            continue
        if c.get("is_tapped"):
            continue
        is_land = card_is_land(c)
        produces = bool(c.get("color_production")) or bool(
            _ORACLE_ADD_MANA_RE.search(str(c.get("oracle_text") or ""))
        )
        if is_land or produces and (not card_is_creature(c) or not c.get("summoning_sickness")):
            total += 1
            colors.update(card_colors(c))
    return total, colors
