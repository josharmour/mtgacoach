# MTGA Coach Open

**MTGA Coach Open** is an open-source, read-only desktop companion and MCP server for **Magic: The Gathering Arena**. It tails Arena's `Player.log` in real time, tracks board and draft state, and gives concise spoken advice through local **Kokoro TTS** using **Ollama** or any **OpenAI-compatible** model you choose.

[Download Open Edition](https://github.com/josharmour/mtgacoach/releases/tag/coach-open-feed) · [Installation Guide](INSTALL.md) · [mtgacoach.com](https://mtgacoach.com)

---

## Features

- **Read-only `Player.log` follower** — tracks life totals, hands, battlefields, stack, and draft packs passively from Arena's log file without touching the game client.
- **Spoken coaching with local Kokoro voices** — runs locally on your machine with no cloud TTS billing.
- **Bring Your Own Model (BYO Model)** —
  - **Local Ollama** (default, free & private, with automatic model detection)
  - **Custom OpenAI-Compatible API** (OpenAI, OpenRouter, LM Studio, vLLM, Gemini OpenAI endpoint, etc.)
- **MCP Server (`mtgacoach-mcp`)** — exposes live game state, hand, battlefield, and draft picks over STDIO to Claude Desktop or any MCP client.
- **Draft helper** — scores packs using card text and 17Lands data.

> **Optional upgrade:** Want our custom-trained MTGA model instead of tuning your own? Subscribe on [Patreon](https://mtgacoach.com/subscribe) and enter your license key in **Model & Voice Settings** to unlock hosted access and additional Patron features at [mtgacoach.com](https://mtgacoach.com).

---

## Quick Start (Installers)

1. Download the installer for your OS from the [Open release feed](https://github.com/josharmour/mtgacoach/releases/tag/coach-open-feed) (Windows x64, macOS Apple Silicon, or Linux AppImage).
2. In MTG Arena, open **Options → Account**, enable **Detailed Logs (Plugin Support)**, and restart Arena.
3. Open **MTGA Coach Open** → **Model & Voice…** and select your local Ollama model or API key.

See [INSTALL.md](INSTALL.md) for platform notes.

---

## Run From Source

```sh
git clone https://github.com/josharmour/mtgacoach.git
cd mtgacoach
uv venv --python 3.11
uv pip install --python .venv -e .
uv run --no-sync mtgacoach-desktop
```

To run the MCP server directly:

```sh
uv run --no-sync mtgacoach-mcp
```

---

## License

MIT
