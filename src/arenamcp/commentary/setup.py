"""Read existing speech setup without starting services or changing preferences."""

from __future__ import annotations

import importlib.util
from dataclasses import dataclass
from pathlib import Path


@dataclass
class SpeechSetup:
    values: dict
    announcers_available: bool


def discover(settings, *, home=None, repository=None):
    del home  # Preserved in signature for callers/tests.
    repository = Path(repository) if repository is not None else Path(__file__).resolve().parents[3]
    values = {key: str(settings.get(key) or "") for key in ("commentary_python", "commentary_aoa_source")}
    source = (
        Path(values["commentary_aoa_source"]).expanduser()
        if values["commentary_aoa_source"]
        else repository.parent / "arenaonair"
    )
    source_available = any((root / "arenaonair/llm_booth.py").is_file() for root in (source, source / "src"))
    if source_available:
        values["commentary_aoa_source"] = str(source)
    else:
        try:
            source_available = importlib.util.find_spec("arenaonair") is not None
        except (ImportError, ValueError):
            source_available = False
    return SpeechSetup(values, source_available)
