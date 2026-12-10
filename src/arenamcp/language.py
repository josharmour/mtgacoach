"""Shared language contract for MTGA Coach prompts, UI settings, and Edge TTS."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

SUPPORTED_LANGUAGES: tuple[tuple[str, str], ...] = (
    ("en", "English"),
    ("ru", "Русский (Russian)"),
)

DEFAULT_LANGUAGE: str = "en"

EDGE_VOICES_BY_LANG: dict[str, tuple[tuple[str, str], ...]] = {
    "ru": (
        ("en-US-BrianMultilingualNeural", "Brian Multilingual (Russian Male)"),
        ("en-US-EmmaMultilingualNeural", "Emma Multilingual (Russian Female)"),
        ("ru-RU-DmitryNeural", "Dmitry (Russian Male)"),
        ("ru-RU-SvetlanaNeural", "Svetlana (Russian Female)"),
    ),
}

DEFAULT_EDGE_VOICE_BY_LANG: dict[str, str] = {
    "ru": "en-US-BrianMultilingualNeural",
}

COMMENTARY_EDGE_PAIR_BY_LANG: dict[str, tuple[str, str]] = {
    "ru": ("en-US-BrianMultilingualNeural", "en-US-EmmaMultilingualNeural"),
}


def normalize_language(value: Any) -> str:
    """Normalize a language identifier to a supported coach language code."""
    if value is None:
        return DEFAULT_LANGUAGE
    text = str(value).strip().lower().replace("_", "-")
    if text in ("ru", "ru-ru", "russian"):
        return "ru"
    return DEFAULT_LANGUAGE


def _resolve_settings(settings: Any = None) -> Any:
    if settings is not None:
        return settings
    from arenamcp.settings import get_settings

    return get_settings()


def _read_setting(settings: Any, key: str, default: Any = None) -> Any:
    if settings is None:
        return default
    if isinstance(settings, Mapping) or hasattr(settings, "get"):
        return settings.get(key, default)
    return getattr(settings, key, default)


def get_coach_language(settings: Any = None) -> str:
    """Return the normalized coach advice/speech language from settings."""
    resolved = _resolve_settings(settings)
    return normalize_language(_read_setting(resolved, "coach_language", DEFAULT_LANGUAGE))


def is_non_english(lang: str | None = None, settings: Any = None) -> bool:
    """Return True when the effective or specified language is not English."""
    resolved = get_coach_language(settings) if lang is None else normalize_language(lang)
    return resolved != DEFAULT_LANGUAGE


def get_edge_voice_for_language(lang: str, settings: Any = None) -> str:
    """Return the configured Edge TTS voice ID for a non-English language."""
    norm_lang = normalize_language(lang)
    default_voice = DEFAULT_EDGE_VOICE_BY_LANG.get(norm_lang, "")
    if not default_voice:
        return ""
    resolved = _resolve_settings(settings)
    configured = _read_setting(resolved, f"edge_voice_{norm_lang}", default_voice)
    voice_id = str(configured or "").strip()
    valid_ids = {vid for vid, _label in EDGE_VOICES_BY_LANG.get(norm_lang, ())}
    if voice_id in valid_ids:
        return voice_id
    return default_voice


def language_prompt_instruction(
    lang: str | None = None,
    *,
    settings: Any = None,
    json_prose_fields: tuple[str, ...] | None = None,
) -> str:
    """Return LLM language instructions, or ``""`` when English is active."""
    resolved = get_coach_language(settings) if lang is None else normalize_language(lang)
    if resolved == DEFAULT_LANGUAGE:
        return ""
    lines = [
        "LANGUAGE REQUIREMENT (Russian):",
        "- Write all player-facing explanations, advice, and commentary in natural Russian (Русский).",
        "- Preserve ALL Magic: The Gathering card names verbatim in English (e.g., Lightning Bolt, Counterspell) — never translate or transliterate card names.",
    ]
    prose_fields = tuple(str(field).strip() for field in (json_prose_fields or ()) if str(field).strip())
    if prose_fields:
        quoted_fields = ", ".join(f'"{field}"' for field in prose_fields)
        lines.append(
            f"- Write ONLY the JSON field(s) ({quoted_fields}) in Russian; "
            "keep ALL JSON keys, numeric indices, boolean/null values, card names, "
            "and action/enum tokens strictly in English."
        )
    else:
        lines.append(
            "- If returning structured JSON, keep all JSON keys, numeric indices, "
            "and action/enum tokens strictly in English."
        )
    return "\n".join(lines)


def preview_text_for_language(lang: str) -> str:
    """Return a short sample coaching line for voice preview in the target language."""
    if normalize_language(lang) == "ru":
        return "Разыграй Lightning Bolt в цель, затем иди в атаку."
    return "Cast Lightning Bolt at the target, then attack."
