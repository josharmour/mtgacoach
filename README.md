# MTGA Coach Open

**MTGA Coach Open** is a free, source-available, read-only spoken desktop companion for **Magic: The Gathering Arena**. It passively tails Arena's local `Player.log` file, tracks your live board, deck playbook, and draft state with deterministic combat and line-search analysis, and gives concise spoken advice through local **Kokoro TTS** powered by **Ollama / oMLX** running locally on your machine.

[Download Open Edition](https://github.com/josharmour/mtgacoach/releases/tag/coach-open-feed) · [Installation Guide](INSTALL.md) · [Custom Magic Model (Patreon)](https://mtgacoach.com/subscribe)

---

## Step 1 — Install & Open the App

1. Download the installer for your OS from the [Open release feed](https://github.com/josharmour/mtgacoach/releases/tag/coach-open-feed):
   - **Windows x64:** `MTGACoachOpen-open-win-x64-Setup.exe`
   - **macOS (Apple Silicon):** `MTGACoachOpen-open-osx-arm64-Setup.pkg`
   - **Linux x64:** `MTGACoachOpen-open-linux-x64.AppImage` (`chmod +x` before launching)
2. Launch **MTGA Coach Open** from your Applications / Start Menu (or run from source below).

<details>
<summary>Optional: Run from source with uv</summary>

```sh
git clone https://github.com/josharmour/mtgacoach.git
cd mtgacoach
uv venv --python 3.11
uv pip install --python .venv -e .
uv run --no-sync mtgacoach-desktop
```

</details>

---

## Step 2 — Enable Detailed Logs in MTG Arena

MTGA Coach Open is strictly **read-only** — it never touches Arena's process or game memory. Enable Arena's built-in Detailed Logs once so Arena writes board, hand, and draft events to `Player.log`:

![Enable Detailed Logs in MTG Arena Options -> Account](docs/images/01-arena-detailed-logs.png)

1. Open **MTG Arena** and click the **Gear icon** (Options) in the top-right corner.
2. Open the **Account** tab on the left.
3. Check **Detailed Logs (Plugin Support)**.
4. **Restart MTG Arena once** so `Player.log` starts recording full match and draft data.

---

## Step 3 — Point MTGA Coach Open at Your Local Ollama

Install [Ollama](https://ollama.com), pull a local chat model (for example `ollama pull qwen3:8b`), and connect it inside MTGA Coach Open — no cloud accounts or API keys needed:

![Point MTGA Coach Open at Local Ollama in Model & Voice Settings](docs/images/02-ollama-settings.png)

1. Click **Model & Voice…** in the main window.
2. Keep **Local Ollama** selected and confirm the URL is `http://localhost:11434/v1`.
3. Click **Detect Models**, select your local Ollama model (e.g. `qwen3:8b`), pick your preferred **Kokoro TTS** voice, and click **Save**.

---

## Step 4 — Use the Coach During Matches & Drafts

Keep MTGA Coach Open open beside MTG Arena while you play Constructed or Limited:

![Using MTGA Coach Open during a live match](docs/images/03-live-coaching.png)

- **Automatic tracking & board outlook:** Reads Arena's `Player.log` continuously to display current turn, phase, life totals, hand cards, live deterministic outlook, and active deck playbook / multi-turn game plan.
- **Deep gameplay & Limited coaching:** Oracle-grounded deck playbooks, combat & line-search math, smart triggers, interactive **Ask Coach** Q&A, 17Lands + card-rules draft & sealed advice, and Best-of-Three sideboard recommendations spoken through local **Kokoro TTS**.
- **Controls:**
  - `F5` (**Get Advice**) — Ask for advice right now based on the current board state.
  - **Ask Coach box** — Type any question (e.g. *"What are my outs?"* or *"Should I attack?"*) for an instant spoken answer.
  - `F10` (**Repeat**) — Replay the most recent spoken recommendation.
  - `F12` — Save a local JSON debug report (with keys automatically redacted).
  - **Stop Speech** — Silence the current voice playback immediately.
  - **Tools → Check Arena Detailed Logs…** — Verify `Player.log` detection anytime.

---

## Step 5 — Want Higher-Quality Advice? Upgrade on Patreon

Local Ollama models work completely free on your own hardware. If you want even stronger, Magic-specific coaching, supporting on **[Patreon (mtgacoach.com/subscribe)](https://mtgacoach.com/subscribe)** gives you:

> **Access to a custom fine-tuned Magic model with significantly higher quality advice than open models alone.**

![Optional Patreon Custom Fine-Tuned Magic Model upgrade](docs/images/04-patreon-upgrade.png)

1. Subscribe at [mtgacoach.com/subscribe](https://mtgacoach.com/subscribe) and copy your `sk-` license key.
2. Open **Model & Voice…** → paste your key under **Optional Upgrade** → click **Verify Key**.
3. Click **Save** to use the custom fine-tuned Magic model directly inside MTGA Coach Open (or install **MTGA Coach Pro** anytime from your Patron profile).

---

## License

[PolyForm Noncommercial 1.0.0](LICENSE) — free for personal, noncommercial play and fully source-available to inspect and audit. Commercial use or redistribution in competing products requires a separate license from [mtgacoach.com](https://mtgacoach.com).
