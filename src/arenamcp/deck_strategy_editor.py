"""Plain-English deck strategy directive schema, Oracle-checked compiler, and single-file helpers."""

from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from typing import Any

from arenamcp.opponent_model import OpponentModel

logger = logging.getLogger(__name__)

DIRECTIVE_KINDS: frozenset[str] = frozenset(
    {"combo", "sequence", "mulligan", "combat", "tutor", "commander", "matchup", "general"}
)
VALID_ZONES: frozenset[str] = frozenset(
    {"hand", "battlefield", "graveyard", "exile", "command", "library", "stack"}
)
SOFT_DIRECTIVE_CAP = 8
MAX_DIRECTIVES = 50
_STABLE_KINDS: frozenset[str] = frozenset({"general", "mulligan", "commander"})

BLANK_STRATEGY_TEMPLATE_EN = """# Deck Strategy Template (MTGA Coach)
## Win Condition & Combos
- Primary kill line or combo pieces, mana needed, and exact trigger order.

## Mulligan & Bottoming
- What an opening hand must do by turn 3-4, when to mulligan, and what to bottom.

## Sequencing & Mana
- Land-drop priority, tap order (e.g. mana dorks vs lands), and key casting order.

## Matchup Pivots
- Against counterspells: which threats to resolve first or hold up.
- Against sweepers: how many threats to commit and what to hold in reserve.

## Hate Pieces & Recovery
- Key opposing hate cards to answer first and how to rebuild after disruption.
"""

BLANK_STRATEGY_TEMPLATE_JP = """# デッキ戦術テンプレート (MTGA Coach)
## 勝ち筋・コンボ
- 主なリーサル手順・必要マナ・誘発や詠唱の順番。

## マリガン・ボトム基準
- キープに必要な条件（何ターン目に何をするか）、マリガン基準、ボトム優先度。

## 展開順・マナ運用
- 土地の置き順、マナ生物と土地のタップ順、唱える順番のルール。

## マッチアップ別の立ち回り
- 打ち消し対策：先に通すカードや構え方。
- 全除去対策：盤面に並べる数や手札に温存するフィニッシャー。

## 妨害・対策カードへの対処
- 優先して対処すべき置物・対策カードと、ハンデス・除去後の立て直し方。
"""


def blank_strategy_template(lang: str = "en") -> str:
    """Return a clean blank strategy template in English (``'en'``) or Japanese (``'ja'``/``'jp'``)."""
    low = str(lang or "en").strip().lower()
    if low.startswith(("ja", "jp")):
        return BLANK_STRATEGY_TEMPLATE_JP
    return BLANK_STRATEGY_TEMPLATE_EN


_MATCHUP_SCOPE_PATTERNS: tuple[tuple[str, str, re.Pattern[str]], ...] = (
    (
        "sweepers",
        "Mass Removal / Sweepers",
        re.compile(
            r"\b(?:board\s*wipes?|mass\s*removal|mass\s*bounce|sweepers?|wraths?)\b"
            r"|全除去|全体除去|(?<![ァ-ヴー])ラスゴ(?![ァ-ヴー])|スイーパー",
            re.I,
        ),
    ),
    (
        "counterspells",
        "Counterspells / Permission",
        re.compile(
            r"\b(?:counterspells?|counter\s*magic|countermagic|permission)\b"
            r"|打ち消し|打消|パーミッション|カウンター対策",
            re.I,
        ),
    ),
    (
        "spot_removal",
        "Heavy Spot Removal",
        re.compile(
            r"\b(?:spot\s*removal|targeted\s*removal|single[- ]target\s*removal|kill\s*spells?|heavy\s*removal|removal[- ]heavy)\b"
            r"|単体除去|除去対策|除去多め",
            re.I,
        ),
    ),
    (
        "aggro_burn",
        "Aggro / Burn",
        re.compile(
            r"\b(?:aggro|burn|mono[- ]red|red\s*deck|prowess)\b"
            r"|アグロ|バーン|赤単|ボロスアグロ",
            re.I,
        ),
    ),
    (
        "wide_board",
        "Wide Board / Tokens",
        re.compile(
            r"\b(?:wide\s*boards?|go[- ]wide|token\s*swarm|token\s*decks?)\b"
            r"|横並び|トークンデッキ",
            re.I,
        ),
    ),
    (
        "tall_voltron",
        "Tall / Voltron Threats",
        re.compile(
            r"\b(?:voltron|boggles|bogles|aura\s*decks?|equipment\s*decks?)\b"
            r"|オーラデッキ|装備品デッキ",
            re.I,
        ),
    ),
    (
        "tempo_fliers",
        "Tempo / Evasive Disruption",
        re.compile(r"\b(?:tempo\s*decks?|evasive\s*tempo)\b|テンポデッキ", re.I),
    ),
    (
        "flyers",
        "Flyers / Evasion",
        re.compile(r"\b(?:flyers?|fliers)\b|飛行デッキ|フライヤー", re.I),
    ),
    (
        "midrange_value",
        "Midrange / Value Attrition",
        re.compile(r"\b(?:midrange|attrition\s*decks?)\b|ミッドレンジ", re.I),
    ),
    (
        "ramp_big_mana",
        "Ramp / Big Mana",
        re.compile(
            r"\b(?:ramp|big\s*mana|domain\s*ramp|landfall)\b|(?<![ァ-ヴー])ランプ(?![ァ-ヴー])|ビッグマナ",
            re.I,
        ),
    ),
    (
        "fast_combo",
        "Fast Combo",
        re.compile(r"\b(?:fast\s*combo|combo\s*decks?|storm\s*decks?)\b|ストーム|高速コンボ", re.I),
    ),
    (
        "discard_hand_attack",
        "Discard / Hand Attack",
        re.compile(
            r"\b(?:hand\s*attack|hand\s*disruption|discard\s*decks?|thoughtseize)\b"
            r"|ハンデス|手札破壊|思考囲い",
            re.I,
        ),
    ),
    (
        "stax_prison_tax",
        "Stax / Prison / Tax",
        re.compile(
            r"\b(?:stax|prison|tax\s*effects?|hate\s*pieces?|rule\s+of\s+law|high\s+noon|damping\s+sphere|torpor\s+orb|grafdigger'?s\s+cage)\b"
            r"|スタックス|ロック対策|真昼の決闘|減衰球|倦怠の宝珠|墓掘りの檻|法の定め",
            re.I,
        ),
    ),
    (
        "graveyard",
        "Graveyard / Recursion",
        re.compile(
            r"\b(?:graveyard\s*(?:decks?|strategies?|recursion)|reanimator|dredge|delirium)\b"
            r"|リアニメイト|墓地利用|墓地デッキ",
            re.I,
        ),
    ),
    (
        "planeswalkers",
        "Planeswalkers / Superfriends",
        re.compile(r"\b(?:superfriends|planeswalker\s*decks?)\b|プレインズウォーカー", re.I),
    ),
    (
        "artifacts_enchantments",
        "Artifacts & Enchantments",
        re.compile(
            r"\b(?:artifact\s*decks?|enchantment\s*decks?|enchantress|affinity)\b"
            r"|親和|アーティファクトデッキ|エンチャントレス",
            re.I,
        ),
    ),
    (
        "lifegain_drain",
        "Lifegain / Drain",
        re.compile(r"\b(?:lifegain|life\s*gain|drain\s*decks?|soul\s*sisters)\b|ライフゲイン", re.I),
    ),
    (
        "mill_alternate_win",
        "Mill / Alternate Win",
        re.compile(r"\b(?:mill\s*decks?|alternate\s*win)\b|ライブラリーアウト|LOデッキ", re.I),
    ),
    (
        "commander_centric",
        "Commander-Centric",
        re.compile(r"\b(?:commander[- ]centric)\b|統率者依存", re.I),
    ),
)
MATCHUP_TAGS = {
    config["pilot_tag"]: name.removeprefix("Standard ")
    for name, config in OpponentModel.ARCHETYPE_SIGNATURES.items()
    if "pilot_tag" in config
}
MATCHUP_TAGS.update({key: label for key, label, _ in _MATCHUP_SCOPE_PATTERNS})
_VS_PHRASE_RE = re.compile(r"\b(?:against|versus|vs\.?)\s+([^,.;:!?\n：:]{2,64})", re.I)
_VS_JP_RE = re.compile(r"(?:^|[\s・\-])対(?!戦|象|策|応|処|峙)\s*([^\s、。，,:：!！?？\n]{2,32})")


