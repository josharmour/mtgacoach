# Installing MTGA Coach Open

## Requirements

1. **MTG Arena Detailed Logs:** In Arena, go to **Options → Account** and turn on **Detailed Logs (Plugin Support)**, then restart Arena.
2. **Local Ollama Model (Free):** Install [Ollama](https://ollama.com), run `ollama pull qwen3:8b` (or any local Ollama chat model), and click **Detect Models** inside MTGA Coach Open.
3. **Optional Patreon Upgrade:** Get access to a custom fine-tuned Magic model with significantly higher quality advice than open models alone by subscribing at [mtgacoach.com/subscribe](https://mtgacoach.com/subscribe) and entering your `sk-` key under **Model & Voice → Optional Upgrade**.

## Platform Packages

- **Windows x64:** Run `MTGACoachOpen-open-win-x64-Setup.exe`.
- **macOS (Apple Silicon):** Run `MTGACoachOpen-open-osx-arm64-Setup.pkg`. For unsigned builds, open **System Settings → Privacy & Security → Open Anyway** after verifying the release checksum.
- **Linux x64:** Make `MTGACoachOpen-open-linux-x64.AppImage` executable (`chmod +x`) and launch it.

Updates apply automatically from the public `coach-open-feed` GitHub release channel.
