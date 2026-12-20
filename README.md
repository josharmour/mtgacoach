# MTGA Coach Open — Local-LLM Sandbox & Real-Time Spoken AI Coach for MTG Arena

**MTGA Coach Open** is a free, source-available, strictly **read-only** local-LLM sandbox and real-time spoken voice coach for **Magic: The Gathering Arena** (Windows, macOS Apple Silicon, and Linux).

It passively tails Arena's local `Player.log` — never touching game memory or sending inputs — and pairs deterministic combat math, line-search evaluation, Oracle-grounded deck playbooks, and 17Lands draft stats with **your choice of local open models** (**Qwen, Gemma, Llama, DeepSeek, Mistral**) through **Ollama** or **oMLX** and local **Kokoro TTS** speech. Swap models anytime to benchmark how different local LLMs reason on live Magic boards while getting spoken coaching to sharpen your play.

[Start 7-Day Pro Trial (No Patreon)](https://mtgacoach.com/trial) · [Download Open Edition](https://github.com/josharmour/mtgacoach/releases/tag/coach-open-feed) · [Join Discord](https://discord.gg/aGsm5VSYTH) · [Meta Tier Lists](https://mtgacoach.com/meta) · [Installation Guide](INSTALL.md) · [mtgacoach.com](https://mtgacoach.com)

---

> ### Which edition are you looking for?
>
> - **MTGA Coach Open (this repo)** — Free, strictly **read-only** local-LLM sandbox & vocal coach. Ideal if you want to run and compare local open models via **Ollama / oMLX** and get spoken coaching while playing manually.
> - **MTGA Coach Pro ([mtgacoach.com/trial](https://mtgacoach.com/trial))** — Zero local model setup. Powered by our **hosted Magic AI engine**, **full Pro desktop client integration** (including Arena Co-Pilot voice-first workflows), synced cloud playbooks, web replays, and the complete Pro feature set.
>   👉 **[Start a free 7-day Pro trial (no Patreon or card required) & download MTGA Coach Pro →](https://mtgacoach.com/trial)**

| Feature | MTGA Coach Open (GitHub) | MTGA Coach Pro ([mtgacoach.com/trial](https://mtgacoach.com/trial)) |
| --- | --- | --- |
| **AI Model** | Bring your own local model (**Ollama / oMLX** — Qwen, Gemma, Llama, DeepSeek) | **Hosted Magic AI engine** (zero local GPU/setup required) |
| **Arena Integration** | Read-only `Player.log` passive observer | **Full Pro desktop client integration** & complete Pro suite |
| **Coaching & Drafts** | Spoken advice, combat/line math, deck playbooks, 17Lands drafts, Kokoro TTS | Everything in Open + hosted reasoning, Hype/Technical announcers & cloud sync |
| **Web Portal** | Public [Meta Tier Lists](https://mtgacoach.com/meta) & [Leaderboard](https://mtgacoach.com/leaderboard) | Wildcard Deck Builder, AI Brew, cloud playbooks & shareable match replays |
| **Best For** | Local-LLM enthusiasts benchmarking open models & manual vocal coaching | Turnkey hosted Pro experience — install and play right away |
| **Access** | Free forever (`PolyForm Noncommercial 1.0.0`) | **[Free 7-day trial (no Patreon)](https://mtgacoach.com/trial)** → [Patreon](https://mtgacoach.com/subscribe) |

---

## Why Use MTGA Coach Open?

- **Live Magic Intelligence Sandbox for Local LLMs:** Point MTGA Coach Open at any OpenAI-compatible local server (**Ollama** or Apple Silicon **oMLX**) and compare how `qwen3`, `gemma`, `llama`, or other local checkpoints perform on real Constructed and Limited turns.
- **Strictly Read-Only & Privacy-First:** Passively follows Arena's built-in `Player.log`. Never modifies Arena files, memory, or inputs.
- **Deterministic Magic Grounding:** Pairs LLM advice with deterministic combat/lethal math, keyword & board-state tracking, multi-turn game plans, Oracle-grounded deck playbooks, and **17Lands** draft/sealed pick rankings.
- **Local Kokoro Voice & Interactive Q&A:** Crisp local speech synthesis with zero external TTS keys, plus an **Ask Coach** input for mid-turn questions (*"What are my outs?"*, *"Should I hold up interaction?"*).

---

## Step 1 — Install & Open the App

1. Download the installer for your OS from the [Open release feed](https://github.com/josharmour/mtgacoach/releases/tag/coach-open-feed):
   - **Windows x64:** `MTGACoachOpen-open-win-x64-Setup.exe`
   - **macOS (Apple Silicon):** `MTGACoachOpen-open-osx-arm64-Setup.pkg`
   - **Linux x64:** `MTGACoachOpen-open-linux-x64.AppImage` (`chmod +x` before launching)
2. Launch **MTGA Coach Open** from your Applications / Start Menu (or run from source below).

*(Want the turnkey hosted Pro build instead of setting up local Ollama? [Get your free 7-day Pro key & installer here](https://mtgacoach.com/trial) — no Patreon required.)*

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

## Step 3 — Connect Your Local Model (Ollama or oMLX)

Install [Ollama](https://ollama.com) (or oMLX on Apple Silicon), pull any local chat model (for example `ollama pull qwen3:8b` or `ollama pull gemma3:12b`), and swap models anytime inside MTGA Coach Open — no cloud accounts or API keys needed:

![Point MTGA Coach Open at Local Ollama in Model & Voice Settings](docs/images/02-ollama-settings.png)

1. Click **Model & Voice…** in the main window.
2. Keep **Local Ollama** (or **Local oMLX**) selected and confirm the URL (default `http://localhost:11434/v1`).
3. Click **Detect Models**, pick the local model you want to test, choose your **Kokoro TTS** voice, and click **Save**.

---

## Step 4 — Play, Benchmark & Get Spoken Coaching

Keep MTGA Coach Open open beside MTG Arena while you play Constructed or Limited:

![Using MTGA Coach Open during a live match](docs/images/03-live-coaching.png)

- **Automatic tracking & board outlook:** Reads Arena's `Player.log` continuously to display current turn, phase, life totals, hand cards, live deterministic outlook, and active deck playbook / multi-turn game plan.
- **Deep gameplay & Limited coaching:** Oracle-grounded deck playbooks, combat & line-search math, smart triggers, interactive **Ask Coach** Q&A, 17Lands + card-rules draft & sealed advice, and Best-of-Three sideboard recommendations spoken through local **Kokoro TTS**.
- **Controls:**
  - `F5` (**Get Advice**) — Ask your local model for advice right now based on the current board state.
  - **Ask Coach box** — Type any question (e.g. *"What are my outs?"* or *"Should I attack?"*) for an instant spoken answer.
  - `F10` (**Repeat**) — Replay the most recent spoken recommendation.
  - `F12` — Save a local JSON debug report (with keys automatically redacted).
  - **Stop Speech** — Silence the current voice playback immediately.
  - **Tools → Check Arena Detailed Logs…** — Verify `Player.log` detection anytime.

---

## Step 5 — Try MTGA Coach Pro Free for 7 Days (No Patreon Required)

Local models via Ollama / oMLX work completely free on your own hardware. Whenever you want zero local setup, our **hosted Magic AI engine**, and the **full Pro desktop edition**:

> **Start a free 7-day Pro trial at [mtgacoach.com/trial](https://mtgacoach.com/trial) — no Patreon account or payment card required — and download MTGA Coach Pro immediately.**

![Optional Hosted Magic Model & Pro upgrade](docs/images/04-patreon-upgrade.png)

1. Verify your email at **[mtgacoach.com/trial](https://mtgacoach.com/trial)** to get a 7-day `sk-` trial key and direct **MTGA Coach Pro** installer (or subscribe anytime at [mtgacoach.com/subscribe](https://mtgacoach.com/subscribe)).
2. Install **MTGA Coach Pro** for the complete Pro desktop suite — or paste your `sk-` key into **Model & Voice → Optional Upgrade** inside MTGA Coach Open to test the hosted Magic AI engine in read-only mode.

---

## Links & Resources

- **Website:** [mtgacoach.com](https://mtgacoach.com)
- **Community Discord (Open to Everyone):** [discord.gg/aGsm5VSYTH](https://discord.gg/aGsm5VSYTH)
- **7-Day Free Pro Trial:** [mtgacoach.com/trial](https://mtgacoach.com/trial)
- **Live Meta Tier Lists:** [mtgacoach.com/meta](https://mtgacoach.com/meta)
- **Community Leaderboard:** [mtgacoach.com/leaderboard](https://mtgacoach.com/leaderboard)
- **User Manual:** [mtgacoach.com/manual](https://mtgacoach.com/manual)

## License

[PolyForm Noncommercial 1.0.0](LICENSE) — free for personal, noncommercial play and fully source-available to inspect and audit. Commercial use or redistribution in competing products requires a separate license from [mtgacoach.com](https://mtgacoach.com).