def with_matchup_tags(directive: dict[str, Any], tags: list[str]) -> dict[str, Any]:
    """Replace inferred scope without rewriting the rule, its decision window or its guards."""
    if (
        not isinstance(tags, list)
        or len(tags) > 4
        or any(not isinstance(key, str) or key not in MATCHUP_TAGS for key in tags)
    ):
        raise ValueError("Choose up to four listed matchup tags.")
    updated = dict(directive, updated_at=time.time())
    updated.pop("opponent_style", None)
    updated.pop("opponent_classes", None)
    if tags:
        keys = [key for key in MATCHUP_TAGS if key in tags]
        updated["opponent_classes"] = keys
        label = ", ".join(MATCHUP_TAGS[key] for key in keys)
        if len(label) > 80:
            label = ", ".join(MATCHUP_TAGS[key].split(" / ")[0] for key in keys)
        updated["opponent_style"] = label
    elif updated.get("kind") == "matchup":
        updated["kind"] = "general"
    return updated


def infer_matchup_scope(user_text: str) -> tuple[str, list[str]]:
    """Infer ``(opponent_style, opponent_classes)`` from a plain-English or Japanese strategy note."""
    text = " ".join(str(user_text or "").split()).strip()
    if not text:
        return "", []
    matched_classes: list[str] = []
    matched_labels: list[str] = []
    for cls_key, label, pattern in _MATCHUP_SCOPE_PATTERNS:
        if pattern.search(text):
            matched_classes.append(cls_key)
            matched_labels.append(label)
    vs_match = _VS_PHRASE_RE.search(text)
    if vs_match:
        phrase = vs_match.group(1).strip(" -:()[]")
        if phrase:
            return phrase[:80], matched_classes[:4]
    jp_match = _VS_JP_RE.search(text)
    if jp_match:
        phrase = jp_match.group(1).strip(" -:()[]")
        if phrase:
            return phrase[:80], matched_classes[:4]
    if matched_labels:
        return matched_labels[0][:80], matched_classes[:4]
    return "", []


def compute_strategy_rev(user_directives: Any) -> str:
    """Return a deterministic 12-char revision hash for enabled user directives."""
    if not isinstance(user_directives, list):
        return ""
    enabled = []
    for d in user_directives:
        if (
            not isinstance(d, dict)
            or d.get("enabled", True) is False
            or not str(d.get("rule_text") or "").strip()
        ):
            continue
        row = {
            "id": str(d.get("id") or ""),
            "kind": str(d.get("kind") or "general"),
            "rule_text": str(d.get("rule_text") or "").strip(),
            "cards": sorted(int(c) for c in (d.get("cards") or ()) if isinstance(c, int)),
            "decision_kinds": sorted(str(k) for k in (d.get("decision_kinds") or ())),
            "guard_overrides": d.get("guard_overrides") or {},
        }
        opp_style = str(d.get("opponent_style") or "").strip()
        opp_classes = sorted(str(c) for c in (d.get("opponent_classes") or ()) if str(c).strip())
        if opp_style:
            row["opponent_style"] = opp_style
        if opp_classes:
            row["opponent_classes"] = opp_classes
        enabled.append(row)
    if not enabled:
        return ""
    enabled.sort(key=lambda item: (item["id"], item["rule_text"]))
    raw = json.dumps(enabled, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:12]


def _slug_id(title: str, existing_ids: set[str]) -> str:
    base = re.sub(r"[^a-z0-9]+", "_", str(title or "").lower()).strip("_")[:36] or "note"
    candidate = f"user_{base}"
    if candidate not in existing_ids:
        return candidate
    idx = 2
    while f"{candidate}_{idx}" in existing_ids:
        idx += 1
    return f"{candidate}_{idx}"


def _catalog_by_gid(catalog: Any) -> dict[int, dict[str, Any]]:
    out: dict[int, dict[str, Any]] = {}
    if not isinstance(catalog, dict):
        return out
    for raw_gid, card in catalog.items():
        try:
            gid = int(raw_gid)
        except (TypeError, ValueError):
            continue
        if isinstance(card, dict) and gid > 0:
            out[gid] = card
    return out


def _normalize_synergy(raw_syn: Any, cat: dict[int, dict[str, Any]]) -> dict[str, Any] | None:
    if not isinstance(raw_syn, dict):
        return None
    pieces_raw = raw_syn.get("pieces")
    if not isinstance(pieces_raw, list):
        return None
    pieces: list[dict[str, Any]] = []
    seen_cards: set[int] = set()
    for p in pieces_raw:
        if not isinstance(p, dict):
            continue
        try:
            gid = int(p.get("card") or 0)
        except (TypeError, ValueError):
            continue
        if gid <= 0 or gid not in cat or gid in seen_cards:
            continue
        zone = str(p.get("zone") or "battlefield").strip().lower()
        if zone not in VALID_ZONES:
            zone = "battlefield"
        seen_cards.add(gid)
        pieces.append({"card": gid, "zone": zone})
    if len(pieces) < 2:
        return None
    raw_mana = raw_syn.get("mana")
    mana: dict[str, int] = {"generic": 0}
    if isinstance(raw_mana, dict):
        for k, v in raw_mana.items():
            key = str(k).strip()
            if key == "generic" or key in ("W", "U", "B", "R", "G", "C"):
                try:
                    amt = max(0, int(v or 0))
                except (TypeError, ValueError):
                    amt = 0
                if key == "generic" or amt > 0:
                    mana[key] = amt
    try:
        first_turn = max(1, int(raw_syn.get("first_turn") or 1))
    except (TypeError, ValueError):
        first_turn = 1
    return {"pieces": pieces, "mana": mana, "first_turn": first_turn}


def _default_decision_kinds_for_kind(kind: str) -> list[str]:
    return {
        "mulligan": ["mulligan"],
        "combat": ["combat"],
        "tutor": ["tutor", "development"],
        "commander": ["commander_zone", "development"],
        "combo": ["development", "sacrifice", "targeting"],
        "sequence": ["development", "mana", "targeting"],
    }.get(kind, ["all"])


