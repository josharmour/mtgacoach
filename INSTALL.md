# Install MTGA Coach

## Download and sign in

1. Download Coach from the [download page](https://mtgacoach.com/#get-started): **Windows x64 Setup**, **Apple Silicon Mac package**, or **Linux x64 AppImage**. These downloads follow tested master builds. To follow promoted releases instead, choose a [stable download](https://github.com/josharmour/mtgacoach/releases/tag/coach-stable-feed). Intel Mac is not supported by the managed 4.0 packages.
2. In Arena, enable **Options → Account → Detailed Logs (Plugin Support)**, then restart Arena.
3. Open the newly installed **MTGA Coach** and choose **Tools → Setup & Repair**. For a seven-day trial, verify your email with the code Coach sends. Subscribers can enter their existing key there.
4. Keep Coach beside Arena. Start with manual coaching, or enable autoplay once the bridge is connected. [Read the new screen and choose your voices](docs/using-coach.md).

The managed app includes Python, the ArenaOnAir commentary core, and platform bridge assets. Coaching uses the hosted service at `https://api.mtgacoach.com/v1`. You do not need to install Python, Ollama, or Torch for the standard app; local Kokoro speech works out of the box. Open **Speech & voices** and use **Preview** to check the voice or pair.

## Platform setup

### Windows x64

Run the Setup EXE, then open the Coach shortcut with the blue dragon icon. Coach can deploy its bundled BepInEx loader and bridge plugin while Arena is closed. It starts Arena when the game is closed; the Wizards launcher may need time to patch the game first. If setup reports a missing or outdated bridge, finish your match, close Arena, and run **Tools → Setup & Repair → Check & Repair** before reopening Arena.

### Apple Silicon Mac

Run the Mac package. New installs go into your account’s Applications folder (`~/Applications`); launch that copy. Existing shared copies in `/Applications` can ask for macOS authorization when replacing the app. See the [Mac first-open instructions](README.md#if-macos-says-the-package-was-not-opened) if Gatekeeper blocks the unsigned package.

The managed app includes the native Arena bridge. With Arena closed, Coach stages the bundled library and launches the detected native Arena app with the bridge, starting Steam first. You do not need to compile the bridge for a managed installation.

Coach leaves an already-running Arena session open. If Arena was started without the bridge, finish your match, close Arena, and reopen it through Coach to enable autoplay. A bridge update likewise takes effect on a new Arena launch; restarting Coach alone cannot replace a bridge loaded into a running game. Manual coaching can still use the game log.

#### Optional expressive public announcers

On an Apple Silicon Mac with Metal, **Speech & voices → Kokoro → Announcers narrate the game → Public announcers** offers **Qwen3 · Ryan & Serena** when its local pack passes the capability check. Ryan calls the play and Serena analyzes it. Their roles and the moment guide their delivery. **Target pace** guides speaking speed. **Preview** auditions both voices before saving. Checking **Discuss my hand and deck** uses your selected Kokoro pair. The first local utterance can take several seconds while Metal initializes; subsequent lines reuse the loaded model.

To provision the optional pack yourself, install a native Python 3.12 environment at `~/.arenamcp/voices/qwen3` with `mlx-audio==0.6.5`, `mlx==0.32.4`, `mlx-metal==0.32.4` and `transformers==5.23.0`. Install the complete `mlx-community/Qwen3-TTS-12Hz-1.7B-CustomVoice-8bit` snapshot at revision `41d3337e8b7f2843a75841595fc14e4b9a7a4b96` in the standard `~/.cache/huggingface/hub` cache. Allow roughly 3.1 GB for the weights plus the Python environment. Reopen the speech dialog after provisioning. Coach probes and renders with networking disabled.

### Linux x64 / Proton

Make the AppImage executable and open it. In **Tools → Setup & Repair**, check Arena’s location, logging, the bundled BepInEx loader, and the bridge plugin. Close Arena before installing or replacing bridge files.

For Steam/Proton, Arena’s **Properties → Launch Options** must include:

```sh
WINEDLLOVERRIDES="winhttp=n,b" %command%
```

This lets the BepInEx loader run inside the Windows game under Proton. Start Arena after repair and check that the bridge connects before enabling autoplay.

## Multi-Account setup

- **One account at a time (OG $10 / Patron $15):** You can switch between multiple Arena accounts on the same machine using a single license key. Coach automatically keeps each Arena account's decks, ranks, and leaderboard stats separate under your linked [mtgacoach.com/profile](https://mtgacoach.com/profile).
- **Up to 3 simultaneous accounts (Multi-Account $20/mo):**
  1. Open [mtgacoach.com/profile](https://mtgacoach.com/profile) and scroll to **Simultaneous Seats & Keys**.
  2. Click **Mint additional seat key** (up to 3 total seats in one household). Optionally enter an **Expected Arena Account** name to lock that seat key so it pauses autoplay and blocks cloud uploads if the wrong Arena account signs in.
  3. Paste Seat 1's key on your first PC/Mac/VM, Seat 2's key on your second PC/Mac/VM, and Seat 3's key on your third — all seats automatically link together in your profile switcher and track separately on the leaderboard.
  4. *Note:* Running two Arena clients simultaneously on a single computer requires separate isolated OS/VM sessions; running across separate computers or VMs in your household works out of the box with zero extra setup.

## Updates and older installations

Master and stable both use the **4.1.x** series (upgrading seamlessly from 4.0.x, 3.8.x, and 1.0.x). Stable promotion retains the version and commit of the qualified master build; the channels differ in when new builds are offered.

Coach checks for updates at launch. Compatible updates can apply between matches after post-match work finishes. For a runtime or bridge update, finish your match and use **Update** in the fixed footer. Close Arena when bridge deployment requires it. [Update details](RELEASE.md#what-happens-after-installation).

Older Inno, pip, or Git installations need a one-time managed install: finish your match, close the old Coach, install the chosen package, and use its new shortcut. Settings, trial credentials, and history stay in their existing per-user locations. A source checkout continues to follow Git rather than the managed updater.

For help with installation, access, or updates, email [support@mtgacoach.com](mailto:support@mtgacoach.com). Include your platform and the version shown in Coach’s title bar.

- [Using Coach during a match](docs/using-coach.md)
- [Update troubleshooting and release process](RELEASE.md)
- [Developer installation and local Python launchers](DEV.md)
