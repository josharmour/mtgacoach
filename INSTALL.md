# Installing MTGA Coach Open

> **Looking for MTGA Coach Pro (zero local Ollama setup, hosted 31B Magic model, full Pro desktop integration)?**
> Start a **[free 7-day Pro trial at mtgacoach.com/trial](https://mtgacoach.com/trial)** (no Patreon or card required) to get your key and download the Pro installer directly.

## Requirements (Open Edition)

1. **MTG Arena Detailed Logs:** In Arena, go to **Options → Account** and turn on **Detailed Logs (Plugin Support)**, then restart Arena.
2. **Local Model via Ollama or oMLX (Free):** Install [Ollama](https://ollama.com) (or oMLX on Apple Silicon), run `ollama pull qwen3:8b` (or any Qwen, Gemma, Llama, or DeepSeek chat model you want to test), and click **Detect Models** inside MTGA Coach Open.
3. **Optional Hosted 31B Model / Pro Upgrade:** Try the hosted 31B Magic model and full Pro desktop edition free for 7 days at [mtgacoach.com/trial](https://mtgacoach.com/trial) (no Patreon required), or subscribe anytime at [mtgacoach.com/subscribe](https://mtgacoach.com/subscribe).

## Platform Packages (Open Edition)

- **Windows x64:** Run `MTGACoachOpen-open-win-x64-Setup.exe`.
- **macOS (Apple Silicon):** Run `MTGACoachOpen-open-osx-arm64-Setup.pkg`. For unsigned builds, open **System Settings → Privacy & Security → Open Anyway** after verifying the release checksum.
- **Linux x64:** Make `MTGACoachOpen-open-linux-x64.AppImage` executable (`chmod +x`) and launch it.

Updates apply automatically from the public `coach-open-feed` GitHub release channel.