def normalize_directive(
    raw: Any, catalog: Any, *, existing_ids: set[str] | None = None
) -> dict[str, Any] | None:
    """Validate and normalize one user directive against ``catalog``."""
    if not isinstance(raw, dict):
        return None
    from arenamcp.deck_strategy import DECISION_KINDS, clean_deck_prose

    cat = _catalog_by_gid(catalog)
    user_text = clean_deck_prose(raw.get("user_text") or raw.get("rule_text") or "")
    rule_text = clean_deck_prose(raw.get("rule_text") or user_text)
    if not rule_text:
        return None
    title = clean_deck_prose(raw.get("title") or "")[:80]
    if not title:
        words = rule_text.split()
        title = " ".join(words[:6]).rstrip(".,;:") or "Pilot Note"

    kind = str(raw.get("kind") or "general").strip().lower()
    if kind not in DIRECTIVE_KINDS:
        kind = "general"

    ids_seen = set(existing_ids or ())
    did = str(raw.get("id") or "").strip()
    if not did:
        did = _slug_id(title, ids_seen)

    raw_cards = raw.get("cards") or []
    cards: list[int] = []
    missing_cards = False
    if isinstance(raw_cards, list):
        for item in raw_cards:
            try:
                gid = int(item)
            except (TypeError, ValueError):
                continue
            if gid in cat:
                if gid not in cards:
                    cards.append(gid)
            elif gid > 0:
                missing_cards = True

    raw_names = raw.get("card_names") or []
    card_names: list[str] = []
    for gid in cards:
        name = str((cat.get(gid) or {}).get("name") or "").strip()
        if name and name not in card_names:
            card_names.append(name)
    if isinstance(raw_names, list):
        for n in raw_names:
            s = clean_deck_prose(n)
            if s and s not in card_names:
                card_names.append(s)

    raw_dec = raw.get("decision_kinds") or []
    decision_kinds = [
        str(k).strip().lower()
        for k in (raw_dec if isinstance(raw_dec, list) else [])
        if str(k).strip().lower() in DECISION_KINDS
    ]
    if not decision_kinds:
        decision_kinds = _default_decision_kinds_for_kind(kind)

    synergy = _normalize_synergy(raw.get("synergy"), cat)
    raw_guards = raw.get("guard_overrides") if isinstance(raw.get("guard_overrides"), dict) else {}
    guard_overrides = {
        "defer_mulligan_guard": bool(raw_guards.get("defer_mulligan_guard", kind == "mulligan")),
        "defer_fast_pass": bool(raw_guards.get("defer_fast_pass", kind in ("combo", "sequence"))),
        "defer_commander_return": bool(raw_guards.get("defer_commander_return", kind == "commander")),
        "boost_thinking": bool(
            raw_guards.get("boost_thinking", kind in ("combo", "sequence", "combat", "tutor", "matchup"))
        ),
    }

    from arenamcp.deck_study import is_valid_switch_key

    opp_style = clean_deck_prose(raw.get("opponent_style") or "")[:80]
    opp_classes: list[str] = []
    raw_opp_classes = raw.get("opponent_classes")
    if isinstance(raw_opp_classes, list):
        for entry in raw_opp_classes:
            slug = re.sub(r"[^a-z0-9_]+", "_", str(entry or "").strip().lower().replace("-", "_")).strip("_")
            if is_valid_switch_key(slug) and slug not in opp_classes:
                opp_classes.append(slug)
                if len(opp_classes) >= 4:
                    break

    raw_oc = raw.get("oracle_check") if isinstance(raw.get("oracle_check"), dict) else {}
    warnings = [
        clean_deck_prose(w)
        for w in (raw_oc.get("warnings") or ())
        if isinstance(w, str) and clean_deck_prose(w)
    ]
    needs_review = bool(raw.get("needs_review", False))
    if missing_cards:
        needs_review = True
        msg = "One or more linked cards were removed from this deck — review or disable this note."
        if msg not in warnings:
            warnings.append(msg)
    oc_status = "warning" if warnings or raw_oc.get("status") == "warning" else "ok"

    try:
        updated_at = float(raw.get("updated_at") or time.time())
    except (TypeError, ValueError):
        updated_at = time.time()

    out_dir = {
        "id": did,
        "enabled": bool(raw.get("enabled", True)),
        "title": title,
        "user_text": user_text,
        "rule_text": rule_text,
        "kind": kind,
        "cards": cards,
        "card_names": card_names,
        "decision_kinds": decision_kinds,
        "synergy": synergy,
        "guard_overrides": guard_overrides,
        "oracle_check": {"status": oc_status, "warnings": warnings[:4]},
        "needs_review": needs_review,
        "updated_at": updated_at,
    }
    if opp_style:
        out_dir["opponent_style"] = opp_style
    if opp_classes:
        out_dir["opponent_classes"] = opp_classes
    return out_dir


def normalize_user_directives(raw: Any, catalog: Any) -> list[dict[str, Any]]:
    """Normalize and deduplicate a list of user directives."""
    if not isinstance(raw, list):
        return []
    out: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for item in raw:
        norm = normalize_directive(item, catalog, existing_ids=seen_ids)
        if norm is None:
            continue
        if norm["id"] in seen_ids:
            norm["id"] = _slug_id(norm["title"], seen_ids)
        seen_ids.add(norm["id"])
        out.append(norm)
        if len(out) >= MAX_DIRECTIVES:
            break
    return out


def _strip_json_object(raw: Any) -> dict[str, Any]:
    text = str(raw or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.I | re.S).strip()
    for candidate in (
        text,
        text[text.find("{") : text.rfind("}") + 1] if "{" in text and "}" in text else "",
    ):
        if not candidate:
            continue
        try:
            parsed = json.loads(candidate)
            if isinstance(parsed, dict):
                return parsed
        except ValueError:
            continue
    raise ValueError("Strategy compiler did not return a JSON object")


def _fuzzy_match_cards(user_text: str, cat: dict[int, dict[str, Any]]) -> tuple[list[int], list[str]]:
    lowered = user_text.lower()
    matched_gids: list[int] = []
    matched_names: list[str] = []
    for gid, card in sorted(cat.items()):
        name = str(card.get("name") or "").strip()
        if not name:
            continue
        short = name.split(",")[0].strip()
        if name.lower() in lowered or (
            len(short) >= 5 and re.search(rf"\b{re.escape(short.lower())}\b", lowered)
        ):
            matched_gids.append(gid)
            matched_names.append(name)
    return matched_gids, matched_names


def _has_explicit_vs_scope(text: str) -> bool:
    return bool(_VS_PHRASE_RE.search(text) or _VS_JP_RE.search(text))


def _scoped_matchup_for_hint(text: str, *, kind_hint: str = "") -> tuple[str, list[str]]:
    """Avoid tagging own-deck words (e.g. 'ramp', 'combo') as opposing matchups inside non-matchup sections."""
    if (
        kind_hint in DIRECTIVE_KINDS
        and kind_hint not in ("general", "matchup")
        and not _has_explicit_vs_scope(text)
    ):
        return "", []
    return infer_matchup_scope(text)


def _infer_offline_kind(user_text: str, matched_gids: list[int], *, kind_hint: str = "") -> str:
    low = user_text.lower()
    is_mulligan = (
        kind_hint == "mulligan"
        or any(w in low for w in ("mulligan", "opening hand", "keep hand", "bottom "))
        or any(w in user_text for w in ("マリガン", "初手", "ボトム", "キープ"))
    )
    if is_mulligan:
        return "mulligan"
    opp_style, opp_classes = _scoped_matchup_for_hint(user_text, kind_hint=kind_hint)
    if opp_style or opp_classes:
        return "matchup"
    if kind_hint in DIRECTIVE_KINDS and kind_hint not in ("general", "matchup"):
        return kind_hint
    if any(w in low for w in ("commander", "command zone", "tax")) or any(
        w in user_text for w in ("統率者", "コマンダー")
    ):
        return "commander"
    if any(w in low for w in ("tutor", "search for", "seek ")) or any(
        w in user_text for w in ("サーチ", "チューター")
    ):
        return "tutor"
    if any(w in low for w in ("attack", "block", "combat")) or any(
        w in user_text for w in ("戦闘", "攻撃", "ブロック")
    ):
        return "combat"
    if len(matched_gids) >= 2 and (
        any(w in low for w in ("combo", "sac", "sacrifice", "before", "trigger", "stack", "win", "lethal"))
        or any(w in user_text for w in ("コンボ", "速殺", "リーサル", "誘発"))
    ):
        return "combo"
    if any(w in low for w in ("first", "before", "after", "hold up", "sequence", "order")) or any(
        w in user_text for w in ("手順", "順番", "展開", "マナ", "先に")
    ):
        return "sequence"
    return "general"


