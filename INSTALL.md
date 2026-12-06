# Installing MTGA Coach Open

## Requirements

1. **MTG Arena Detailed Logs:** In Arena, go to **Options → Account** and turn on **Detailed Logs (Plugin Support)**, then restart Arena.
2. **An AI Model:**
   - **Ollama (recommended free local setup):** Install [Ollama](https://ollama.com), run `ollama pull qwen3:8b` (or any chat model), and choose **Detect Models** inside MTGA Coach Open.
   - **Custom API:** Enter any OpenAI-compatible Base URL, API key, and model name.
   - **Optional Patreon Custom Model:** Enter your `sk-` key from [mtgacoach.com/subscribe](https://mtgacoach.com/subscribe) under **Model & Voice → Upgrade Option**.

## Platform Packages

- **Windows x64:** Run `MTGACoachOpen-open-win-x64-Setup.exe`.
- **macOS (Apple Silicon):** Run `MTGACoachOpen-open-osx-arm64-Setup.pkg`. For unsigned builds, open **System Settings → Privacy & Security → Open Anyway** after verifying the release checksum.
- **Linux x64:** Make `MTGACoachOpen-open-linux-x64.AppImage` executable (`chmod +x`) and launch it.

Updates apply automatically from the public `coach-open-feed` GitHub release channel.
