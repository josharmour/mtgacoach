# MTGA Coach Open — Agent Guidance

## Project
Free, open-source, read-only spoken desktop companion for **MTG Arena** (`josharmour/mtgacoach`, branch `main`).
Tails Arena's `Player.log` locally, uses local **Ollama / oMLX** (with an optional Patreon custom fine-tuned Magic model key), and speaks advice via local **Kokoro TTS**.

Settings and downloaded TTS assets live under `~/.mtgacoach-open/`.

## Commit & Release Workflow
- `origin` is `https://github.com/josharmour/mtgacoach.git`, branch `main`.
- Pushing verified changes to `origin main` triggers CI (`tests.yml`) and automatically builds + publishes `4.2.x` cross-platform installers via `.github/workflows/open-desktop.yml` to the public `coach-open-feed` GitHub Release.
- **Keep this repository strictly Open-edition only:** never commit proprietary modules, hosted/backend gateway internals, website code, or game-memory or automation bridge code here.

## Verification
```bash
PYTHONPATH=src pytest tests -q
ruff check .
ruff format --check .
```