def _compiler_response_format(catalog: dict[int, dict[str, Any]]) -> dict[str, Any]:
    gids = sorted(catalog)
    card_schema: dict[str, Any] = {"type": "integer", "enum": gids} if gids else {"type": "integer"}
    from arenamcp.deck_strategy import DECISION_KINDS

    piece_schema = {
        "type": "object",
        "properties": {
            "card": card_schema,
            "zone": {"type": "string", "enum": sorted(VALID_ZONES)},
        },
        "required": ["card", "zone"],
        "additionalProperties": False,
    }
    schema = {
        "type": "object",
        "properties": {
            "title": {"type": "string", "minLength": 1, "maxLength": 80},
            "rule_text": {"type": "string", "minLength": 1, "maxLength": 500},
            "kind": {"type": "string", "enum": sorted(DIRECTIVE_KINDS)},
            "cards": {"type": "array", "items": card_schema, "maxItems": 12},
            "card_names": {"type": "array", "items": {"type": "string"}, "maxItems": 12},
            "decision_kinds": {
                "type": "array",
                "items": {"type": "string", "enum": sorted(DECISION_KINDS)},
                "minItems": 1,
                "maxItems": 6,
            },
            "synergy_pieces": {"type": "array", "items": piece_schema, "maxItems": 5},
            "synergy_mana_generic": {"type": "integer", "minimum": 0, "maximum": 20},
            "synergy_first_turn": {"type": "integer", "minimum": 1, "maximum": 20},
            "defer_mulligan_guard": {"type": "boolean"},
            "defer_fast_pass": {"type": "boolean"},
            "defer_commander_return": {"type": "boolean"},
            "boost_thinking": {"type": "boolean"},
            "opponent_style": {"type": "string", "maxLength": 80},
            "opponent_classes": {"type": "array", "items": {"type": "string"}, "maxItems": 4},
            "oracle_warnings": {"type": "array", "items": {"type": "string"}, "maxItems": 4},
            "summary_diff": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 3},
        },
        "required": [
            "title",
            "rule_text",
            "kind",
            "cards",
            "card_names",
            "decision_kinds",
            "synergy_pieces",
            "synergy_mana_generic",
            "synergy_first_turn",
            "defer_mulligan_guard",
            "defer_fast_pass",
            "defer_commander_return",
            "boost_thinking",
            "opponent_style",
            "opponent_classes",
            "oracle_warnings",
            "summary_diff",
        ],
        "additionalProperties": False,
    }
    return {
        "type": "json_schema",
        "json_schema": {"name": "deck_strategy_edit", "strict": True, "schema": schema},
    }


_COMPILER_SYSTEM_PROMPT = (
    "You translate a Magic: The Gathering player's deck strategy note (which may be written in English, "
    "Japanese, or another language) into a crisp, Oracle-grounded English rule for MTGA Coach.\n\n"
    "Verify every claim against the supplied COMPLETE DECK ORACLE REFERENCE (including conjured/spellbook cards):\n"
    "1. Link every deck card mentioned (by exact grp_id in `cards` and exact English name in `card_names`), "
    "even if the player wrote card names in Japanese or shorthand. "
    "Conjured/spellbook cards cannot appear in `cards` (keep `cards` restricted to starting deck catalog grp_ids), "
    "so name conjured cards in `card_names` and cite their source card grp_id in `cards`.\n"
    "2. If the player misremembered a card rule (for example claiming creature-only ETB damage hits a player, "
    "confusing cast vs enter, or naming a card not in the deck), record a brief, helpful warning in `oracle_warnings` "
    "AND write `rule_text` accurately according to the true printed Oracle text.\n"
    "3. If this describes a 2+ card combo or specific sequence, fill `synergy_pieces` with the required deck cards "
    "and zones (hand/battlefield/command/graveyard/exile) so the live synergy tracker detects when it is ready.\n"
    "4. Set `defer_mulligan_guard=true` if this governs opening hands/mulligans; `defer_fast_pass=true` and "
    "`boost_thinking=true` if it requires careful casting order or holding mana/sacrifice timing.\n"
    "5. If the note targets a specific opponent playstyle (e.g., against mass removal/sweepers/mass bounce, "
    "counterspells, heavy spot removal, aggro/burn, ramp, combo, graveyard, voltron, stax, mill), set "
    '`kind="matchup"`, put a concise label in `opponent_style`, and populate `opponent_classes` with relevant '
    "snake_case threat class tags (e.g. sweepers, counterspells, spot_removal, aggro_burn, wide_board, "
    "tall_voltron, flyers, tempo_fliers, midrange_value, ramp_big_mana, fast_combo, discard_hand_attack, "
    "stax_prison_tax, graveyard, planeswalkers, artifacts_enchantments, lifegain_drain, mill_alternate_win, "
    "commander_centric); otherwise leave `opponent_style` empty and `opponent_classes` as [].\n"
    "6. Keep `rule_text` concrete, conditional, and <= 450 chars using exact English deck card names. "
    "Return ONLY valid JSON matching the schema."
)

_BATCH_COMPILER_SYSTEM_PROMPT = (
    "You translate a Magic: The Gathering player's multi-rule Deck Strategy Template (written in English, "
    "Japanese, or mixed language) into a list of crisp, Oracle-grounded English directives for MTGA Coach.\n\n"
    "Follow these rules for EVERY item in the template:\n"
    f"1. Produce one concise directive per numbered template rule (up to {MAX_DIRECTIVES} total), preserving the player's "
    "intent and section context (Win Condition/Combo, Mulligan, Sequencing/Mana, Matchup Pivots, Hate/Recovery).\n"
    "2. Link every deck card referenced by exact grp_id in `cards` and exact English name in `card_names` "
    "(resolving Japanese names or shorthand against the COMPLETE DECK ORACLE REFERENCE). Keep `cards` restricted "
    "to starting deck catalog grp_ids.\n"
    "3. Verify every rules claim against the supplied Oracle text. Record any mismatch in `oracle_warnings` "
    "and write accurate `rule_text` (<= 450 chars) using exact English card names.\n"
    "4. Populate `synergy_pieces` for 2+ card combos/sequences, set `defer_mulligan_guard=true` for mulligan rules, "
    "and set `defer_fast_pass=true` / `boost_thinking=true` for sequencing, combo, tutor, or matchup pivots.\n"
    '5. Only set `kind="matchup"` with `opponent_classes` when the rule targets a specific opposing playstyle '
    'or hate package; general recovery or universal rules should use `kind="general"` or `kind="sequence"`.\n'
    "Return ONLY valid JSON matching the schema."
)

