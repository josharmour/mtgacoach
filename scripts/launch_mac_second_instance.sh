#!/bin/zsh
# Account 2 Dock launcher: always launches/attaches ONLY to Arena #2 (bridge 44232 / probe 44233)
# with its own isolated HOME + Player.log, never attaching to Account 1's Arena (44222/44223).
set -euo pipefail

REAL_HOME="$HOME"
PROFILE_NAME="${1:-acct2}"
PROFILE_HOME="${MTGACOACH_PROFILE_HOME:-$REAL_HOME/mtga-profiles/$PROFILE_NAME}"
BRIDGE_PORT="${MTGACOACH_BRIDGE_PORT:-44232}"
PROBE_PORT="${MTGACOACH_PROBE_PORT:-44233}"
INSTANCE_LABEL="${MTGACOACH_INSTANCE_LABEL:-Account 2}"
PREFS_DOMAIN="${MTGACOACH_PREFS_DOMAIN:-com.wizards.mtga.$PROFILE_NAME}"
REPO_ROOT="${MTGACOACH_DEV_CHECKOUT:-/Volumes/repos/mtgacoach}"
VENV_PY="$REAL_HOME/Library/Application Support/MTGA Coach Dev/venv/bin/python"
DYLIB="$REAL_HOME/.arenamcp/probe/libmtgacoach_probe.dylib"
BADGE_DYLIB="$REAL_HOME/.arenamcp/probe/libmtga_badge.dylib"
ARENA_ICON="$REAL_HOME/.arenamcp/probe/Arena2.png"
INSERT_LIBS="$DYLIB"
[[ -f "$BADGE_DYLIB" ]] && INSERT_LIBS="$DYLIB:$BADGE_DYLIB"
MTGA_APP="$REAL_HOME/Library/Application Support/Steam/steamapps/common/MTGA/MTGA.app"
MTGA_BIN="$MTGA_APP/Contents/MacOS/MTGA"
LOG_FILE="$PROFILE_HOME/Library/Logs/Wizards Of The Coast/MTGA/Player.log"

[[ -x "$MTGA_BIN" ]] || { echo "MTGA not found at $MTGA_BIN"; exit 1; }
[[ -x "$VENV_PY" ]] || { echo "Dev venv python not found at $VENV_PY"; exit 1; }
[[ -f "$DYLIB" ]] || { echo "Mac bridge dylib not found at $DYLIB"; exit 1; }

mkdir -p "$PROFILE_HOME/.arenamcp" "$PROFILE_HOME/Library/Logs/Wizards Of The Coast/MTGA" "$PROFILE_HOME/Library/Preferences"

if [[ ! -f "$PROFILE_HOME/.arenamcp/settings.json" && -f "$REAL_HOME/.arenamcp/settings.json" ]]; then
    cp "$REAL_HOME/.arenamcp/settings.json" "$PROFILE_HOME/.arenamcp/settings.json"
fi

# Only reuse an Arena that is actually bound to Account 2's own probe port (44233).
ARENA_PID="$(/usr/sbin/lsof -nP -tiTCP:"$PROBE_PORT" -sTCP:LISTEN 2>/dev/null | head -n 1 || true)"
if [[ -z "$ARENA_PID" ]]; then
    (
        cd "$MTGA_APP/.."
        HOME="$PROFILE_HOME" \
        SteamAppId=2141910 \
        SteamGameId=2141910 \
        MTGACOACH_BRIDGE_PORT="$BRIDGE_PORT" \
        MTGACOACH_PROBE_PORT="$PROBE_PORT" \
        MTGACOACH_PROBE_LOG="$PROFILE_HOME/.arenamcp/il2cpp_probe.log" \
        MTGACOACH_INSTANCE_LABEL="$INSTANCE_LABEL" \
        MTGACOACH_ARENA_ICON="$ARENA_ICON" \
        MTGACOACH_PREFS_DOMAIN="$PREFS_DOMAIN" \
        DYLD_INSERT_LIBRARIES="$INSERT_LIBS" \
        "$MTGA_BIN" -logFile "$LOG_FILE" </dev/null >"$PROFILE_HOME/.arenamcp/arena-startup.log" 2>&1 &
        echo $! >"$PROFILE_HOME/.arenamcp/arena.pid"
    )
    sleep 1
    ARENA_PID="$(cat "$PROFILE_HOME/.arenamcp/arena.pid" 2>/dev/null || true)"
fi

HOME="$PROFILE_HOME" \
MTGACOACH_BRIDGE_PORT="$BRIDGE_PORT" \
MTGACOACH_ARENA_PID="$ARENA_PID" \
MTGACOACH_ALLOW_MULTI_ARENA="1" \
MTGACOACH_INSTANCE_LABEL="$INSTANCE_LABEL" \
MTGACOACH_EXPECTED_ARENA_ACCOUNT="${MTGACOACH_EXPECTED_ARENA_ACCOUNT:-armour}" \
MTGACOACH_APP_ICON="$REAL_HOME/Applications/MTGA Coach 2.app/Contents/Resources/Coach.png" \
MTGACOACH_DEV_CHECKOUT="$REPO_ROOT" \
PYTHONPATH="$REPO_ROOT/src" \
exec "$VENV_PY" -u "$REPO_ROOT/scripts/launch_desktop.py"
