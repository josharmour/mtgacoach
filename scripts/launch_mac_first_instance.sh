#!/bin/zsh
# Account 1 Dock launcher: always launches/attaches ONLY to Arena #1 (bridge 44222 / probe 44223)
# and never attaches to Account 2's Arena (44232/44233).
set -euo pipefail

REAL_HOME="$HOME"
BRIDGE_PORT="${MTGACOACH_BRIDGE_PORT:-44222}"
PROBE_PORT="${MTGACOACH_PROBE_PORT:-44223}"
INSTANCE_LABEL="${MTGACOACH_INSTANCE_LABEL:-Account 1}"
REPO_ROOT="${MTGACOACH_DEV_CHECKOUT:-/Volumes/repos/mtgacoach}"
VENV_PY="$REAL_HOME/Library/Application Support/MTGA Coach Dev/venv/bin/python"
DYLIB="$REAL_HOME/.arenamcp/probe/libmtgacoach_probe.dylib"
BADGE_DYLIB="$REAL_HOME/.arenamcp/probe/libmtga_badge.dylib"
ARENA_ICON="$REAL_HOME/.arenamcp/probe/Arena1.png"
INSERT_LIBS="$DYLIB"
[[ -f "$BADGE_DYLIB" ]] && INSERT_LIBS="$DYLIB:$BADGE_DYLIB"
MTGA_APP="$REAL_HOME/Library/Application Support/Steam/steamapps/common/MTGA/MTGA.app"
MTGA_BIN="$MTGA_APP/Contents/MacOS/MTGA"
LOG_FILE="$REAL_HOME/Library/Logs/Wizards Of The Coast/MTGA/Player.log"

[[ -x "$MTGA_BIN" ]] || { echo "MTGA not found at $MTGA_BIN"; exit 1; }
[[ -x "$VENV_PY" ]] || { echo "Dev venv python not found at $VENV_PY"; exit 1; }
[[ -f "$DYLIB" ]] || { echo "Mac bridge dylib not found at $DYLIB"; exit 1; }

mkdir -p "$REAL_HOME/.arenamcp" "$REAL_HOME/Library/Logs/Wizards Of The Coast/MTGA"

# Only reuse an Arena that is actually bound to Account 1's own probe port (44223).
ARENA_PID="$(/usr/sbin/lsof -nP -tiTCP:"$PROBE_PORT" -sTCP:LISTEN 2>/dev/null | head -n 1 || true)"
if [[ -z "$ARENA_PID" ]]; then
    (
        cd "$MTGA_APP/.."
        SteamAppId=2141910 \
        SteamGameId=2141910 \
        MTGACOACH_BRIDGE_PORT="$BRIDGE_PORT" \
        MTGACOACH_PROBE_PORT="$PROBE_PORT" \
        MTGACOACH_PROBE_LOG="$REAL_HOME/.arenamcp/il2cpp_probe.log" \
        MTGACOACH_INSTANCE_LABEL="$INSTANCE_LABEL" \
        MTGACOACH_ARENA_ICON="$ARENA_ICON" \
        DYLD_INSERT_LIBRARIES="$INSERT_LIBS" \
        "$MTGA_BIN" -logFile "$LOG_FILE" </dev/null >"$REAL_HOME/.arenamcp/arena-startup.log" 2>&1 &
        echo $! >"$REAL_HOME/.arenamcp/arena_acct1.pid"
    )
    sleep 1
    ARENA_PID="$(cat "$REAL_HOME/.arenamcp/arena_acct1.pid" 2>/dev/null || true)"
fi

MTGACOACH_BRIDGE_PORT="$BRIDGE_PORT" \
MTGACOACH_ARENA_PID="$ARENA_PID" \
MTGACOACH_ALLOW_MULTI_ARENA="1" \
MTGACOACH_INSTANCE_LABEL="$INSTANCE_LABEL" \
MTGACOACH_EXPECTED_ARENA_ACCOUNT="${MTGACOACH_EXPECTED_ARENA_ACCOUNT:-armour.tv}" \
MTGACOACH_APP_ICON="$REAL_HOME/Applications/MTGA Coach 1.app/Contents/Resources/Coach.png" \
MTGACOACH_DEV_CHECKOUT="$REPO_ROOT" \
PYTHONPATH="$REPO_ROOT/src" \
exec "$VENV_PY" -u "$REPO_ROOT/scripts/launch_desktop.py"