_DECK_HEADER_RE = re.compile(
    r"^(?:about|deck|sideboard|commander|companion|デッキ|サイドボード|統率者|相棒)\s*$",
    re.I,
)
_DECK_CARD_LINE_RE = re.compile(r"^\d{1,3}\s+\S+")
_TEMPLATE_HEADING_RE = re.compile(r"^#{1,4}\s+(.+?)\s*#*$")
_BRACKET_HEADING_RE = re.compile(r"^\[([^\]]{2,64})\]\s*$")
_COLON_HEADING_RE = re.compile(r"^([^\-•・*\d][^:：]{1,44})[:：]\s*$")
_BULLET_PREFIX_RE = re.compile(r"^(?:(?:[-*]|(?:\d+[.)]))\s+|[•・]\s*)")
_PLACEHOLDER_ONLY_RE = re.compile(r"^(?:\.{2,}|…+|tbd|todo|\(example.*\))$", re.I)


def _looks_like_deck_card_line(stripped: str) -> bool:
    """True when a line looks like an Arena card entry (``4 Forest``) rather than prose."""
    if not _DECK_CARD_LINE_RE.match(stripped):
        return False
    if any(p in stripped for p in (".", "。", "!", "?", "！", "？", ":", "：", ";")):
        return False
    return len(stripped.split()) <= 7


_SECTION_KIND_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("mulligan", re.compile(r"mulligan|opening\s*hand|bottom|keep|マリガン|初手|ボトム|キープ", re.I)),
    ("combo", re.compile(r"combo|win\s*condition|wincon|lethal|kill|勝ち筋|コンボ|速殺|リーサル", re.I)),
    ("sequence", re.compile(r"sequenc|mana|land|curve|order|展開|手順|順番|マナ|土地", re.I)),
    ("tutor", re.compile(r"tutor|search|toolbox|サーチ|チューター", re.I)),
    ("combat", re.compile(r"combat|attack|block|戦闘|攻撃|ブロック", re.I)),
    ("commander", re.compile(r"commander|統率者|コマンダー", re.I)),
    ("matchup", re.compile(r"matchup|pivot|sideboard|マッチアップ|対面|相手別|立ち回り", re.I)),
    ("general", re.compile(r"hate|disrupt|recovery|rebuild|general|notes?|妨害|対策|立て直し|全般", re.I)),
)


def _section_to_kind_hint(section_title: str) -> str:
    for kind, pattern in _SECTION_KIND_PATTERNS:
        if pattern.search(section_title):
            return kind
    return "general"


def parse_strategy_template(template_text: str) -> list[dict[str, str]]:
    """Parse an English or Japanese multi-section strategy template into rule items.

    Automatically skips embedded Arena decklist sections (``About`` / ``Deck`` /
    ``Sideboard`` / ``4 Card Name`` lines) so a combined Deck + Strategy paste works cleanly.
    """
    raw_lines = str(template_text or "").splitlines()
    items: list[dict[str, str]] = []
    section = "General"
    kind_hint = "general"
    in_deck_block = False
    in_strategy_section = False
    current_item: dict[str, str] | None = None

    def _flush() -> None:
        nonlocal current_item
        if current_item is None:
            return
        text = " ".join(current_item["text"].split()).strip()
        if text and not _PLACEHOLDER_ONLY_RE.fullmatch(text):
            items.append(
                {
                    "section": current_item["section"],
                    "kind_hint": current_item["kind_hint"],
                    "text": text,
                }
            )
        current_item = None

    for raw in raw_lines:
        stripped = raw.strip()
        if not stripped:
            _flush()
            continue
        if stripped.startswith("<!--") and stripped.endswith("-->"):
            continue
        if stripped in ("---", "===", "***"):
            _flush()
            continue

        # Check explicit Markdown or bracket section headings first — they exit any deck block.
        m_md = _TEMPLATE_HEADING_RE.match(stripped)
        m_br = _BRACKET_HEADING_RE.match(stripped) if not m_md else None
        m_col = _COLON_HEADING_RE.match(stripped) if not (m_md or m_br) else None
        if m_md or m_br or m_col:
            heading = (m_md or m_br or m_col).group(1).strip()  # type: ignore[union-attr]
            if _DECK_HEADER_RE.match(heading):
                _flush()
                in_deck_block = True
                continue
            _flush()
            in_deck_block = False
            in_strategy_section = True
            # Level-1 title banners like "# Deck Strategy Template" reset to General without emitting.
            if m_md and stripped.startswith("# ") and not stripped.startswith("##"):
                section = "General"
                kind_hint = "general"
            else:
                section = heading[:64]
                kind_hint = _section_to_kind_hint(heading)
            continue

        if _DECK_HEADER_RE.match(stripped):
            _flush()
            in_deck_block = True
            continue
        if in_deck_block:
            if stripped.lower().startswith("name ") or _DECK_CARD_LINE_RE.match(stripped):
                continue
            # Non-card prose outside a deck line exits the deck block gracefully.
            in_deck_block = False

        if not in_strategy_section and (
            stripped.lower().startswith("name ") or _looks_like_deck_card_line(stripped)
        ):
            continue

        is_bullet = bool(_BULLET_PREFIX_RE.match(stripped))
        body = _BULLET_PREFIX_RE.sub("", stripped).strip() if is_bullet else stripped
        if not body:
            continue

        if is_bullet:
            _flush()
            in_strategy_section = True
            current_item = {"section": section, "kind_hint": kind_hint, "text": body}
        elif current_item is not None and raw[:1] in (" ", "\t"):
            # Indented continuation line belongs to the active bullet.
            current_item["text"] = f"{current_item['text']} {body}".strip()
        else:
            _flush()
            in_strategy_section = True
            current_item = {"section": section, "kind_hint": kind_hint, "text": body}

    _flush()
    return items


def _batch_compiler_response_format(catalog: dict[int, dict[str, Any]]) -> dict[str, Any]:
    single_schema = _compiler_response_format(catalog)["json_schema"]["schema"]
    return {
        "type": "json_schema",
        "json_schema": {
            "name": "deck_strategy_template_import",
            "strict": True,
            "schema": {
                "type": "object",
                "properties": {
                    "directives": {
                        "type": "array",
                        "items": single_schema,
                        "minItems": 1,
                        "maxItems": MAX_DIRECTIVES,
                    }
                },
                "required": ["directives"],
                "additionalProperties": False,
            },
        },
    }


def _offline_compile_item(
    text: str,
    catalog: dict[int, dict[str, Any]],
    *,
    kind_hint: str = "",
    existing_ids: set[str],
    offline_warning: bool = False,
) -> dict[str, Any] | None:
    matched_gids, matched_names = _fuzzy_match_cards(text, catalog)
    kind = _infer_offline_kind(text, matched_gids, kind_hint=kind_hint)
    opp_style, opp_classes = _scoped_matchup_for_hint(text, kind_hint=kind_hint)
    synergy = (
        {
            "pieces": [
                {"card": gid, "zone": "battlefield" if idx == 0 else "hand"}
                for idx, gid in enumerate(matched_gids[:3])
            ],
            "mana": {"generic": 0},
            "first_turn": 1,
        }
        if kind == "combo" and len(matched_gids) >= 2
        else None
    )
    warnings = ["Compiled offline without rules verification."] if offline_warning else []
    words = text.split()
    raw_title = " ".join(words[:6]).rstrip(".,;:：") if len(words) > 1 else text[:40].rstrip(".,;:：")
    return normalize_directive(
        {
            "id": "",
            "enabled": True,
            "title": raw_title,
            "user_text": text,
            "rule_text": text[:500],
            "kind": kind,
            "cards": matched_gids,
            "card_names": matched_names,
            "opponent_style": opp_style,
            "opponent_classes": opp_classes,
            "synergy": synergy,
            "oracle_check": {"status": "warning" if warnings else "ok", "warnings": warnings},
        },
        catalog,
        existing_ids=existing_ids,
    )


