# MTGA Coach Open — Agent Guidance

## Project
Free, source-available (**PolyForm Noncommercial 1.0.0**), read-only spoken desktop companion for **MTG Arena** (`josharmour/mtgacoach`, branch `main`).
Tails Arena's `Player.log` locally, runs the full read-only coaching core via `OpenCoachSession` (`src/arenamcp/open_coach.py`) with local **Ollama / oMLX** (or an optional Patreon custom fine-tuned Magic model key), and speaks advice via local **Kokoro TTS**.

Settings and downloaded TTS assets live under `~/.mtgacoach-open/`.

## Open-Owned vs. Synced Coaching Core
- **Open-owned files (edit directly here):** `src/arenamcp/__init__.py`, `open_coach.py`, `llm_backend.py`, `backends/`, `settings.py`, `subscription.py`, `debug_report.py`, `desktop/`, and `tests/`.
- **Synced coaching core (`src/arenamcp/*`):** Shared read-only coaching, draft, combat, board-assessment, and game-plan modules are maintained upstream and synced here via the allowlisted sanitizer. Edit shared coaching logic upstream and re-sync rather than diverging locally.

## Commit & Release Workflow
- `origin` is `https://github.com/josharmour/mtgacoach.git`, branch `main`.
- Pushing verified changes to `origin main` triggers CI (`tests.yml`) and automatically builds + publishes `4.2.x` cross-platform installers via `.github/workflows/open-desktop.yml` to the public `coach-open-feed` GitHub Release.
- **Keep this repository strictly Open-edition only:** never commit proprietary modules, hosted/backend gateway internals, website code, or game-memory or automation bridge code here. `tests/test_no_proprietary_terms.py` enforces this in CI.

## Verification
```bash
PYTHONPATH=src pytest tests -q
ruff check src tests
ruff format --check src tests
```
