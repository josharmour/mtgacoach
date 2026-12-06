"""Ensure zero proprietary or automation references exist anywhere in MTGA Coach Open."""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

FORBIDDEN_TERMS_RE = re.compile(
    r"("
    r"autopilot|auto_queue|autoqueue|auto_quest|bepinex|il2cpp|gre_bridge|"
    r"mac_bridge_adapter|MtgaCoachBridge|action_planner|flywheel|blackwell|"
    r"coach-master-feed|coach-stable-feed|MTGACoachMaster|MTGACoachStable"
    r")",
    re.IGNORECASE,
)

SKIP_DIRS = {".git", "__pycache__", ".pytest_cache", ".ruff_cache", "dist", "build", ".venv"}
TEXT_SUFFIXES = {".py", ".md", ".txt", ".yml", ".yaml", ".toml", ".cs", ".csproj", ".json"}


def test_no_proprietary_terms_in_public_repo() -> None:
    hits: list[str] = []
    self_path = Path(__file__).resolve()
    for path in REPO_ROOT.rglob("*"):
        if any(part in SKIP_DIRS for part in path.parts):
            continue
        if not path.is_file() or path.resolve() == self_path:
            continue
        if path.suffix.lower() not in TEXT_SUFFIXES and path.name != "LICENSE":
            continue
        content = path.read_text(encoding="utf-8", errors="ignore")
        for lineno, line in enumerate(content.splitlines(), start=1):
            m = FORBIDDEN_TERMS_RE.search(line)
            if m:
                rel = path.relative_to(REPO_ROOT)
                hits.append(f"{rel}:{lineno}: {m.group(0)!r}")
    assert hits == [], "Proprietary references found:\n" + "\n".join(hits)