def compile_strategy_template(
    template_text: str,
    playbook_or_catalog: Any,
    *,
    backend: Any = None,
    turn_context: dict[str, Any] | None = None,
    existing_directives: list[dict[str, Any]] | None = None,
    replace_existing: bool = False,
) -> dict[str, Any]:
    """Compile a multi-rule EN or JP strategy template into Oracle-checked Pilot Notes."""
    from arenamcp.deck_strategy import analysis_reference
    from arenamcp.game_plan import accepted_call_kwargs

    items = parse_strategy_template(template_text)
    if not items:
        raise ValueError(
            "No strategy rules found in template. Add bullet points under sections like "
            "'## Win Condition & Combos', '## Mulligan & Bottoming', or '## マリガン・ボトム基準'."
        )

    truncated_count = max(0, len(items) - MAX_DIRECTIVES)
    items = items[:MAX_DIRECTIVES]

    if hasattr(playbook_or_catalog, "catalog") and hasattr(playbook_or_catalog, "data"):
        catalog = _catalog_by_gid(playbook_or_catalog.catalog)
        commanders = list(getattr(playbook_or_catalog, "commanders", ()) or ())
        data = playbook_or_catalog.data or {}
    elif isinstance(playbook_or_catalog, dict):
        catalog = _catalog_by_gid(playbook_or_catalog)
        commanders = []
        data = {}
    else:
        catalog = {}
        commanders = []
        data = {}

    current_directives = (
        []
        if replace_existing
        else (
            existing_directives
            if existing_directives is not None
            else list(data.get("user_directives") or ())
        )
    )
    existing_ids = {str(d.get("id") or "") for d in current_directives if isinstance(d, dict)}

    compiled_directives: list[dict[str, Any]] = []
    all_warnings: list[str] = []
    summary_diff: list[str] = []

    if backend is not None and catalog:
        state_stub = {"deck_cards": sorted(catalog), "commander_grp_ids": commanders}
        try:
            oracle_block = analysis_reference(state_stub, catalog)
        except Exception:
            oracle_block = "\n".join(
                f"{c.get('name', '?')} [grp:{gid}] | {c.get('mana_cost', '')} | "
                f"{c.get('type_line', '')}: {c.get('oracle_text', '')}"
                for gid, c in sorted(catalog.items())
            )
        context_parts = [oracle_block]
        if data.get("primary_plan"):
            context_parts.append(f"CURRENT PRIMARY PLAN: {data['primary_plan']}")
        if isinstance(turn_context, dict) and turn_context:
            context_parts.append(
                "RECENT TURN CONTEXT:\n" + json.dumps(turn_context, ensure_ascii=False)[:1200]
            )
        numbered = "\n".join(
            f"{idx}. [{item['section']} | hint={item['kind_hint']}] {item['text']}"
            for idx, item in enumerate(items, start=1)
        )
        context_parts.append(f"PLAYER STRATEGY TEMPLATE RULES ({len(items)} items):\n{numbered}")
        user_prompt = "\n\n".join(context_parts)

        options: dict[str, Any] = {
            "temperature": 0.0,
            "response_format": _batch_compiler_response_format(catalog),
        }
        options.update(
            accepted_call_kwargs(
                backend,
                call_class="background.deck_playbook",
                reasoning_effort="medium",
                thinking_token_budget=1536,
            )
        )
        try:
            raw_reply = backend.complete(_BATCH_COMPILER_SYSTEM_PROMPT, user_prompt, **options)
        except TypeError:
            raw_reply = backend.complete(_BATCH_COMPILER_SYSTEM_PROMPT, user_prompt)
        except Exception as exc:
            logger.warning("Batch strategy template LLM compile failed; using offline fallback: %s", exc)
            raw_reply = None

        if raw_reply is not None:
            try:
                parsed = _strip_json_object(raw_reply)
                raw_list = parsed.get("directives") if isinstance(parsed.get("directives"), list) else []
                seen_ids = set(existing_ids)
                for idx, entry in enumerate(raw_list[:MAX_DIRECTIVES]):
                    if not isinstance(entry, dict):
                        continue
                    src_text = items[idx]["text"] if idx < len(items) else str(entry.get("rule_text") or "")
                    synergy_payload = None
                    if len(entry.get("synergy_pieces") or []) >= 2:
                        synergy_payload = {
                            "pieces": entry["synergy_pieces"],
                            "mana": {"generic": int(entry.get("synergy_mana_generic") or 0)},
                            "first_turn": int(entry.get("synergy_first_turn") or 1),
                        }
                    entry_kind = str(entry.get("kind") or "").strip().lower()
                    inferred_style, inferred_classes = (
                        infer_matchup_scope(src_text) if entry_kind == "matchup" else ("", [])
                    )
                    opp_style = str(entry.get("opponent_style") or "").strip() or inferred_style
                    opp_classes = list(entry.get("opponent_classes") or []) or inferred_classes
                    raw_dir = {
                        "id": "",
                        "enabled": True,
                        "title": entry.get("title"),
                        "user_text": src_text,
                        "rule_text": entry.get("rule_text"),
                        "kind": entry.get("kind"),
                        "cards": entry.get("cards") or [],
                        "card_names": entry.get("card_names") or [],
                        "decision_kinds": entry.get("decision_kinds") or [],
                        "synergy": synergy_payload,
                        "opponent_style": opp_style,
                        "opponent_classes": opp_classes,
                        "guard_overrides": {
                            "defer_mulligan_guard": bool(entry.get("defer_mulligan_guard", False)),
                            "defer_fast_pass": bool(entry.get("defer_fast_pass", False)),
                            "defer_commander_return": bool(entry.get("defer_commander_return", False)),
                            "boost_thinking": bool(entry.get("boost_thinking", False)),
                        },
                        "oracle_check": {
                            "status": "warning" if entry.get("oracle_warnings") else "ok",
                            "warnings": list(entry.get("oracle_warnings") or []),
                        },
                        "needs_review": False,
                    }
                    norm = normalize_directive(raw_dir, catalog, existing_ids=seen_ids)
                    if norm is None:
                        continue
                    if norm["id"] in seen_ids:
                        norm["id"] = _slug_id(norm["title"], seen_ids)
                    seen_ids.add(norm["id"])
                    compiled_directives.append(norm)
                    summary_diff.append(f"{norm['kind'].title()}: {norm['rule_text']}")
                    for w in norm["oracle_check"]["warnings"]:
                        if w not in all_warnings:
                            all_warnings.append(w)
            except Exception as exc:
                logger.warning(
                    "Failed to parse batch strategy template JSON; using offline fallback: %s", exc
                )
                compiled_directives = []

    # A partial model reply must never silently drop the rest of a long import.
    if len(compiled_directives) != len(items):
        compiled_directives.clear()
        summary_diff.clear()
        all_warnings.clear()
        seen_ids = set(existing_ids)
        offline_warn = backend is not None
        for item in items:
            norm = _offline_compile_item(
                item["text"],
                catalog,
                kind_hint=item["kind_hint"],
                existing_ids=seen_ids,
                offline_warning=offline_warn,
            )
            if norm is None:
                continue
            if norm["id"] in seen_ids:
                norm["id"] = _slug_id(norm["title"], seen_ids)
            seen_ids.add(norm["id"])
            compiled_directives.append(norm)
            summary_diff.append(f"{norm['kind'].title()}: {norm['rule_text']}")
        if offline_warn:
            all_warnings.append("Compiled offline without rules verification.")

    if not compiled_directives:
        raise ValueError("Could not compile any valid strategy rules from that template.")
    if truncated_count > 0:
        all_warnings.append(
            f"Template had {len(items) + truncated_count} rules; imported the first {MAX_DIRECTIVES}."
        )

    return {
        "ok": True,
        "directives": compiled_directives,
        "count": len(compiled_directives),
        "replace_existing": bool(replace_existing),
        "truncated_count": truncated_count,
        "summary_diff": summary_diff,
        "oracle_warnings": all_warnings[:6],
    }


def apply_user_directives_batch(
    playbook: Any,
    directives: list[dict[str, Any]],
    *,
    replace_existing: bool = False,
) -> Any:
    """Apply a batch of compiled directives atomically with a single Undo snapshot."""
    if not isinstance(directives, list) or not directives:
        raise ValueError("No directives to apply.")
    catalog = getattr(playbook, "catalog", {})
    existing = [] if replace_existing else list((playbook.data or {}).get("user_directives") or [])
    seen_ids = {str(item.get("id") or "") for item in existing if isinstance(item, dict)}

    normalized_batch: list[dict[str, Any]] = []
    for raw in directives:
        norm = normalize_directive(raw, catalog, existing_ids=seen_ids)
        if norm is None:
            continue
        normalized_batch.append(norm)
        seen_ids.add(norm["id"])

    if not normalized_batch:
        raise ValueError("Batch contained no valid directives.")

    if replace_existing:
        if len(normalized_batch) > MAX_DIRECTIVES:
            raise ValueError(f"Import would exceed the {MAX_DIRECTIVES}-note cap.")
        final_list = normalized_batch
    else:
        existing_id_set = {
            str(item.get("id") or "") for item in existing if isinstance(item, dict) and item.get("id")
        }
        updated: list[dict[str, Any]] = list(existing)
        new_items: list[dict[str, Any]] = []
        allocated = set(existing_id_set)
        for norm in normalized_batch:
            item_copy = dict(norm)
            if item_copy["id"] in allocated:
                item_copy["id"] = _slug_id(item_copy["title"], allocated)
            allocated.add(item_copy["id"])
            new_items.append(item_copy)
        if len(updated) + len(new_items) > MAX_DIRECTIVES:
            avail = max(0, MAX_DIRECTIVES - len(updated))
            raise ValueError(
                f"Importing {len(new_items)} new notes would exceed the {MAX_DIRECTIVES}-note cap "
                f"({avail} slots left). Enable 'Replace existing notes' or remove older notes first."
            )
        final_list = new_items + updated

    return _with_directives(playbook, final_list, snapshot_prev=True)


def compile_strategy_edit(
    user_text: str,
    playbook_or_catalog: Any,
    *,
    backend: Any = None,
    turn_context: dict[str, Any] | None = None,
    existing_id: str | None = None,
    existing_directives: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Compile a plain-English user note into a previewable, Oracle-checked directive."""
    from arenamcp.deck_strategy import analysis_reference
    from arenamcp.game_plan import accepted_call_kwargs

    text = " ".join(str(user_text or "").split()).strip()
    if not text:
        raise ValueError("Please enter or speak a strategy note first.")

    if hasattr(playbook_or_catalog, "catalog") and hasattr(playbook_or_catalog, "data"):
        catalog = _catalog_by_gid(playbook_or_catalog.catalog)
        commanders = list(getattr(playbook_or_catalog, "commanders", ()) or ())
        data = playbook_or_catalog.data or {}
    elif isinstance(playbook_or_catalog, dict):
        catalog = _catalog_by_gid(playbook_or_catalog)
        commanders = []
        data = {}
    else:
        catalog = {}
        commanders = []
        data = {}

    current_directives = (
        existing_directives if existing_directives is not None else list(data.get("user_directives") or ())
    )
    existing_ids = {str(d.get("id") or "") for d in current_directives if isinstance(d, dict)}

    if backend is not None and catalog:
        state_stub = {
            "deck_cards": sorted(catalog),
            "commander_grp_ids": commanders,
        }
        try:
            oracle_block = analysis_reference(state_stub, catalog)
        except Exception:
            oracle_block = "\n".join(
                f"{c.get('name', '?')} [grp:{gid}] | {c.get('mana_cost', '')} | {c.get('type_line', '')}: {c.get('oracle_text', '')}"
                for gid, c in sorted(catalog.items())
            )
        context_parts = [oracle_block]
        if data.get("primary_plan"):
            context_parts.append(f"CURRENT PRIMARY PLAN: {data['primary_plan']}")
        if current_directives:
            lines = [
                f"- {d.get('title', '')}: {d.get('rule_text', '')}"
                for d in current_directives[:8]
                if isinstance(d, dict)
            ]
            if lines:
                context_parts.append("EXISTING PILOT NOTES:\n" + "\n".join(lines))
        if isinstance(turn_context, dict) and turn_context:
            context_parts.append(
                "RECENT TURN CONTEXT:\n" + json.dumps(turn_context, ensure_ascii=False)[:1200]
            )
        context_parts.append(f"PLAYER'S PLAIN-ENGLISH NOTE:\n{text}")
        user_prompt = "\n\n".join(context_parts)

        options: dict[str, Any] = {
            "temperature": 0.0,
            "response_format": _compiler_response_format(catalog),
        }
        options.update(
            accepted_call_kwargs(
                backend,
                call_class="background.deck_playbook",
                reasoning_effort="medium",
                thinking_token_budget=1024,
            )
        )
        try:
            raw_reply = backend.complete(_COMPILER_SYSTEM_PROMPT, user_prompt, **options)
        except TypeError:
            raw_reply = backend.complete(_COMPILER_SYSTEM_PROMPT, user_prompt)
        parsed = _strip_json_object(raw_reply)
        synergy_payload = None
        if len(parsed.get("synergy_pieces") or []) >= 2:
            synergy_payload = {
                "pieces": parsed["synergy_pieces"],
                "mana": {"generic": int(parsed.get("synergy_mana_generic") or 0)},
                "first_turn": int(parsed.get("synergy_first_turn") or 1),
            }
        inferred_style, inferred_classes = infer_matchup_scope(text)
        opp_style = str(parsed.get("opponent_style") or "").strip() or inferred_style
        opp_classes = list(parsed.get("opponent_classes") or []) or inferred_classes
        raw_dir = {
            "id": existing_id or "",
            "enabled": True,
            "title": parsed.get("title"),
            "user_text": text,
            "rule_text": parsed.get("rule_text"),
            "kind": parsed.get("kind"),
            "cards": parsed.get("cards") or [],
            "card_names": parsed.get("card_names") or [],
            "decision_kinds": parsed.get("decision_kinds") or [],
            "synergy": synergy_payload,
            "opponent_style": opp_style,
            "opponent_classes": opp_classes,
            "guard_overrides": {
                "defer_mulligan_guard": bool(parsed.get("defer_mulligan_guard", False)),
                "defer_fast_pass": bool(parsed.get("defer_fast_pass", False)),
                "defer_commander_return": bool(parsed.get("defer_commander_return", False)),
                "boost_thinking": bool(parsed.get("boost_thinking", False)),
            },
            "oracle_check": {
                "status": "warning" if parsed.get("oracle_warnings") else "ok",
                "warnings": list(parsed.get("oracle_warnings") or []),
            },
            "needs_review": False,
        }
        directive = normalize_directive(raw_dir, catalog, existing_ids=existing_ids)
        if directive is None:
            raise ValueError("Could not compile a valid rule from that note.")
        summary_diff = [str(x).strip() for x in (parsed.get("summary_diff") or []) if str(x).strip()]
        if not summary_diff:
            summary_diff = [f"{directive['kind'].title()}: {directive['rule_text']}"]
        return {
            "ok": True,
            "directive": directive,
            "summary_diff": summary_diff[:3],
            "oracle_warnings": list(directive["oracle_check"]["warnings"]),
        }

    # Offline / test fallback when no LLM backend is supplied.
    matched_gids, matched_names = _fuzzy_match_cards(text, catalog)
    kind = _infer_offline_kind(text, matched_gids)
    opp_style, opp_classes = infer_matchup_scope(text)
    synergy = (
        {
            "pieces": [
                {"card": gid, "zone": "battlefield" if idx == 0 else "hand"}
                for idx, gid in enumerate(matched_gids[:3])
            ],
            "mana": {"generic": 0},
            "first_turn": 1,
        }
        if kind == "combo" and len(matched_gids) >= 2
        else None
    )
    warnings = [] if backend is None else ["Compiled offline without rules verification."]
    directive = normalize_directive(
        {
            "id": existing_id or "",
            "enabled": True,
            "title": " ".join(text.split()[:6]).rstrip(".,;:"),
            "user_text": text,
            "rule_text": text[:500],
            "kind": kind,
            "cards": matched_gids,
            "card_names": matched_names,
            "opponent_style": opp_style,
            "opponent_classes": opp_classes,
            "synergy": synergy,
            "oracle_check": {"status": "warning" if warnings else "ok", "warnings": warnings},
        },
        catalog,
        existing_ids=existing_ids,
    )
    assert directive is not None
    return {
        "ok": True,
        "directive": directive,
        "summary_diff": [f"{directive['kind'].title()}: {directive['rule_text']}"],
        "oracle_warnings": warnings,
    }


def _with_directives(
    playbook: Any, next_directives: list[dict[str, Any]], *, snapshot_prev: bool = True
) -> Any:
    prev = deepcopy(list((playbook.data or {}).get("user_directives") or []))
    new_data = deepcopy(dict(playbook.data or {}))
    if snapshot_prev:
        new_data["previous_user_directives"] = prev
    new_data["user_directives"] = normalize_user_directives(next_directives, getattr(playbook, "catalog", {}))
    now = time.time()
    new_data["strategy_updated_at"] = now
    if hasattr(playbook, "strategy_updated_at"):
        return replace(playbook, data=new_data, strategy_updated_at=now)
    return replace(playbook, data=new_data)


def apply_user_directive(playbook: Any, directive: dict[str, Any]) -> Any:
    """Upsert ``directive`` into ``playbook`` and save an Undo snapshot."""
    norm = normalize_directive(directive, getattr(playbook, "catalog", {}))
    if norm is None:
        raise ValueError("Directive has no rule text")
    current = list((playbook.data or {}).get("user_directives") or [])
    replaced = False
    updated: list[dict[str, Any]] = []
    for item in current:
        if isinstance(item, dict) and item.get("id") == norm["id"]:
            updated.append(norm)
            replaced = True
        else:
            updated.append(item)
    if not replaced:
        if len(updated) >= MAX_DIRECTIVES:
            raise ValueError(
                f"Maximum of {MAX_DIRECTIVES} pilot notes per deck reached. Delete a note first."
            )
        updated.insert(0, norm)
    return _with_directives(playbook, updated, snapshot_prev=True)


def toggle_user_directive(playbook: Any, directive_id: str, enabled: bool) -> Any:
    """Enable or disable one directive in place."""
    current = list((playbook.data or {}).get("user_directives") or [])
    found = False
    updated = []
    for item in current:
        if isinstance(item, dict) and item.get("id") == directive_id:
            found = True
            updated.append({**item, "enabled": bool(enabled), "updated_at": time.time()})
        else:
            updated.append(item)
    if not found:
        raise KeyError(f"Unknown pilot note: {directive_id}")
    return _with_directives(playbook, updated, snapshot_prev=True)


def delete_user_directive(playbook: Any, directive_id: str) -> Any:
    """Remove one directive from ``playbook`` while keeping an Undo snapshot."""
    current = list((playbook.data or {}).get("user_directives") or [])
    updated = [item for item in current if not (isinstance(item, dict) and item.get("id") == directive_id)]
    if len(updated) == len(current):
        raise KeyError(f"Unknown pilot note: {directive_id}")
    return _with_directives(playbook, updated, snapshot_prev=True)


def undo_user_directives(playbook: Any) -> Any:
    """Restore ``previous_user_directives`` onto ``playbook``."""
    data = playbook.data or {}
    if "previous_user_directives" not in data:
        return playbook
    prev = list(data.get("previous_user_directives") or [])
    new_data = deepcopy(dict(data))
    new_data["user_directives"] = normalize_user_directives(prev, getattr(playbook, "catalog", {}))
    new_data.pop("previous_user_directives", None)
    now = time.time()
    new_data["strategy_updated_at"] = now
    if hasattr(playbook, "strategy_updated_at"):
        return replace(playbook, data=new_data, strategy_updated_at=now)
    return replace(playbook, data=new_data)


def reset_user_directives(playbook: Any) -> Any:
    """Clear all user directives (preserving an Undo snapshot)."""
    return _with_directives(playbook, [], snapshot_prev=True)


def carry_over_user_directives(
    saved_dir: Path | None,
    arena_deck_id: str,
    new_identity: str,
    catalog: Any,
) -> list[dict[str, Any]]:
    """Carry forward user directives from a prior revision of the same ``arena_deck_id``."""
    if not saved_dir or not arena_deck_id or not saved_dir.is_dir():
        return []
    cat = _catalog_by_gid(catalog)
    best_ts = -1.0
    best_directives: list[dict[str, Any]] = []
    for path in saved_dir.glob("*.json"):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(payload, dict):
            continue
        if str(payload.get("arena_deck_id") or "") != str(arena_deck_id):
            continue
        if str(payload.get("identity") or "") == str(new_identity):
            continue
        data = payload.get("data")
        if not isinstance(data, dict):
            continue
        raw_dirs = data.get("user_directives")
        if not isinstance(raw_dirs, list) or not raw_dirs:
            continue
        ts = float(
            payload.get("strategy_updated_at") or data.get("strategy_updated_at") or path.stat().st_mtime
        )
        if ts > best_ts:
            best_ts = ts
            best_directives = raw_dirs
    return normalize_user_directives(best_directives, cat) if best_directives else []


def is_stable_directive(directive: dict[str, Any]) -> bool:
    """True when a directive applies globally (prefix-cacheable) rather than to specific board cards."""
    kind = str(directive.get("kind") or "general").lower()
    cards = directive.get("cards") or ()
    return kind in _STABLE_KINDS or not cards


__all__ = [
    "BLANK_STRATEGY_TEMPLATE_EN",
    "BLANK_STRATEGY_TEMPLATE_JP",
    "DIRECTIVE_KINDS",
    "MATCHUP_TAGS",
    "MAX_DIRECTIVES",
    "SOFT_DIRECTIVE_CAP",
    "VALID_ZONES",
    "apply_user_directive",
    "apply_user_directives_batch",
    "blank_strategy_template",
    "carry_over_user_directives",
    "compile_strategy_edit",
    "compile_strategy_template",
    "compute_strategy_rev",
    "delete_user_directive",
    "infer_matchup_scope",
    "is_stable_directive",
    "normalize_directive",
    "normalize_user_directives",
    "parse_strategy_template",
    "reset_user_directives",
    "toggle_user_directive",
    "undo_user_directives",
    "with_matchup_tags",
]
