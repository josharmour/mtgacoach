"""GRE Bridge — named-pipe client for direct action submission via BepInEx plugin.

Connects to the MtgaCoachBridge BepInEx plugin's named pipe and submits
GRE actions directly to MTGA without mouse clicks.

The bridge is the primary execution backend for autopilot when available,
falling back to mouse/keyboard input when disconnected.

Also provides BridgeDecisionPoller for proactive decision detection —
polling the bridge to know immediately when a game decision is pending
and what the valid options are, replacing reactive log-diff detection.
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import logging
import os
import re
import select
import socket
import threading
import time
from collections import deque
from typing import Any

from arenamcp.mana import SPELL_CAST_TYPES

logger = logging.getLogger(__name__)

COMMAND_TIMEOUT = 5.0
# TCP loopback port the plugin / probe dial; Python is the server, the plugin
# the client (scene transitions cannot kill a server inside the game process).
# Read when a server is created, so the test suite can point it at an
# ephemeral port (tests/conftest.py): a hung pytest once held 44222 for two
# hours and the live coach could not start its bridge (2026-10-18, "[Errno 48]
# Address already in use").
BRIDGE_PORT = 44222
UNMAPPED_INTERACTION_TYPE = "unmapped_interaction"
# First BepInEx plugin version with the "concede" command (PluginInfo.Version).
CONCEDE_PLUGIN_VERSION = "0.6.4"
# A queued concede older than this is refused on MTGA's main thread. It also
# bounds the wait for Arena's client to catch up to the expected turn (its
# duel scene can trail Player.log by seconds; 2026-10-19).
CONCEDE_EXPIRES_MS = 4000
# First BepInEx plugin version with the "send_emote" command (PluginInfo.Version).
EMOTE_PLUGIN_VERSION = "0.6.5"
# A queued emote older than this is refused on MTGA's main thread.
EMOTE_EXPIRES_MS = 3000
# Emotes the bridge can send (arenamcp.oops sends Arena's "Oops"; an
# auto-concede sends "Good Game" first). The BepInEx plugin sends only "oops".
EMOTE_KINDS = ("oops", "good_game", "hello", "thanks")


def _version_tuple(version: str | None) -> tuple[int, ...]:
    """'0.6.4' -> (0, 6, 4); unknown or malformed -> ()."""
    parts = []
    for part in str(version or "").strip().lstrip("v").split("."):
        digits = "".join(ch for ch in part if ch.isdigit())
        if not digits:
            break
        parts.append(int(digits))
    return tuple(parts)


_GENERIC_SELECTION_TYPES = {"group_selection", "selection_generic", "select_n"}
_GENERIC_SELECTION_LABELS = {"Group Selection", "Order Cards", "Select Cards"}


class GREBridgeError(Exception):
    """Error communicating with the GRE bridge plugin."""

    pass


def _infer_specific_decision_type(
    existing_ctx: dict[str, Any],
    request_payload: Any,
    request_type: str | None,
    request_class: str | None,
    poll: dict[str, Any] | None = None,
) -> str | None:
    """Infer a concrete decision type from generic bridge selection payloads."""
    from arenamcp.basic_land_choice import basic_land_ids

    if basic_land_ids({"request_payload": request_payload, "decision_context": existing_ctx}) is not None:
        return "choose_basic_land_type"
    if _is_color_choice_context(existing_ctx, request_payload):
        return "choose_color"
    if _is_zone_choice_context(existing_ctx, request_payload, poll):
        return "choose_zone"
    values: list[str] = []
    for key in (
        "prompt",
        "promptText",
        "message",
        "messageText",
        "help",
        "helpText",
        "context",
        "contextRaw",
        "label",
        "text",
    ):
        value = existing_ctx.get(key)
        if value:
            values.append(str(value))

    if request_payload:
        try:
            values.append(json.dumps(request_payload, ensure_ascii=False, default=str))
        except Exception:
            values.append(str(request_payload))

    if request_type:
        values.append(str(request_type))
    if request_class:
        values.append(str(request_class))

    haystack = " ".join(values).lower()
    if not haystack:
        return None

    if re.search(r"\bsurveil\b", haystack):
        return "surveil"
    if re.search(r"\bscry\b", haystack):
        return "scry"
    if re.search(r"\bdiscard\b", haystack):
        return "discard"
    if re.search(r"\bmill\b", haystack):
        return "mill"
    if re.search(r"\bexplore\b", haystack):
        return "explore"
    if re.search(r"\bsacrifice\b", haystack):
        return "sacrifice"
    if re.search(r"\bexile\b", haystack):
        return "exile"
    if re.search(r"\bdestroy\b", haystack):
        return "destroy"
    if re.search(r"\breturn\b", haystack):
        return "return"
    return None


def _is_color_choice_context(existing_ctx: dict[str, Any], request_payload: Any) -> bool:
    """The log tagged this SelectN as a colour choice, or the payload's static list is one."""
    from arenamcp.color_choice import color_selection_ids

    if str(existing_ctx.get("id_type") or "") == "Color" or existing_ctx.get("type") == "choose_color":
        return True
    payload = request_payload if isinstance(request_payload, dict) else {}
    return (
        color_selection_ids(
            list_type=payload.get("listType") or existing_ctx.get("list_type"),
            static_list=payload.get("staticList") or existing_ctx.get("static_list"),
        )
        is not None
    )


def _is_zone_choice_context(
    existing_ctx: dict[str, Any],
    request_payload: Any,
    poll: dict[str, Any] | None = None,
) -> bool:
    """True when this SelectN chooses zone instance IDs (e.g. Finale of Devastation)."""
    from arenamcp.decisions import _context_request_conflicts, is_zone_id_type

    poll_rid = (0, 0)
    if isinstance(poll, dict):
        poll_rid = (int(poll.get("game_state_id") or 0), int(poll.get("msg_id") or 0))
        if poll.get("select_n_is_zone"):
            return True
        if poll.get("select_n_id_type"):
            return is_zone_id_type(poll.get("select_n_id_type"))
    payload = request_payload if isinstance(request_payload, dict) else {}
    if payload.get("idType"):
        return is_zone_id_type(payload.get("idType"))
    if _context_request_conflicts(poll_rid, existing_ctx):
        return False
    return existing_ctx.get("type") == "choose_zone" or is_zone_id_type(existing_ctx.get("id_type"))


def _label_for_decision_type(decision_type: str, count: Any = None) -> str | None:
    if decision_type == "choose_basic_land_type":
        return "Choose a Basic Land Type"
    if decision_type == "choose_color":
        return "Choose a Color"
    if decision_type == "choose_zone":
        return "Select Zones" if isinstance(count, int) and count > 1 else "Select Zone"
    if decision_type == "scry":
        suffix = f" {count}" if count not in (None, "", 1) else ""
        return f"Scry{suffix}"
    if decision_type == "surveil":
        suffix = f" {count}" if count not in (None, "", 1) else ""
        return f"Surveil{suffix}"
    if decision_type == "discard":
        return "Discard"
    if decision_type == "mill":
        return "Mill"
    if decision_type == "explore":
        return "Explore"
    return None


class GREBridge:
    """Client for the MtgaCoachBridge BepInEx plugin.

    Communicates via TCP loopback socket using newline-delimited JSON.
    Thread-safe for single-command-at-a-time use.
    """

    _mac_adapter: Any = None
    _port: int | None = None
    # The port actually bound (differs from _port when that is 0).
    bound_port: int | None = None
    # The one-time WARNING for a port another process already holds.
    _port_conflict_warned = False
    _shut_down = False  # shutdown() ran: never bind the port again

    def __init__(self, port: int | None = None):
        self._connected = False
        self.connection_generation = 0
        self._native_pid: int | None = None
        self._native_identity: str | None = None
        self._handshake_complete = False
        self._handshake_pending = False
        self._identity_checked_at = 0.0
        # Listening port: None = BRIDGE_PORT, read at bind time (0 = ephemeral).
        self._port = None if port is None else int(port)
        # Keepalive thread — proactively reconnects after disconnect and
        # pings periodically so we detect silently-broken sockets quickly.
        self._keepalive_thread: threading.Thread | None = None
        self._keepalive_stop = threading.Event()
        self._last_connect_attempt = 0.0
        self._reconnect_cooldown = 0.5  # seconds between reconnect attempts
        # Last successful ping; if it's been longer than `_ping_max_age`,
        # the keepalive will issue a ping to confirm the socket is still alive.
        self._last_ping_at = 0.0
        self._ping_max_age = 5.0
        self._server_socket = None  # The listening TCP socket
        self._client_socket = None  # The accepted client TCP socket
        self._pipe_file = None  # Wrapped file object for writing/reading
        # _send_command holds this lock and tears the connection down on its
        # write-error/timeout paths via _disconnect_locked() (which assumes the
        # lock is already held), so the lock stays non-reentrant.
        self._pipe_lock = threading.Lock()  # Serialize socket I/O across threads
        self._keepalive_lock = threading.Lock()  # Guards _keepalive_thread lifecycle
        # Set when the connected client is the native-Mac IL2CPP library, which
        # speaks generic reflection; the adapter answers plugin commands on it.
        self._mac_adapter = None
        self._recent_commands: deque = deque(maxlen=80)
        # Monotonic time of the last answer sent to Arena (submit_*/cancel/
        # auto_respond), whatever its outcome. The decision watchdog measures
        # how long a pending request has gone unanswered from here.
        self.last_submission_at: float = 0.0
        # Runtime the connected client reported ("il2cpp-android", "il2cpp-macos",
        # "bepinex"), for the UI; None when disconnected.
        self.client_runtime: str | None = None
        # Version the connected plugin reported on ping ("0.6.4"); None when disconnected.
        self.plugin_version: str | None = None
        # The connected client answered "Unknown action: concede"; reset on connect.
        self._concede_unsupported = False
        # The connected client can't send emotes ("Unknown action: send_emote"); reset on connect.
        self._emote_unsupported = False
        # No-plugin diagnostics: when the server listens but nothing ever
        # connects, the plugin isn't running (most often BepInEx isn't
        # injected). Warn once with an actionable hint instead of staying
        # silently "offline" all match (live failure 2026-06-07).
        self._server_started_at: float | None = None
        self._ever_connected = False
        self._no_plugin_warned = False
        self._cached_game_state: dict[str, Any] | None = None
        self._cached_game_state_time: float = 0.0
        self._GAME_STATE_CACHE_TTL: float = 0.35  # seconds

    @property
    def connected(self) -> bool:
        return self._connected and not getattr(self, "_handshake_pending", False)

    @property
    def client_frozen_reason(self) -> str | None:
        reason = getattr(self._mac_adapter, "client_frozen_reason", None)
        return reason if isinstance(reason, str) and reason else None

    def probe_frozen_recovery(self, timeout: float = 1.0) -> bool:
        """Send a live ping to check whether a frozen native client has resumed."""
        if not self.client_frozen_reason:
            return True
        if not self.connected:
            return False
        try:
            self._send_command({"action": "ping"}, timeout=timeout)
        except Exception:
            return False
        return self.client_frozen_reason is None

    def automation_blocker(self, *, fresh: bool = True) -> str | None:
        """Require a completed handshake for this Arena process lifetime."""
        if not self._connected or not self._handshake_complete:
            return "Bridge disconnected — automation paused; reconnect Arena through Coach after the match."
        if self.client_frozen_reason:
            return self.client_frozen_reason
        if self.client_runtime == "il2cpp-macos":
            from arenamcp.bridge_readiness import native_arena_identity

            if self._native_pid is None or self._native_identity is None:
                return "Bridge needs a process-aware update; restart Arena through Coach after updating the bridge."
            # Polling can run at 20 Hz; identity discovery is bounded, while
            # planning/execution explicitly request a fresh process check.
            if not fresh and time.monotonic() - self._identity_checked_at < 0.5:
                return None
            self._identity_checked_at = time.monotonic()
            if native_arena_identity(self._native_pid) != self._native_identity:
                self.disconnect()
                return "Arena process changed or cannot be verified — waiting for a fresh bridge handshake."
        return None

    @property
    def limited_hands(self) -> bool:
        """The client can drive draft, sealed, event and deck screens (reflect-1)."""
        return self._connected and self._mac_adapter is not None

    @property
    def _adapter_plays(self) -> bool:
        """In-game commands run through the reflection adapter (native Mac/Android),
        not the BepInEx plugin's own handlers."""
        return self._mac_adapter is not None and getattr(self._mac_adapter, "plays_matches", True)

    def connect(self) -> bool:
        """Create a TCP server socket and wait for the BepInEx plugin to connect."""
        if self._connected:
            return not self._handshake_pending
        if self._shut_down:
            return False

        now = time.monotonic()
        if now - self._last_connect_attempt < self._reconnect_cooldown:
            return False

        self._last_connect_attempt = now

        try:
            # Phase 1: Create and bind the server socket if not exists
            if self._server_socket is None:
                s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                if self._port is not None:
                    port = self._port
                elif BRIDGE_PORT != 44222:
                    port = BRIDGE_PORT
                else:
                    env_port = os.environ.get("MTGACOACH_BRIDGE_PORT", "").strip()
                    port = int(env_port) if env_port.isdigit() else BRIDGE_PORT
                try:
                    s.bind(("127.0.0.1", port))
                except OSError:
                    s.close()
                    raise
                s.listen(1)
                s.setblocking(False)
                self.bound_port = s.getsockname()[1]
                self._server_socket = s
                self._server_started_at = time.monotonic()
                self._port_conflict_warned = False
                logger.info(f"GRE bridge TCP server listening on 127.0.0.1:{self.bound_port}")

            # Phase 2: Check for incoming client connection (non-blocking)
            r, _, _ = select.select([self._server_socket], [], [], 0.0)
            if not r:
                return False

            client_sock, addr = self._server_socket.accept()
            client_sock.setblocking(True)
            client_sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)

            with self._pipe_lock:
                self._client_socket = client_sock
                self._pipe_file = client_sock.makefile("rwb", buffering=0)
                self._handshake_pending = True
                self._connected = True
                self._ever_connected = True

            logger.info(f"GRE bridge: plugin connected from {addr}")

            # Verify with ping
            try:
                resp = self._send_command({"action": "ping"})
                if resp.get("ok"):
                    logger.info(f"GRE bridge connected (plugin v{resp.get('version', '?')})")
                    self._mac_adapter = None
                    self.plugin_version = str(resp.get("version") or "") or None
                    self._concede_unsupported = False
                    self._emote_unsupported = False
                    runtime = resp.get("runtime")
                    from arenamcp.android_link import ANDROID_RUNTIME, game_device

                    if game_device() == "android" and runtime != ANDROID_RUNTIME:
                        # Playing on the phone: a desktop client (native-Mac library or
                        # BepInEx) must not take the single bridge slot, or autoplay
                        # would act on the wrong game (2026-09-24).
                        logger.warning(
                            "GRE bridge: rejecting %s client; this coach plays on the Android phone",
                            runtime or "BepInEx",
                        )
                        self.disconnect()
                        return False
                    self.client_runtime = runtime or "bepinex"
                    self._native_pid = None
                    self._native_identity = None
                    if runtime == "il2cpp-macos":
                        from arenamcp.bridge_readiness import native_arena_identity

                        pid = resp.get("pid")
                        if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0:
                            self._native_pid = pid
                            self._native_identity = native_arena_identity(pid)
                            if self._native_identity is None:
                                logger.warning("Bridge handshake is not from a verified live Arena process")
                                self.disconnect()
                                return False
                    self.connection_generation = getattr(self, "connection_generation", 0) + 1
                    if runtime in ("il2cpp-macos", ANDROID_RUNTIME, "bepinex") and "reflect-1" in (
                        resp.get("protocols") or []
                    ):
                        from arenamcp.mac_bridge_adapter import MacBridgeAdapter

                        generation = self.connection_generation

                        def send_current(cmd, timeout=None):
                            return self._send_command_raw(cmd, timeout, expected_generation=generation)

                        self._mac_adapter = MacBridgeAdapter(send_current, runtime)
                        if runtime == "bepinex":
                            logger.info(
                                "GRE bridge: BepInEx client; limited-event commands run via reflection"
                            )
                        else:
                            logger.info(f"GRE bridge: {runtime} client; plugin commands run via reflection")
                    self._handshake_complete = True
                    self._handshake_pending = False
                    return True
                else:
                    logger.warning(f"GRE bridge ping failed: {resp}")
                    self.disconnect()
                    return False
            except Exception as e:
                logger.warning(f"GRE bridge ping failed: {e}")
                self.disconnect()
                return False

        except OSError as e:
            if e.errno in (errno.EADDRINUSE, getattr(errno, "WSAEADDRINUSE", -1)):
                # The keepalive retries every 0.5 s: name the conflict once
                # instead of logging it twice a second forever.
                if not self._port_conflict_warned:
                    self._port_conflict_warned = True
                    logger.warning(
                        "GRE bridge: port 127.0.0.1:%s is already in use by another process "
                        "(a second mtgacoach, or a test run left hanging). The bridge stays "
                        "offline until that process exits; retrying quietly.",
                        BRIDGE_PORT if self._port is None else self._port,
                    )
                else:
                    logger.debug(f"GRE bridge connect error: {e}")
            else:
                logger.info(f"GRE bridge connect error: {e}")
            return False
        except Exception as e:
            logger.info(f"GRE bridge connect error: {e}")
            return False

    def disconnect(self):
        """Close the socket connection and client socket.

        Acquires ``_pipe_lock`` so concurrent ``_send_command`` readers see a
        consistent (_connected, _pipe_file) pair, then delegates to
        ``_disconnect_locked()``. Callers that already hold ``_pipe_lock`` (the
        write-error/timeout paths inside ``_send_command``) must call
        ``_disconnect_locked()`` directly — ``_pipe_lock`` is non-reentrant.
        """
        with self._pipe_lock:
            self._disconnect_locked()

    def _disconnect_locked(self):
        """Tear down the connection. Caller must already hold ``_pipe_lock``.

        Closing ``_pipe_file`` is also what unblocks a pending read on the
        daemon reader thread spawned by ``_send_command``.
        """
        self._connected = False
        self._handshake_complete = False
        self._handshake_pending = False
        self._native_pid = None
        self._native_identity = None
        self._mac_adapter = None
        self._cached_game_state = None
        self._cached_game_state_time = 0.0
        self.connection_generation = getattr(self, "connection_generation", 0) + 1
        self.client_runtime = None
        self.plugin_version = None
        try:
            if self._pipe_file:
                self._pipe_file.close()
        except Exception:
            pass
        try:
            if self._client_socket:
                self._client_socket.close()
        except Exception:
            pass
        self._pipe_file = None
        self._client_socket = None

    # -------------------------------------------------------------------
    # Keepalive: background thread that holds the pipe open and quickly
    # reconnects after MTGA scene transitions or idle periods. Without
    # this, the plugin client can silently disconnect (e.g. during match
    # end → home) and Python only notices on the next command, leaving
    # autopilot stranded in "bridge disconnected" mode during the gap.
    # -------------------------------------------------------------------

    def start_keepalive(self, interval: float = 1.0) -> None:
        """Start a background thread that keeps the pipe connection alive.

        - If not connected, attempts to reconnect every `interval` seconds.
        - If connected, pings the plugin every `_ping_max_age` seconds to
          verify the pipe is still healthy.
        - If a ping fails, disconnects so the next tick recreates the pipe.

        Safe to call multiple times; starts at most one thread.
        """
        with self._keepalive_lock:
            if self._keepalive_thread is not None and self._keepalive_thread.is_alive():
                return
            self._keepalive_stop.clear()
            t = threading.Thread(
                target=self._keepalive_loop,
                args=(interval,),
                daemon=True,
                name="gre-bridge-keepalive",
            )
            self._keepalive_thread = t
            t.start()
        logger.info(f"GRE bridge keepalive started (interval={interval}s)")

    def stop_keepalive(self) -> None:
        self._keepalive_stop.set()

    @property
    def port_in_use(self) -> bool:
        """Our bridge port is held by another process, so no server is listening."""
        return self._server_socket is None and self._port_conflict_warned

    def shutdown(self) -> None:
        """Stop the keepalive, drop the plugin and release the listening port.

        2026-10-18 14:54: a desktop restart spawned the new coach while the old
        one, already told to stop, still held 127.0.0.1:44222 for ~70 s, so the
        new coach's bridge stayed offline ("Address already in use") and the
        autopilot fell to MANUAL REQUIRED mid-match. The port must go first.
        """
        self._shut_down = True
        self.stop_keepalive()
        self.disconnect()
        server, self._server_socket = self._server_socket, None
        self._server_started_at = None
        if server is not None:
            with contextlib.suppress(OSError):
                server.close()

    # How long the server may listen with zero plugin connections before
    # we conclude the plugin isn't running and warn the user.
    _NO_PLUGIN_HINT_AFTER_S = 30.0

    def _maybe_warn_no_plugin(self) -> None:
        """One-time actionable warning when no plugin has ever connected.

        A listening server with zero connections for 30s+ means the
        MtgaCoachBridge plugin isn't running — its reconnect loop retries
        every 0.2-2s whenever it's alive. The usual cause is BepInEx not
        being injected (on Linux/Proton: missing WINEDLLOVERRIDES in the
        Steam launch options; on Windows: missing winhttp.dll/plugin).
        """
        if self._ever_connected or self._no_plugin_warned:
            return
        if self._server_socket is None or self._server_started_at is None:
            return
        if time.monotonic() - self._server_started_at < self._NO_PLUGIN_HINT_AFTER_S:
            return
        self._no_plugin_warned = True
        try:
            from arenamcp.android_link import game_device
            from arenamcp.platform_integration import bridge_capable, mac_bridge_installed

            if not bridge_capable() and not mac_bridge_installed() and game_device() != "android":
                logger.info(
                    "GRE bridge: no plugin (native macOS client — log-only coaching is the designed state)."
                )
                return
        except Exception:
            pass
        from arenamcp.platform_integration import bridge_offline_hint

        logger.warning(
            "GRE bridge: server listening but no plugin connection after "
            f"{self._NO_PLUGIN_HINT_AFTER_S:.0f}s. If MTGA is running, the "
            f"MtgaCoachBridge plugin is not loading. {bridge_offline_hint()}"
        )

    def _keepalive_loop(self, interval: float) -> None:
        while not self._keepalive_stop.is_set():
            try:
                if not self._connected:
                    # Cheap reconnect attempt (respects _reconnect_cooldown)
                    self.connect()
                    self._maybe_warn_no_plugin()
                else:
                    age = time.monotonic() - self._last_ping_at
                    if age >= self._ping_max_age:
                        try:
                            resp = self._send_command({"action": "ping"})
                            if resp.get("ok"):
                                self._last_ping_at = time.monotonic()
                            else:
                                logger.info("GRE bridge keepalive: ping returned not-ok, disconnecting")
                                self.disconnect()
                        except Exception as e:
                            logger.info(f"GRE bridge keepalive: ping failed ({e}), disconnecting")
                            self.disconnect()
            except Exception as e:
                logger.debug(f"GRE bridge keepalive tick error: {e}")
            # Use Event.wait so we can be interrupted
            self._keepalive_stop.wait(interval)

    # Default per-command read timeout (seconds). Without this, a hung
    # plugin (Unity main thread busy mid-target-selection, scene transition,
    # etc.) would block the read forever while holding _pipe_lock — which
    # cascades into autopilot lock contention and a frozen UI. See bug
    # report 2026-05-01 (select_target lockup on Optimistic Scavenger).
    _DEFAULT_READ_TIMEOUT_S: float = 5.0

    # Polls that run every second or so; recorded only when they fail.
    _QUIET_COMMANDS = frozenset(
        {"ping", "get_pending_actions", "get_game_state", "get_timer_state", "get_match_info",
         "get_screen", "get_draft_state", "get_event_page", "get_deck_editor", "get_survey",
         "get_replay_status"}
    )  # fmt: skip

    def _send_command(
        self,
        cmd: dict[str, Any],
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """Send a plugin command; on native Mac the adapter translates it.

        Every command that changes something (and every failed poll) lands in
        ``recent_commands()`` for bug reports: on 2026-10-09 the report could
        not say what the bridge had asked Arena to do between two games.
        """
        started = time.monotonic()
        generation = getattr(self, "connection_generation", 0)
        action = str(cmd.get("action") or "")
        outcome: dict[str, Any] | None = None
        error: str | None = None
        try:
            if getattr(self, "client_runtime", None) == "il2cpp-macos" and action != "ping":
                # All reflection commands share this gate, including navigation
                # and direct submissions outside AutopilotEngine.
                reason = self.automation_blocker(fresh=action not in self._QUIET_COMMANDS)
                if reason:
                    raise GREBridgeError(reason)
            with self._pipe_lock:
                if generation != getattr(self, "connection_generation", 0):
                    raise GREBridgeError("Bridge reconnected; refresh before sending another command")
                adapter = self._mac_adapter
            if adapter is not None and adapter.handles(cmd):
                outcome = adapter.handle(cmd, timeout)
            elif action == "submit_pass" and ("expected_game_state_id" in cmd or "expected_msg_id" in cmd):
                # A legacy pipe ignores extra fields on submit_pass. A strict
                # native result must never degrade to an unguarded submission.
                raise GREBridgeError("The current bridge cannot verify a sole priority pass")
            elif action == "cancel_action" and (
                cmd.get("require_cancel") or "expected_game_state_id" in cmd or "expected_msg_id" in cmd
            ):
                # A raw BepInEx pipe ignores expected_* / require_cancel and
                # falls back to AutoRespond() when CanCancel is false.
                raise GREBridgeError("The current bridge cannot verify a guarded cancel_action")
            elif (
                action == "submit_targets"
                and cmd.get("target_instance_ids") == []
                and not cmd.get("target_instance_id")
            ):
                # A raw BepInEx pipe fills each slot with its first legal target
                # when given no ids; never degrade an empty target commit to it.
                raise GREBridgeError("The current bridge cannot safely commit an empty target selection")
            else:
                outcome = self._send_command_raw(cmd, timeout, expected_generation=generation)
                if action == "ping" and adapter is not None and isinstance(outcome, dict):
                    observe = getattr(adapter, "observe_ping", None)
                    if callable(observe):
                        observe(outcome)
            return outcome
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"[:200]
            raise
        finally:
            failed = error is not None or (isinstance(outcome, dict) and outcome.get("ok") is False)
            # A developer's private friend/role readiness probe is read-only.
            # Neither a malformed response nor an adapter error belongs in the
            # general bridge journal or a shareable recovery trace.
            if action not in {
                "dev_challenge_preflight",
                "dev_challenge_record_offer",
                "dev_challenge_verify_offer",
            } and (action not in self._QUIET_COMMANDS or failed):
                self._note_command(cmd, outcome, error, (time.monotonic() - started) * 1000.0)

    def _note_command(
        self, cmd: dict[str, Any], outcome: dict[str, Any] | None, error: str | None, ms: float
    ) -> None:
        entry: dict[str, Any] = {
            "at": time.time(),
            "action": str(cmd.get("action") or ""),
            "ms": round(ms, 1),
        }
        args = {k: v for k, v in cmd.items() if k != "action"}
        if args:
            text = json.dumps(args, default=str)
            entry["args"] = text if len(text) <= 400 else text[:400] + "…"
        if error is not None:
            entry["error"] = error
        elif isinstance(outcome, dict):
            entry["ok"] = outcome.get("ok")
            if outcome.get("error"):
                entry["error"] = str(outcome.get("error"))[:200]
            for key in ("submitted_type", "survey_skipped", "already_home", "step", "event_name", "module"):
                if key in outcome:
                    entry[key] = outcome[key]
        with contextlib.suppress(Exception):
            self._recent_commands.append(entry)
        with contextlib.suppress(Exception):
            from arenamcp.recovery_trace import recovery_trace

            recovery_trace.observe_bridge(cmd, outcome, error)

    def recent_commands(self) -> list[dict[str, Any]]:
        """The last bridge commands that changed something (or failed), oldest first."""
        return list(getattr(self, "_recent_commands", ()))

    def _send_command_raw(
        self,
        cmd: dict[str, Any],
        timeout: float | None = None,
        *,
        expected_generation: int | None = None,
    ) -> dict[str, Any]:
        """Send a JSON command and read the JSON response.

        Thread-safe: serializes pipe I/O so the bridge poller and
        autopilot don't interleave commands/responses.

        The read is bounded by ``timeout`` (default 5s). If the plugin
        doesn't respond in time, we close the pipe to unblock the read,
        disconnect, and raise — preventing the caller from holding the
        autopilot/UI lock indefinitely.

        Raises GREBridgeError on communication failure or read timeout.
        """
        if timeout is None:
            timeout = self._DEFAULT_READ_TIMEOUT_S

        with self._pipe_lock:
            if expected_generation is not None and expected_generation != getattr(
                self, "connection_generation", 0
            ):
                raise GREBridgeError("Bridge reconnected; discard commands from the previous connection")
            if not self._connected or not self._pipe_file:
                raise GREBridgeError("Not connected")

            try:
                line = json.dumps(cmd, separators=(",", ":")) + "\n"
                self._pipe_file.write(line.encode("utf-8"))
                self._pipe_file.flush()
            except (BrokenPipeError, OSError) as e:
                self._disconnect_locked()
                raise GREBridgeError(f"Pipe write error: {e}")

            # Read on a worker thread so we can enforce a timeout.
            # Closing self._pipe_file (via disconnect()) unblocks the read.
            result: list[bytes] = []
            exc: list[BaseException] = []

            def _reader() -> None:
                try:
                    response_bytes = b""
                    pipe_file = self._pipe_file
                    while True:
                        if pipe_file is None:
                            raise GREBridgeError("Pipe closed during read")
                        chunk = pipe_file.read(4096)
                        if not chunk:
                            raise GREBridgeError("Pipe closed")
                        response_bytes += chunk
                        nl_idx = response_bytes.find(b"\n")
                        if nl_idx >= 0:
                            response_bytes = response_bytes[:nl_idx]
                            break
                    result.append(response_bytes)
                except BaseException as e:  # noqa: BLE001 — propagate verbatim
                    exc.append(e)

            reader_thread = threading.Thread(
                target=_reader,
                name="gre-bridge-read",
                daemon=True,
            )
            reader_thread.start()
            reader_thread.join(timeout)

            if reader_thread.is_alive():
                # Plugin didn't respond in time. Force-disconnect so the
                # blocked read in the worker unblocks (file close raises
                # in the worker, it exits naturally as a daemon).
                action_name = cmd.get("action", "?")
                logger.warning(
                    "GRE bridge read timeout after %.1fs (action=%s) — disconnecting",
                    timeout,
                    action_name,
                )
                self._disconnect_locked()
                raise GREBridgeError(f"Pipe read timeout ({timeout:.1f}s) for action={action_name}")

            if exc:
                err = exc[0]
                if isinstance(err, (BrokenPipeError, OSError, IOError)):
                    self._disconnect_locked()
                    raise GREBridgeError(f"Pipe communication error: {err}")
                if isinstance(err, GREBridgeError):
                    self._disconnect_locked()
                    raise err
                self._disconnect_locked()
                raise GREBridgeError(f"Pipe read error: {err}")

            if not result:
                self._disconnect_locked()
                raise GREBridgeError("Pipe read produced no result")

            try:
                # Strip UTF-8 BOM if present (C# StreamWriter may emit one)
                text = result[0].decode("utf-8-sig")
                parsed = json.loads(text)
            except (UnicodeDecodeError, json.JSONDecodeError) as e:
                raise GREBridgeError(f"Pipe response parse error: {e}")

            # Any successful round-trip counts as liveness evidence —
            # no need for a keepalive ping right after normal traffic.
            self._last_ping_at = time.monotonic()
            return parsed

    def _send_safe(
        self,
        cmd: dict[str, Any],
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """Reconnect read-only queries; never replay an uncertain game/UI action."""
        action_name = str(cmd.get("action") or "")
        read_only = action_name == "ping" or action_name.startswith("get_")
        if not self.connected:
            if not read_only or not self.connect():
                raise GREBridgeError("Bridge disconnected; wait for a fresh handshake and state")

        answers = action_name.startswith("submit_") or action_name in ("cancel_action", "auto_respond")
        if answers:
            self.last_submission_at = time.monotonic()
        try:
            resp = self._send_command(cmd, timeout=timeout)
        except GREBridgeError:
            # A timeout can occur after Arena accepted a submission. Repeating
            # it, especially on a new process, is unsafe. Refresh state instead.
            if read_only and self.connect():
                resp = self._send_command(cmd, timeout=timeout)
            else:
                raise
        if answers:
            self.invalidate_game_state_cache()
        return resp

    # -------------------------------------------------------------------
    # Public API
    # -------------------------------------------------------------------

    def ping(self) -> str | None:
        """Ping the bridge. Returns plugin version or None."""
        try:
            resp = self._send_safe({"action": "ping"})
            if resp.get("ok"):
                return resp.get("version")
        except GREBridgeError:
            pass
        return None

    def get_pending_actions(self) -> dict[str, Any] | None:
        """Get the current pending actions from the game.

        Returns a dict with:
        - has_pending: bool
        - request_type: str (e.g. "ActionsAvailable")
        - actions: list of action dicts (if ActionsAvailable)
        - can_pass: bool

        Returns None on error.
        """
        try:
            resp = self._send_safe({"action": "get_pending_actions"})
            if resp.get("ok"):
                resp = self._reshape_cost_selection(resp)
                return self._enrich_select_n_cancellation(resp)
        except GREBridgeError as e:
            logger.debug(f"get_pending_actions failed: {e}")
        return None

    def _enrich_select_n_cancellation(self, resp: dict[str, Any]) -> dict[str, Any]:
        adapter = self._mac_adapter
        if (
            adapter is None
            or adapter.plays_matches
            or not resp.get("has_pending")
            or resp.get("can_cancel") is not True
            or resp.get("allow_cancel")
        ):
            return resp
        req_label = f"{resp.get('request_type') or ''} {resp.get('request_class') or ''}"
        if "SelectN" not in req_label:
            return resp
        try:
            gsid, msg_id, can_cancel, allow_cancel = adapter.pending_cancellation_info()
        except Exception as e:  # noqa: BLE001 - preserve the plugin's poll reply
            logger.debug(f"SelectN cancellation probe failed: {e}")
            return resp
        resp_gsid = resp.get("game_state_id")
        resp_msg_id = resp.get("msg_id")
        if (gsid and resp_gsid and gsid != resp_gsid) or (msg_id and resp_msg_id and msg_id != resp_msg_id):
            return resp
        if can_cancel and allow_cancel:
            resp["allow_cancel"] = allow_cancel
        return resp

    # The BepInEx plugin has no handler for a payment whose cost is a choice
    # (Gallia, Tragic Host: "Exile another creature card from your graveyard"):
    # it reports PayCostsRequest with no actions and the autopilot can only try
    # auto-pay (MANUAL REQUIRED 2026-10-18 22:25). The reflection adapter reads
    # that EffectCost selection as SelectN, as on the Mac, and submits it.
    _cost_selection_via_adapter = False

    def _reshape_cost_selection(self, resp: dict[str, Any]) -> dict[str, Any]:
        adapter = self._mac_adapter
        if adapter is None or adapter.plays_matches or resp.get("request_class") != "PayCostsRequest":
            self._cost_selection_via_adapter = False
            return resp
        try:
            shaped = adapter.handle({"action": "get_pending_actions"})
        except Exception as e:  # noqa: BLE001 - fall back to the plugin's reply
            logger.debug(f"cost selection reshape failed: {e}")
            shaped = None
        if isinstance(shaped, dict) and shaped.get("ok") and shaped.get("payment_selection"):
            self._cost_selection_via_adapter = True
            return shaped
        self._cost_selection_via_adapter = False
        return resp

    def resolve_grp_ids(self, grp_ids: list[int]) -> dict[int, str]:
        """Resolve card names for grpIds via the running client.

        The only authority for dynamically-created grpIds (copies,
        modified cards -- ids above the catalog range) is the game client
        itself: the plugin asks the card-title provider, falling back to
        live game-state instance TitleIds.
        """
        if not grp_ids:
            return {}
        try:
            resp = self._send_safe(
                {
                    "action": "resolve_grp_ids",
                    "ids": [int(g) for g in grp_ids],
                }
            )
            if resp.get("ok"):
                names = resp.get("names") or {}
                # MTGA's title provider returns "Unknown Card Title <id>"
                # placeholders for loc entries it doesn't have. Caching those
                # as real names is how unresolved grpIds leaked into prompts
                # (#335) — treat them as unresolved so the id stays pending
                # for other resolvers.
                return {
                    int(k): str(v)
                    for k, v in names.items()
                    if v and not str(v).lower().startswith("unknown card title")
                }
        except (GREBridgeError, ValueError, TypeError) as e:
            logger.debug(f"resolve_grp_ids failed: {e}")
        return {}

    def resolve_pending_dynamic_cards(self) -> int:
        """Drain the dynamic-card overlay's unresolved queue through the
        client. Called opportunistically from the poll loop; cheap no-op
        when nothing is pending. Returns names newly resolved."""
        from arenamcp import dynamic_cards

        ids = dynamic_cards.take_pending()
        if not ids:
            return 0
        names = self.resolve_grp_ids(ids)
        added = dynamic_cards.put_names(names)
        if added:
            logger.info(
                f"Resolved {added} dynamic card name(s) via client: "
                + ", ".join(f"{g}={names[g]!r}" for g in list(names)[:5])
            )
        return added

    def prewarm_grp_ids(self, grp_ids: list[int]) -> dict[int, str]:
        """Pre-warm grp_id -> card name lookups during match loading (`ConnectResp`).

        Pre-warms the SQLite card database cache and queues any unknown/dynamic
        grp_ids for the poll loop's client resolution, eliminating card resolution
        overhead during turn triggers and decision prompts.

        Args:
            grp_ids: List of GrpIds to pre-warm.

        Returns:
            Dict mapping grp_id to resolved card name (SQLite-resolved only).
        """
        if not grp_ids:
            return {}

        clean_ids = list(set(int(g) for g in grp_ids if g))
        resolved: dict[int, str] = {}

        try:
            from arenamcp.card_db import get_card_database, is_unknown_card_name

            card_db = get_card_database()
            card_db.prewarm_cards(clean_ids)

            for gid in clean_ids:
                info = card_db.get_card_by_arena_id(gid)
                if info and not is_unknown_card_name(info.name):
                    resolved[gid] = info.name
        except Exception as e:
            logger.debug(f"SQLite card prewarm failed in gre_bridge: {e}")

        # Defer remaining GrpIds to the dynamic-card queue: the poll loop
        # drains it via resolve_pending_dynamic_cards(), keeping the extra
        # client round-trip off the decision hot path.
        unresolved = [g for g in clean_ids if g not in resolved]
        if unresolved:
            try:
                from arenamcp import dynamic_cards

                for gid in unresolved:
                    dynamic_cards.note_unresolved(gid)
            except Exception as e:
                logger.debug(f"Queueing unresolved grp_ids failed in gre_bridge: {e}")

        return resolved

    def submit_casting_options(self, action_indices: list[int], *, expected: list[dict[str, Any]]) -> bool:
        """Submit every selected mode in one request-bound bridge operation.

        Older plugins reject this distinct command, rather than ignoring an
        extra field and silently submitting only the first mode.
        """
        if not action_indices or len(action_indices) != len(expected):
            return False
        first = expected[0]
        command = {
            "action": "submit_casting_options",
            "action_indices": action_indices,
            "expected_options": expected,
            "expected_game_state_id": first.get("gameStateId", 0),
            "expected_msg_id": first.get("msgId", 0),
        }
        try:
            response = self._send_safe(command)
            if response.get("ok"):
                logger.info("GRE bridge submitted casting modes %s", action_indices)
                return True
            logger.warning("GRE bridge could not submit all casting modes: %s", response.get("error"))
        except GREBridgeError as exc:
            logger.warning("GRE bridge multi-mode submit error: %s", exc)
        return False

    def submit_action_by_index(
        self,
        action_index: int,
        auto_pass: bool = False,
        expected: dict[str, Any] | None = None,
    ) -> bool:
        """Submit an action by its index in the pending actions list.

        Args:
            action_index: Index into the actions array from get_pending_actions.
            auto_pass: Whether to auto-pass priority after this action.
            expected: The action dict the index was chosen from. Its identity
                travels with the command so a client that checks it (the native
                Mac bridge) refuses a stale index instead of submitting whatever
                now sits at that position. The Windows plugin ignores it.

        Returns:
            True if the action was submitted successfully.
        """
        command: dict[str, Any] = {
            "action": "submit_action",
            "action_index": action_index,
            "auto_pass": auto_pass,
        }
        if expected:
            for key, source in (
                ("expected_game_state_id", "gameStateId"),
                ("expected_msg_id", "msgId"),
                ("expected_child_index", "childIndex"),
                ("expected_numeric_value", "numericValue"),
            ):
                if expected.get(source) is not None:
                    command[key] = expected[source]
            if "selectionIds" in expected:
                command["expected_selection_ids"] = expected["selectionIds"]
            if expected.get("choiceKind"):
                command["expected_choice_kind"] = expected["choiceKind"]
                if expected.get("optionIndex") is not None:
                    command["expected_option_index"] = expected["optionIndex"]
            else:
                for key, source in (
                    ("expected_instance_id", "instanceId"),
                    ("expected_grp_id", "grpId"),
                    ("expected_action_type", "actionType"),
                ):
                    if expected.get(source) is not None:
                        command[key] = expected[source]
                # A planeswalker's loyalty abilities share instanceId and
                # grpId; only the ability id tells a stale index apart.
                if expected.get("abilityGrpId"):
                    command["expected_ability_grp_id"] = expected["abilityGrpId"]
        try:
            resp = self._send_safe(command)
            if resp.get("ok"):
                logger.info(
                    f"GRE bridge submitted action [{action_index}]: "
                    f"{resp.get('submitted_type')} grpId={resp.get('submitted_grp_id')}"
                )
                return True
            else:
                logger.warning(f"GRE bridge submit failed: {resp.get('error')}")
                return False
        except GREBridgeError as e:
            logger.warning(f"GRE bridge submit error: {e}")
            return False

    def submit_action_by_match(
        self,
        action_type: str,
        grp_id: int = 0,
        instance_id: int = 0,
        ability_grp_id: int = 0,
        auto_pass: bool = False,
    ) -> bool:
        """Submit an action by matching its fields against pending actions.

        Fetches pending actions from the plugin, finds the best match,
        and submits by index.

        Args:
            action_type: GRE action type string (e.g. "Cast", "Play", "Pass").
            grp_id: Card group ID to match (0 = don't match).
            instance_id: Instance ID to match (0 = don't match).
            ability_grp_id: Ability group ID to match (0 = don't match).
            auto_pass: Whether to auto-pass priority.

        Returns:
            True if matched and submitted.
        """
        pending = self.get_pending_actions()
        if not pending or not pending.get("has_pending"):
            logger.warning("No pending actions to match against")
            return False

        actions = pending.get("actions", [])
        if not actions:
            logger.warning("Pending request has no actions")
            return False

        # Find best matching action
        best_idx = self._find_matching_action(actions, action_type, grp_id, instance_id, ability_grp_id)

        if best_idx is None:
            logger.warning(
                f"No match for {action_type} grpId={grp_id} instanceId={instance_id} "
                f"among {len(actions)} actions"
            )
            return False

        return self.submit_action_by_index(best_idx, auto_pass=auto_pass, expected=actions[best_idx])

    def submit_pass(self, *, expected_request_id: tuple[int, int] | None = None) -> bool:
        """Submit a pass action.

        Returns True if pass was submitted.
        """
        try:
            command = {"action": "submit_pass"}
            if expected_request_id is not None:
                command.update(
                    expected_game_state_id=expected_request_id[0], expected_msg_id=expected_request_id[1]
                )
            resp = self._send_safe(command)
            if resp.get("ok"):
                logger.info("GRE bridge submitted pass")
                return True
            else:
                logger.warning(f"GRE bridge pass failed: {resp.get('error')}")
                return False
        except GREBridgeError as e:
            logger.warning(f"GRE bridge pass error: {e}")
            return False

    def get_recent_match(self) -> dict:
        """Read the actual featured Recent Match entry; never guess a target."""
        try:
            return self._send_safe({"action": "get_recent_match"}, timeout=10.0)
        except GREBridgeError as exc:
            return {"ok": False, "error": str(exc)}

    def queue_recent_match(self, target: dict, *, completed_at: float = 0) -> dict:
        """Reserve before sending: an ambiguous timeout must never cause a second join."""
        from arenamcp.recent_queue_attempt import reserve

        try:
            blocked = self.automation_blocker()
            if blocked:
                return {"ok": False, "error": blocked}
            reserve(self._native_identity, target, completed_at)
            return self._send_safe({**target, "action": "queue_recent_match"}, timeout=10.0)
        except (GREBridgeError, OSError, ValueError, KeyError) as exc:
            return {"ok": False, "error": str(exc)}

    def queue_match(self, event: str = "AIBotMatch", deck_id: str | None = None) -> bool:
        """Queue for a match (bot or constructed/event) via the bridge.

        Args:
            event: Internal event name (e.g. "AIBotMatch", "Ladder", "Play").
            deck_id: Optional UUID string of the deck to use. If omitted,
                     the client uses the most recently played constructed deck.

        Returns:
            True if the match was queued successfully.
        """
        try:
            req: dict[str, Any] = {"action": "queue_match", "event": event or "AIBotMatch"}
            if deck_id:
                req["deck_id"] = str(deck_id)

            resp = self._send_safe(req, timeout=10.0)
            if resp.get("ok"):
                logger.info(f"GRE bridge queued match successfully (event={event})")
                return True
            logger.warning(f"GRE bridge queue_match failed: {resp.get('error')}")
            return False
        except GREBridgeError as e:
            logger.warning(f"GRE bridge queue_match error: {e}")
            return False

    def return_to_home(self) -> bool:
        """Leave the post-match result screen and return to the Home screen.

        Invokes MatchEndScene.LeaveMatch() in the client (same as clicking the
        "Leave Match" button), so the harness can loop matches without clicks.
        Returns True if the call was accepted.
        """
        try:
            resp = self._send_safe({"action": "return_to_home"}, timeout=10.0)
            if resp.get("ok") and resp.get("waiting"):
                logger.debug("GRE bridge return_to_home: the result screen is not accepting input yet")
                return False
            if resp.get("ok"):
                logger.info("GRE bridge returned to Home (LeaveMatch)")
                return True
            logger.warning(f"GRE bridge return_to_home failed: {resp.get('error')}")
            return False
        except GREBridgeError as e:
            logger.warning(f"GRE bridge return_to_home error: {e}")
            return False

    def get_match_end(self) -> dict[str, Any] | None:
        """Read-only: the match result screen, and whether leaving it works yet.

        {"is_open": bool, "exit_ready": bool, "click_ready": bool} from the Mac
        bridge (mac_bridge_adapter); None when the runtime does not answer it.
        """
        try:
            resp = self._send_safe({"action": "get_match_end"}, timeout=8.0)
        except GREBridgeError as e:
            logger.debug(f"get_match_end error: {e}")
            return None
        if not resp.get("ok"):
            logger.debug(f"get_match_end: {resp.get('error')}")
            return None
        return resp

    def leave_match(self) -> dict[str, Any]:
        """Leave the result screen through MatchEndScene.LeaveMatch, the handler a click runs; never raises.

        {"ok": True, "waiting": True} means Arena is not accepting it yet;
        {"ok": True, "survey_skipped": True} means the survey was skipped first.
        """
        try:
            return self._send_safe({"action": "leave_match"}, timeout=8.0)
        except GREBridgeError as e:
            return {"ok": False, "error": str(e)}

    def get_survey(self) -> dict[str, Any] | None:
        """Read-only: Arena's post-match "Did you have fun?" survey, if it is open.

        {"is_open": bool, "skip_ready": bool} from the Mac bridge
        (mac_bridge_adapter); None when the runtime does not answer it.
        """
        try:
            resp = self._send_safe({"action": "get_survey"}, timeout=8.0)
        except GREBridgeError as e:
            logger.debug(f"get_survey error: {e}")
            return None
        if not resp.get("ok"):
            logger.debug(f"get_survey: {resp.get('error')}")
            return None
        return resp

    def dismiss_survey(self) -> dict[str, Any]:
        """Press the survey's own Skip button (sends no rating); never raises."""
        try:
            resp = self._send_safe({"action": "dismiss_survey"}, timeout=8.0)
        except GREBridgeError as e:
            return {"ok": False, "error": str(e)}
        if resp.get("ok"):
            logger.info("GRE bridge skipped the post-match survey (closed=%s)", resp.get("closed"))
        else:
            logger.warning(f"GRE bridge dismiss_survey failed: {resp.get('error')}")
        return resp

    def submit_blockers(
        self,
        assignments: list[dict[str, Any]],
    ) -> bool:
        """Submit blocker assignments via the GRE bridge.

        Args:
            assignments: List of dicts, each with:
                - blockerInstanceId: int — the blocking creature's instance ID
                - attackerInstanceIds: list[int] — which attacker(s) it blocks

                Pass an empty list to submit "no blocks".

        Returns True if submitted successfully.
        """
        try:
            resp = self._send_safe(
                {
                    "action": "submit_blockers",
                    "assignments": assignments,
                }
            )
            if resp.get("ok"):
                logger.info(f"GRE bridge submitted {len(assignments)} blocker assignments")
                return True
            else:
                logger.warning(f"GRE bridge submit_blockers failed: {resp.get('error')}")
                return False
        except GREBridgeError as e:
            logger.warning(f"GRE bridge submit_blockers error: {e}")
            return False

    def submit_attackers(
        self,
        attackers: list[dict[str, Any]],
    ) -> bool:
        """Submit attacker declarations via the GRE bridge.

        Args:
            attackers: List of dicts, each with:
                - attackerInstanceId: int — the attacking creature's instance ID
                - damageRecipient: dict with type, seatId, instanceId

                Pass an empty list to submit "no attacks".

        Returns True if submitted successfully.
        """
        try:
            resp = self._send_safe(
                {
                    "action": "submit_attackers",
                    "attackers": attackers,
                }
            )
            logger.info(f"GRE bridge submit_attackers response: {resp}")
            if resp.get("ok"):
                logger.info(f"GRE bridge submitted {len(attackers)} attackers")
                return True
            else:
                logger.warning(f"GRE bridge submit_attackers failed: {resp.get('error')}")
                return False
        except GREBridgeError as e:
            logger.warning(f"GRE bridge submit_attackers error: {e}")
            return False

    def submit_attackers_raw(
        self,
        attackers: list[dict[str, Any]],
        *,
        expected_request_id: tuple[int, int] | None = None,
        finalize_only: bool = False,
        withdraw: bool = False,
    ) -> dict[str, Any] | None:
        """Submit attacker declarations and return full response dict.

        Unlike submit_attackers(), returns the full response so callers can
        check needs_finalize for the two-step UpdateAttacker/SubmitAttackers flow.

        ``withdraw=True`` clears every selected damage recipient and re-sends
        the now-empty declaration via UpdateAttacker before finalizing — an
        empty list alone would only call SubmitAttackers, which submits the
        selections Arena still holds (#210).
        """
        try:
            command = {"action": "submit_attackers", "attackers": attackers}
            if withdraw:
                command["withdraw"] = True
            if expected_request_id is not None:
                command.update(
                    expected_game_state_id=expected_request_id[0], expected_msg_id=expected_request_id[1]
                )
            if finalize_only:
                command["finalize_only"] = True
            resp = self._send_safe(command)
            logger.info(f"GRE bridge submit_attackers_raw response: {resp}")
            return resp
        except GREBridgeError as e:
            logger.warning(f"GRE bridge submit_attackers_raw error: {e}")
            return None

    def submit_mulligan(self, keep: bool) -> bool:
        """Submit mulligan decision (keep or mulligan)."""
        try:
            resp = self._send_safe({"action": "submit_mulligan", "keep": keep})
            if resp.get("ok"):
                logger.info(f"GRE bridge submitted mulligan: {'keep' if keep else 'mulligan'}")
                return True
            logger.warning(f"GRE bridge submit_mulligan failed: {resp.get('error')}")
        except GREBridgeError as e:
            logger.warning(f"GRE bridge submit_mulligan error: {e}")
        return False

    def submit_choose_starting_player(self, seat_id: int) -> bool:
        """Submit choose starting player (play/draw)."""
        try:
            resp = self._send_safe({"action": "submit_choose_starting_player", "seat_id": seat_id})
            if resp.get("ok"):
                logger.info(f"GRE bridge submitted choose starting player: seat {seat_id}")
                return True
            logger.warning(f"GRE bridge submit_choose failed: {resp.get('error')}")
        except GREBridgeError as e:
            logger.warning(f"GRE bridge submit_choose error: {e}")
        return False

    def submit_selection(
        self,
        ids: list[int],
        *,
        id_type: str | None = None,
        expected_request_id: tuple[int, int] | None = None,
    ) -> bool:
        """Submit selection for SelectN or Search requests."""
        try:
            command = {"action": "submit_selection", "ids": ids}
            if id_type is not None:
                command["selection_id_type"] = id_type
            if expected_request_id is not None:
                command.update(
                    expected_game_state_id=expected_request_id[0], expected_msg_id=expected_request_id[1]
                )
            if self._cost_selection_via_adapter and self._mac_adapter is not None:
                resp = self._mac_adapter.handle(command)
            else:
                resp = self._send_safe(command)
            if resp.get("ok"):
                self.invalidate_game_state_cache()
                logger.info(f"GRE bridge submitted selection: {len(ids)} ids")
                return True
            logger.warning(f"GRE bridge submit_selection failed: {resp.get('error')}")
        except GREBridgeError as e:
            logger.warning(f"GRE bridge submit_selection error: {e}")
        return False

    def submit_group(
        self, groups: list[dict[str, Any]], *, expected_request_id: tuple[int, int] | None = None
    ) -> bool:
        """Submit group ordering (scry top/bottom, etc.)."""
        try:
            command = {"action": "submit_group", "groups": groups}
            if expected_request_id is not None:
                command.update(
                    expected_game_state_id=expected_request_id[0], expected_msg_id=expected_request_id[1]
                )
            resp = self._send_safe(command)
            if resp.get("ok"):
                logger.info(f"GRE bridge submitted {len(groups)} groups")
                return True
            logger.warning(f"GRE bridge submit_group failed: {resp.get('error')}")
        except GREBridgeError as e:
            logger.warning(f"GRE bridge submit_group error: {e}")
        return False

    def submit_optional(self, accept: bool, *, expected_request_id: tuple[int, int] | None = None) -> bool:
        """Submit optional action response (accept/decline)."""
        try:
            command = {"action": "submit_optional", "accept": accept}
            if expected_request_id:
                command.update(
                    expected_game_state_id=expected_request_id[0], expected_msg_id=expected_request_id[1]
                )
            resp = self._send_safe(command)
            if resp.get("ok"):
                logger.info(f"GRE bridge submitted optional: {'accept' if accept else 'decline'}")
                return True
            logger.warning(f"GRE bridge submit_optional failed: {resp.get('error')}")
        except GREBridgeError as e:
            logger.warning(f"GRE bridge submit_optional error: {e}")
        return False

    def submit_numeric(self, value: int) -> bool:
        """Submit numeric input (X cost, etc.)."""
        try:
            resp = self._send_safe({"action": "submit_numeric", "value": value})
            if resp.get("ok"):
                logger.info(f"GRE bridge submitted numeric: {value}")
                return True
            logger.warning(f"GRE bridge submit_numeric failed: {resp.get('error')}")
        except GREBridgeError as e:
            logger.warning(f"GRE bridge submit_numeric error: {e}")
        return False

    def submit_x(self, value: int) -> bool:
        """Submit an X-cost value via the CastingTimeOption_NumericInputRequest.

        Sends the submit_x pipe command which finds the
        CastingTimeOption_NumericInputRequest child in the pending
        CastingTimeOptionRequest and calls SubmitX(value) on it.

        Also accepts standalone NumericInputRequest as a fallback
        (older plugin paths).

        Fail-closed: returns False if the plugin responds with an
        error (e.g. no numeric child present), or on communication
        failure.
        """
        try:
            resp = self._send_safe({"action": "submit_x", "value": value})
            if resp.get("ok"):
                self.invalidate_game_state_cache()
                logger.info(f"GRE bridge submitted X value: {value} (type={resp.get('submitted_type', '?')})")
                return True
            logger.warning(f"GRE bridge submit_x failed: {resp.get('error')}")
        except GREBridgeError as e:
            logger.warning(f"GRE bridge submit_x error: {e}")
        return False

    def submit_targets(self, target_instance_id: int | list[int]) -> bool:
        """Submit target selection by instance ID(s).

        Accepts a single instance id or a list — one per TargetSelection
        slot for multi-target requests (e.g. an Aura that enchants your
        creature and exiles an opponent's permanent). ``target_instance_id``
        (first id) is kept for older plugin builds; ``target_instance_ids``
        carries the full per-slot list for plugins that understand it.
        """
        if isinstance(target_instance_id, (list, tuple, set)):
            ids = [int(x) for x in target_instance_id if x]
        else:
            ids = [int(target_instance_id)] if target_instance_id else []
        can_commit_empty = self._adapter_plays or (
            self._mac_adapter is not None
            and callable(getattr(self._mac_adapter, "handles", None))
            and self._mac_adapter.handles(
                {
                    "action": "submit_targets",
                    "target_instance_id": None,
                    "target_instance_ids": [],
                }
            )
        )
        if not ids and not (target_instance_id == [] and can_commit_empty):
            # An explicit empty list commits an "up to N" request with no
            # (more) targets. Only the reflection adapter (native Mac/Android
            # or BepInEx with reflect-1) does that; a raw BepInEx pipe fills
            # each slot with its first legal target when given no ids, which
            # could aim a stun at our own creature.
            logger.warning("GRE bridge submit_targets: no target ids given")
            return False
        # Set when the adapter found the request already answered (the
        # player's click spent its OnSubmit first); the autopilot yields.
        self.last_targets_answered_by_player = False
        try:
            # timeout=8: the plugin defers the SubmitTargetsReq commit until
            # the GRE round-trips the updated request (up to ~3s), so this
            # call legitimately outlives the default 5s pipe read timeout.
            resp = self._send_safe(
                {
                    "action": "submit_targets",
                    "target_instance_id": ids[0] if ids else None,
                    "target_instance_ids": ids,
                },
                timeout=8.0,
            )
            if resp.get("ok"):
                logger.info(f"GRE bridge submitted target(s): instance_ids={ids}")
                return True
            self.last_targets_answered_by_player = resp.get("already_answered") is True
            logger.warning(f"GRE bridge submit_targets failed: {resp.get('error')}")
        except GREBridgeError as e:
            logger.warning(f"GRE bridge submit_targets error: {e}")
        return False

    # -------------------------------------------------------------------
    # Coverage expansion: full BaseUserRequest family handlers
    # -------------------------------------------------------------------

    def submit_assign_damage(self, assigners: list[dict[str, Any]]) -> bool:
        """Submit combat damage assignments.

        assigners: [{"instanceId": <attacker>,
                     "assignments": [{"instanceId": <receiver>, "damage": <int>}, ...]}, ...]
        """
        try:
            resp = self._send_safe({"action": "submit_assign_damage", "assigners": assigners})
            if resp.get("ok"):
                logger.info(f"GRE bridge submitted assign_damage: {resp.get('assigner_count')} assigners")
                return True
            logger.warning(f"GRE bridge submit_assign_damage failed: {resp.get('error')}")
        except GREBridgeError as e:
            logger.warning(f"GRE bridge submit_assign_damage error: {e}")
        return False

    def submit_distribution(self, distributions: dict[int, int]) -> bool:
        """Submit a distribution decision (e.g. divide N counters among targets).

        distributions: {target_instance_id: amount, ...}
        """
        try:
            payload = {str(k): int(v) for k, v in distributions.items()}
            resp = self._send_safe({"action": "submit_distribution", "distributions": payload})
            if resp.get("ok"):
                logger.info(f"GRE bridge submitted distribution: {resp.get('target_count')} targets")
                return True
            logger.warning(f"GRE bridge submit_distribution failed: {resp.get('error')}")
        except GREBridgeError as e:
            logger.warning(f"GRE bridge submit_distribution error: {e}")
        return False

    def submit_order(self, ids: list[int] | None = None) -> bool:
        """Submit a stack/library ordering decision.

        ids: ordered list of instance IDs. None = submit current order as-is.
        """
        try:
            payload: dict[str, Any] = {"action": "submit_order"}
            if ids is not None:
                payload["ids"] = list(ids)
            resp = self._send_safe(payload)
            if resp.get("ok"):
                logger.info(f"GRE bridge submitted order: {resp.get('count')} ids")
                return True
            logger.warning(f"GRE bridge submit_order failed: {resp.get('error')}")
        except GREBridgeError as e:
            logger.warning(f"GRE bridge submit_order error: {e}")
        return False

    def submit_select_replacement(
        self,
        index: int = 0,
        decline: bool = False,
    ) -> bool:
        """Submit replacement-effect choice (or decline if optional)."""
        try:
            payload: dict[str, Any] = {"action": "submit_select_replacement"}
            if decline:
                payload["decline"] = True
            else:
                payload["index"] = int(index)
            resp = self._send_safe(payload)
            if resp.get("ok"):
                if resp.get("declined"):
                    logger.info("GRE bridge submitted select_replacement: declined")
                else:
                    logger.info(f"GRE bridge submitted select_replacement: index {resp.get('index')}")
                return True
            logger.warning(f"GRE bridge submit_select_replacement failed: {resp.get('error')}")
        except GREBridgeError as e:
            logger.warning(f"GRE bridge submit_select_replacement error: {e}")
        return False

    def submit_select_counters(self, pairs: list[dict[str, Any]]) -> bool:
        """Submit counter selection.

        pairs: [{"counterType": "<name>", "amount": <int>, "instanceId": <int?>}, ...]
        """
        try:
            resp = self._send_safe({"action": "submit_select_counters", "pairs": pairs})
            if resp.get("ok"):
                logger.info(f"GRE bridge submitted select_counters: {resp.get('pair_count')} pairs")
                return True
            logger.warning(f"GRE bridge submit_select_counters failed: {resp.get('error')}")
        except GREBridgeError as e:
            logger.warning(f"GRE bridge submit_select_counters error: {e}")
        return False

    def submit_string_input(self, value: str) -> bool:
        """Submit a string input (e.g. naming a card)."""
        try:
            resp = self._send_safe({"action": "submit_string_input", "value": str(value)})
            if resp.get("ok"):
                logger.info(f"GRE bridge submitted string_input: '{value}'")
                return True
            logger.warning(f"GRE bridge submit_string_input failed: {resp.get('error')}")
        except GREBridgeError as e:
            logger.warning(f"GRE bridge submit_string_input error: {e}")
        return False

    def submit_intermission(self, option: str) -> bool:
        """Submit intermission decision (NextGameReq, ConcedeReq, etc.).

        option: ClientMessageType enum name as string.
        """
        try:
            resp = self._send_safe({"action": "submit_intermission", "option": option})
            if resp.get("ok"):
                logger.info(f"GRE bridge submitted intermission: {option}")
                return True
            logger.warning(f"GRE bridge submit_intermission failed: {resp.get('error')}")
        except GREBridgeError as e:
            logger.warning(f"GRE bridge submit_intermission error: {e}")
        return False

    def submit_gather(self, gatherings: list[dict[str, int]]) -> bool:
        """Submit gather request (per-target instance/amount pairs).

        gatherings: [{"instanceId": <int>, "amount": <int>}, ...]
        """
        try:
            resp = self._send_safe({"action": "submit_gather", "gatherings": gatherings})
            if resp.get("ok"):
                logger.info(f"GRE bridge submitted gather: {resp.get('count')} entries")
                return True
            logger.warning(f"GRE bridge submit_gather failed: {resp.get('error')}")
        except GREBridgeError as e:
            logger.warning(f"GRE bridge submit_gather error: {e}")
        return False

    def submit_auto_tap(self, solution_index: int = 0) -> bool:
        """Submit an auto-tap solution by index (default = first)."""
        try:
            resp = self._send_safe(
                {
                    "action": "submit_auto_tap",
                    "solution_index": int(solution_index),
                }
            )
            if resp.get("ok"):
                logger.info(f"GRE bridge submitted auto_tap: index {solution_index}")
                return True
            logger.warning(f"GRE bridge submit_auto_tap failed: {resp.get('error')}")
        except GREBridgeError as e:
            logger.warning(f"GRE bridge submit_auto_tap error: {e}")
        return False

    # The CLR enum names (Wotc.Mtgo.Gre.External.Messaging.ManaColor.Red), not
    # the protobuf ones Player.log prints ("ManaColor_Red"): the plugin's
    # Enum.TryParse and the Mac adapter's IL2CPP enum names both read "Red".
    # 2026-10-19 11:17:34: "Instance 283 cannot make ManaColor_Red" for a
    # Mountain — every manual mana payment failed and the cast was cancelled.
    _MANA_COLOR_NAMES = {
        "W": "White",
        "U": "Blue",
        "B": "Black",
        "R": "Red",
        "G": "Green",
        "C": "Colorless",
    }

    def submit_payment_action(self, instance_id: int, ability_grp_id: int, color: str) -> bool:
        """Activate one mana ability of a PayCostsRequest that has no Auto Pay,
        making ``color`` (W/U/B/R/G/C); the server asks again for what is left."""
        try:
            resp = self._send_safe(
                {
                    "action": "submit_payment_action",
                    "instance_id": int(instance_id),
                    "ability_grp_id": int(ability_grp_id),
                    "color": self._MANA_COLOR_NAMES.get(color, color),
                }
            )
            if resp.get("ok"):
                logger.info(f"GRE bridge paid one mana: {color} from instance {instance_id}")
                return True
            logger.warning(f"GRE bridge submit_payment_action failed: {resp.get('error')}")
        except GREBridgeError as e:
            logger.warning(f"GRE bridge submit_payment_action error: {e}")
        return False

    def submit_select_from_groups(self, groups: list[dict[str, Any]]) -> bool:
        """Submit select-from-groups request.

        groups: [{"ids": [<int>, ...], "groupId": <int?>}, ...]
        """
        try:
            resp = self._send_safe({"action": "submit_select_from_groups", "groups": groups})
            if resp.get("ok"):
                logger.info(f"GRE bridge submitted select_from_groups: {resp.get('group_count')} groups")
                return True
            logger.warning(f"GRE bridge submit_select_from_groups failed: {resp.get('error')}")
        except GREBridgeError as e:
            logger.warning(f"GRE bridge submit_select_from_groups error: {e}")
        return False

    def submit_select_n_group(
        self,
        ids: list[int] | None = None,
        single_id: int | None = None,
    ) -> bool:
        """Submit a select-N-group request. Provide `ids` (list) or `single_id`."""
        try:
            payload: dict[str, Any] = {"action": "submit_select_n_group"}
            if ids is not None:
                payload["ids"] = list(ids)
            elif single_id is not None:
                payload["id"] = int(single_id)
            else:
                logger.warning("submit_select_n_group: must provide ids or single_id")
                return False
            resp = self._send_safe(payload)
            if resp.get("ok"):
                logger.info(f"GRE bridge submitted select_n_group: {resp}")
                return True
            logger.warning(f"GRE bridge submit_select_n_group failed: {resp.get('error')}")
        except GREBridgeError as e:
            logger.warning(f"GRE bridge submit_select_n_group error: {e}")
        return False

    def submit_search_from_groups(
        self,
        zone: int | None = None,
        groups: list[dict[str, Any]] | None = None,
    ) -> bool:
        """Submit search-from-groups (pick a zone, or pick groups within one)."""
        try:
            payload: dict[str, Any] = {"action": "submit_search_from_groups"}
            if zone is not None:
                payload["zone"] = int(zone)
            elif groups is not None:
                payload["groups"] = groups
            else:
                logger.warning("submit_search_from_groups: must provide zone or groups")
                return False
            resp = self._send_safe(payload)
            if resp.get("ok"):
                logger.info(f"GRE bridge submitted search_from_groups: {resp}")
                return True
            logger.warning(f"GRE bridge submit_search_from_groups failed: {resp.get('error')}")
        except GREBridgeError as e:
            logger.warning(f"GRE bridge submit_search_from_groups error: {e}")
        return False

    def submit_casting_mana_type(self, colors: list[str]) -> bool:
        """Submit casting-time mana-type selection (one ManaColor name per inner request)."""
        try:
            resp = self._send_safe({"action": "submit_casting_mana_type", "colors": list(colors)})
            if resp.get("ok"):
                logger.info(f"GRE bridge submitted casting_mana_type: {colors}")
                return True
            logger.warning(f"GRE bridge submit_casting_mana_type failed: {resp.get('error')}")
        except GREBridgeError as e:
            logger.warning(f"GRE bridge submit_casting_mana_type error: {e}")
        return False

    def auto_respond(self) -> bool:
        """Send AutoRespond on whatever request is currently pending.

        This is MTGA's built-in "do the default" response — works for ANY
        request type. Use as a universal fallback when we can't handle a
        specific request type (pay costs, X values, casting options, etc.).
        """
        try:
            resp = self._send_safe({"action": "auto_respond"})
            if resp.get("ok"):
                logger.info(f"GRE bridge auto_respond: {resp.get('request_class', '?')}")
                return True
            logger.warning(f"GRE bridge auto_respond failed: {resp.get('error')}")
        except GREBridgeError as e:
            logger.warning(f"GRE bridge auto_respond error: {e}")
        return False

    def cancel_action(
        self,
        *,
        expected_request_id: tuple[int, int] | None = None,
        require_cancel: bool = False,
    ) -> bool:
        """Cancel the current pending action (undo cast/activation or AllowCancel_Continue decline).

        Only cancels when the request has CanCancel=true (e.g. PayCostsRequest
        with AllowCancel_Abort or SelectNRequest with AllowCancel_Continue).
        Falls back to AutoRespond if cancel not allowed unless ``require_cancel=True``.
        """
        try:
            command: dict[str, Any] = {"action": "cancel_action"}
            if expected_request_id is not None:
                command["expected_game_state_id"] = int(expected_request_id[0])
                command["expected_msg_id"] = int(expected_request_id[1])
            if require_cancel:
                command["require_cancel"] = True
            resp = self._send_safe(command)
            if resp.get("ok"):
                self.invalidate_game_state_cache()
                cancelled = bool(resp.get("cancelled", False))
                logger.info(
                    f"GRE bridge cancel_action: cancelled={cancelled}, {resp.get('request_class', '?')}"
                )
                if require_cancel and not cancelled:
                    logger.warning("GRE bridge cancel_action did not cancel cleanly (cancelled=False)")
                    return False
                return True
            logger.warning(f"GRE bridge cancel_action failed: {resp.get('error')}")
        except GREBridgeError as e:
            logger.warning(f"GRE bridge cancel_action error: {e}")
        return False

    @property
    def concede_supported(self) -> bool:
        """The connected client can concede: the native library's adapter, or a
        BepInEx plugin at CONCEDE_PLUGIN_VERSION or later (the bundled 0.6.3
        DLL has no concede command)."""
        if not self._connected or self._concede_unsupported:
            return False
        if self._adapter_plays:
            return True
        return _version_tuple(self.plugin_version) >= _version_tuple(CONCEDE_PLUGIN_VERSION)

    def concede(
        self,
        *,
        expected_match_id: str | None = None,
        expected_turn: int | None = None,
        expected_game_number: int | None = None,
    ) -> dict[str, Any]:
        """Concede the current game the way Arena's own Concede button does.

        The client runs ``MatchManager.GreInterface.ConcedeGame()`` (a
        ConcedeReq with game scope), which needs no pending request. The
        plugin refuses unless a game is in play, and unless it is still the
        expected match/game/turn when given; a live turn still behind the
        expected one is waited for (bounded by ``expires_in_ms``).

        Sent exactly once: unlike ``_send_safe`` there is no reconnect-and-
        resend, which could queue a second ConcedeReq. Returns the plugin's
        response; ``outcome_unknown`` is set when the pipe failed after the
        command may have been sent, and ``unsupported`` when the plugin is too
        old to know the command.
        """
        if not self._connected and not self.connect():
            return {"ok": False, "error": "GRE bridge not connected"}
        # The plugin refuses a concede that waited longer than this for MTGA's
        # main thread: below this method's 5 s read timeout, so a late one can
        # never land after we reported "outcome unknown".
        cmd: dict[str, Any] = {"action": "concede", "scope": "game", "expires_in_ms": CONCEDE_EXPIRES_MS}
        if expected_match_id:
            cmd["expected_match_id"] = str(expected_match_id)
        if expected_turn:
            cmd["expected_turn"] = int(expected_turn)
        if expected_game_number:
            cmd["expected_game_number"] = int(expected_game_number)
        logger.warning(f"GRE bridge: sending concede {cmd}")
        try:
            resp = self._send_command(cmd, timeout=5.0)
        except GREBridgeError as e:
            logger.warning(f"GRE bridge concede error (outcome unknown, not retrying): {e}")
            return {"ok": False, "outcome_unknown": True, "error": str(e)}
        finally:
            self.invalidate_game_state_cache()
        if resp.get("ok"):
            logger.warning(f"GRE bridge conceded the game: {resp}")
            return resp
        error = str(resp.get("error") or "")
        if "Unknown action" in error:
            self._concede_unsupported = True
            resp = {**resp, "unsupported": True}
        logger.warning(f"GRE bridge concede refused: {error or resp}")
        return resp

    @property
    def emote_supported(self) -> bool:
        """The connected client can send an emote: the native library's adapter, or a
        BepInEx plugin at EMOTE_PLUGIN_VERSION or later."""
        if not self._connected or getattr(self, "_emote_unsupported", False):
            return False
        if self._adapter_plays:
            return True
        return _version_tuple(self.plugin_version) >= _version_tuple(EMOTE_PLUGIN_VERSION)

    @property
    def reply_emotes_supported(self) -> bool:
        return self.emote_supported and (
            self._adapter_plays or _version_tuple(self.plugin_version) >= _version_tuple("0.7.5")
        )

    def send_emote(
        self,
        kind: str = "oops",
        *,
        expected_match_id: str | None = None,
        expected_turn: int | None = None,
        expected_game_number: int | None = None,
        timeout: float = 5.0,
    ) -> dict[str, Any]:
        """Send one of Arena's emotes to the opponent, as a click on the emote wheel does.

        The client refuses unless a game is in play in the duel scene, the
        emote is on this deck's wheel, and it is still the expected
        match/game/turn when given. Sent exactly once (no reconnect-and-resend,
        which could send it twice) and never raises: ``outcome_unknown`` is
        set when the pipe failed after the command may have gone out, and
        ``unsupported`` when the connected client has no emote command. Call
        it off the coaching loop: the native bridge takes up to three batches.
        """
        sent = False
        try:
            kind = str(kind or "").strip().lower()
            if kind not in EMOTE_KINDS:
                return {"ok": False, "error": f"Unsupported emote: {kind or '?'}"}
            if not self._connected and not self.connect():
                return {"ok": False, "error": "GRE bridge not connected"}
            if not self.emote_supported:
                return {"ok": False, "unsupported": True, "error": "This bridge can't send emotes"}
            cmd: dict[str, Any] = {"action": "send_emote", "emote": kind, "expires_in_ms": EMOTE_EXPIRES_MS}
            if expected_match_id:
                cmd["expected_match_id"] = str(expected_match_id)
            if expected_turn:
                cmd["expected_turn"] = int(expected_turn)
            if expected_game_number:
                cmd["expected_game_number"] = int(expected_game_number)
            logger.info(f"GRE bridge: sending emote {cmd}")
            sent = True
            try:
                resp = self._send_command(cmd, timeout=timeout)
            except GREBridgeError as e:
                logger.warning(f"GRE bridge emote error (outcome unknown, not retrying): {e}")
                return {"ok": False, "outcome_unknown": True, "error": str(e)}
            if not isinstance(resp, dict):
                return {"ok": False, "outcome_unknown": True, "error": f"Unexpected emote response: {resp!r}"}
            if resp.get("ok"):
                logger.info(f"GRE bridge sent emote: {resp}")
                return resp
            error = str(resp.get("error") or "")
            if "Unknown action" in error or resp.get("unsupported"):
                self._emote_unsupported = True
                resp = {**resp, "unsupported": True}
            logger.info(f"GRE bridge emote refused: {error or resp}")
            return resp
        except Exception as e:  # never raise into the caller
            logger.warning(f"GRE bridge emote failed: {e}", exc_info=True)
            return {"ok": False, "outcome_unknown": sent, "error": str(e)}

    # -------------------------------------------------------------------
    # Phase 2: new game state commands
    # -------------------------------------------------------------------

    def invalidate_game_state_cache(self) -> None:
        """Clear cached game state snapshot so the next query fetches fresh state."""
        self._cached_game_state = None
        self._cached_game_state_time = 0.0

    def get_game_state(self, force: bool = False) -> dict[str, Any] | None:
        """Get full game state directly from MTGA's MtgGameState.

        Returns the complete game state including zones, cards, players,
        turn info, combat, timers, and designations — bypassing log parsing.

        Returns None if not connected or game not active.
        """
        now = time.monotonic()
        if self._connected and not force and self._cached_game_state is not None:
            if now - self._cached_game_state_time < self._GAME_STATE_CACHE_TTL:
                return self._cached_game_state

        generation = getattr(self, "connection_generation", 0)
        try:
            resp = self._send_safe({"action": "get_game_state"})
            if generation != getattr(self, "connection_generation", 0):
                return None
            if resp.get("ok"):
                zones = resp.get("zones")
                if "zones" not in resp:
                    cacheable = True
                elif isinstance(zones, dict) and isinstance(zones.get("battlefield"), dict):
                    bf = zones["battlefield"]
                    total = bf.get("total_count")
                    cards = bf.get("cards")
                    visible = sum(isinstance(card, dict) for card in cards) if isinstance(cards, list) else 0
                    cacheable = not (type(total) is int and total > visible)
                else:
                    cacheable = False
                if cacheable:
                    self._cached_game_state = resp
                    self._cached_game_state_time = now
                return resp
            else:
                logger.debug(f"get_game_state: {resp.get('error')}")
                return None
        except GREBridgeError as e:
            logger.debug(f"get_game_state error: {e}")
            return None

    def get_deck_editor(self) -> dict[str, Any] | None:
        """Read the native limited editor without changing or saving the deck."""
        if not self._mac_adapter:
            return None
        now = time.monotonic()
        if now - getattr(self, "_deck_editor_read_at", 0.0) < 1.0:
            return getattr(self, "_deck_editor_snapshot", None)
        self._deck_editor_read_at = now
        self._deck_editor_snapshot = None
        try:
            response = self._send_safe({"action": "get_deck_editor"})
            if response.get("ok"):
                self._deck_editor_snapshot = response
        except GREBridgeError as exc:
            logger.debug("get_deck_editor: %s", exc)
        return self._deck_editor_snapshot

    def draft_command(self, action: str, timeout: float | None = 8.0, **fields: Any) -> dict[str, Any]:
        """Limited-event hands on the Mac bridge (see mac_bridge_adapter draft events).

        Actions: get_screen, get_draft_state, submit_draft_pick, get_limited_pool,
        set_limited_deck, submit_limited_deck, get_event_page, event_play, go_to_event,
        finish_sealed_open.
        Never raises; failures come back as {"ok": False, "error": ...}.
        """
        try:
            return self._send_safe({"action": action, **fields}, timeout=timeout)
        except GREBridgeError as exc:
            return {"ok": False, "error": str(exc)}

    def get_draft_state(self) -> dict[str, Any] | None:
        """Get draft state directly from DraftContentController via MTGA bridge.

        Returns draft mode, pack info, pick info, and picked cards.
        Returns None if not connected or draft not active.
        """
        try:
            resp = self._send_safe({"action": "get_draft_state"})
            if resp.get("ok"):
                return resp
            else:
                logger.debug(f"get_draft_state: {resp.get('error')}")
                return None
        except GREBridgeError as e:
            logger.debug(f"get_draft_state error: {e}")
            return None

    def get_card_positions(self) -> dict[str, Any] | None:
        """Get on-screen rectangles for every visible card in the current match.

        Queries the BepInEx plugin which walks Unity's DuelScene_CDC objects,
        projects each card's collider bounds through MainCamera.WorldToScreenPoint,
        and returns a per-card screen rectangle (top-left origin, matching
        Windows/PySide convention).

        Returns a dict like:
            {
                "ok": True,
                "screen_w": 1920,
                "screen_h": 1080,
                "count": 22,
                "cards": [
                    {
                        "instance_id": 12345,
                        "grp_id": 87654,
                        "zone": "Hand",
                        "x": 820, "y": 920, "w": 120, "h": 168,
                        "nx": 0.427, "ny": 0.852, "nw": 0.063, "nh": 0.156
                    },
                    ...
                ]
            }

        Returns None if the bridge is not connected or a match is not active.
        """
        try:
            resp = self._send_safe({"action": "get_card_positions"})
            if resp.get("ok"):
                return resp
            logger.debug(f"get_card_positions: {resp.get('error')}")
            return None
        except GREBridgeError as e:
            logger.debug(f"get_card_positions error: {e}")
            return None

    def get_timer_state(self) -> dict[str, Any] | None:
        """Get timer/chess clock state from the game.

        Returns per-player timer info including time remaining,
        timer type, and running state.
        """
        try:
            resp = self._send_safe({"action": "get_timer_state"})
            if resp.get("ok"):
                return resp
            else:
                logger.debug(f"get_timer_state: {resp.get('error')}")
                return None
        except GREBridgeError as e:
            logger.debug(f"get_timer_state error: {e}")
            return None

    def get_match_info(self) -> dict[str, Any] | None:
        """Get match metadata (game number, format, stage, etc.).

        Returns match-level info not available from individual GRE messages.
        """
        try:
            resp = self._send_safe({"action": "get_match_info"})
            if resp.get("ok"):
                return resp
            else:
                logger.debug(f"get_match_info: {resp.get('error')}")
                return None
        except GREBridgeError as e:
            logger.debug(f"get_match_info error: {e}")
            return None

    # -------------------------------------------------------------------
    # Phase 3: Replay recording commands
    # -------------------------------------------------------------------

    def enable_replay(self, replay_name: str = "mtgacoach") -> dict[str, Any] | None:
        """Enable MTGA's built-in replay recording.

        Replays are saved as .rply files (line-delimited JSON with timestamps).
        """
        if self._adapter_plays:
            return None  # native reflection adapter has no replay handlers
        try:
            cmd = {"action": "enable_replay", "replay_name": replay_name}
            resp = self._send_safe(cmd)
            if resp.get("ok"):
                logger.info(f"Replay recording enabled: {resp.get('replay_folder')}")
                return resp
            else:
                logger.warning(f"enable_replay failed: {resp.get('error')}")
                return None
        except GREBridgeError as e:
            logger.debug(f"enable_replay error: {e}")
            return None

    def disable_replay(self) -> bool:
        """Disable replay recording."""
        if self._adapter_plays:
            return False
        try:
            resp = self._send_safe({"action": "disable_replay"})
            return resp.get("ok", False)
        except GREBridgeError:
            return False

    def get_replay_status(self) -> dict[str, Any] | None:
        """Check if replay recording is active and get current status."""
        if self._adapter_plays:
            return None
        try:
            resp = self._send_safe({"action": "get_replay_status"})
            if resp.get("ok"):
                return resp
            return None
        except GREBridgeError:
            return None

    def list_replays(self) -> dict[str, Any] | None:
        """List available replay files (most recent first, max 50)."""
        if self._adapter_plays:
            return None
        try:
            resp = self._send_safe({"action": "list_replays"})
            if resp.get("ok"):
                return resp
            return None
        except GREBridgeError:
            return None

    # -------------------------------------------------------------------
    # Matching logic
    # -------------------------------------------------------------------

    @staticmethod
    def _find_matching_action(
        actions: list[dict],
        action_type: str,
        grp_id: int,
        instance_id: int,
        ability_grp_id: int,
    ) -> int | None:
        """Find the best matching action index.

        Scoring:
        - action_type match is required
        - a requested ability_grp_id is required: another ability of the
          same permanent is a different action, not a close match
        - Each additional field match adds 1 to score
        - Returns index of highest-scoring action, or None
        - Activations tied for best that are *different* abilities are
          ambiguous: returns None rather than submitting the first one
        """
        # Normalize action_type: accept both "Cast" and "ActionType_Cast"
        at_normalized = action_type
        if not at_normalized.startswith("ActionType_"):
            # Also accept the short form from protobuf enum
            pass  # The plugin returns enum names like "Cast", "Play", "Pass"

        best_idx = None
        best_score = -1
        tied_abilities: set[int] = set()

        for idx, act in enumerate(actions):
            act_type = act.get("actionType", "")

            # Match action type (handle both "Cast" and "ActionType_Cast")
            if (
                act_type != at_normalized
                and f"ActionType_{act_type}" != at_normalized
                and act_type != f"ActionType_{at_normalized}"
            ):
                # Try removing prefix
                act_short = act_type.replace("ActionType_", "")
                at_short = at_normalized.replace("ActionType_", "")
                if act_short != at_short:
                    continue

            if ability_grp_id and act.get("abilityGrpId") != ability_grp_id:
                continue

            score = 0

            if grp_id and act.get("grpId") == grp_id:
                score += 1
            if instance_id and act.get("instanceId") == instance_id:
                score += 1
            if ability_grp_id:
                score += 1

            ability = int(act.get("abilityGrpId") or 0)
            if score > best_score:
                best_score = score
                best_idx = idx
                tied_abilities = {ability}
            elif score == best_score:
                tied_abilities.add(ability)

        if (
            best_idx is not None
            and len(tied_abilities) > 1
            and at_normalized.replace("ActionType_", "").lower() == "activate"
        ):
            logger.warning(
                "Refusing ambiguous %s match (grpId=%s instanceId=%s): abilities %s tie",
                action_type,
                grp_id,
                instance_id,
                sorted(tied_abilities),
            )
            return None
        return best_idx


# -------------------------------------------------------------------
# Bridge request type → decision_context type mapping
# -------------------------------------------------------------------

# Maps Plugin.cs request.Type.ToString() values to the decision_context
# "type" strings that coach.py _format_decision_lines() already handles.
_BRIDGE_REQUEST_TO_DECISION_TYPE: dict[str, str] = {
    "ActionsAvailable": "actions_available",
    "ActionsAvailableReq": "actions_available",
    "ActionsAvailableRequest": "actions_available",
    "SelectTargets": "target_selection",
    "SelectTargetsReq": "target_selection",
    "SelectTargetsRequest": "target_selection",
    "SubmitDeck": "sideboard",
    "SubmitDeckReq": "sideboard",
    "SubmitDeckRequest": "sideboard",
    "Mulligan": "mulligan",
    "MulliganReq": "mulligan",
    "MulliganRequest": "mulligan",
    "Group": "group_selection",
    "GroupReq": "group_selection",
    "GroupRequest": "group_selection",
    "GroupOption": "modal_choice",
    "GroupOptionReq": "modal_choice",
    "GroupOptionRequest": "modal_choice",
    "DeclareAttackers": "declare_attackers",
    "DeclareAttackersReq": "declare_attackers",
    "DeclareAttackersRequest": "declare_attackers",
    "DeclareBlockers": "declare_blockers",
    "DeclareBlockersReq": "declare_blockers",
    "DeclareBlockersRequest": "declare_blockers",
    "Search": "search",
    "SearchReq": "search",
    "SearchRequest": "search",
    "Distribution": "distribution",
    "DistributionReq": "distribution",
    "DistributionRequest": "distribution",
    "NumericInput": "numeric_input",
    "NumericInputReq": "numeric_input",
    "NumericInputRequest": "numeric_input",
    "Prompt": "prompt",
    "PromptReq": "prompt",
    "PromptRequest": "prompt",
    "PayCosts": "pay_costs",
    "PayCostsReq": "pay_costs",
    "PayCostsRequest": "pay_costs",
    "AssignDamage": "assign_damage",
    "AssignDamageReq": "assign_damage",
    "AssignDamageRequest": "assign_damage",
    "OrderCombatDamage": "order_combat_damage",
    "OrderCombatDamageReq": "order_combat_damage",
    "OrderCombatDamageRequest": "order_combat_damage",
    "SelectN": "selection_generic",
    "SelectNReq": "selection_generic",
    "SelectNRequest": "selection_generic",
    "ChooseStartingPlayer": "choose_starting_player",
    "ChooseStartingPlayerReq": "choose_starting_player",
    "ChooseStartingPlayerRequest": "choose_starting_player",
    "SelectReplacement": "select_replacement",
    "SelectReplacementReq": "select_replacement",
    "SelectReplacementRequest": "select_replacement",
    "SelectCounters": "select_counters",
    "SelectCountersReq": "select_counters",
    "SelectCountersRequest": "select_counters",
    "Order": "order_triggers",
    "OrderReq": "order_triggers",
    "OrderRequest": "order_triggers",
    "OrderTriggers": "order_triggers",
    "OrderTriggersReq": "order_triggers",
    "OrderTriggersRequest": "order_triggers",
    "OptionalActionMessage": "optional_action",
    "OptionalActionMessageRequest": "optional_action",
    "OptionalActionMessageReq": "optional_action",
    "OptionalAction": "optional_action",
    "OptionalActionRequest": "optional_action",
    "OptionalActionReq": "optional_action",
    "CastingTimeOptions": "casting_time_options",
    "CastingTimeOptionsReq": "casting_time_options",
    "CastingTimeOptionRequest": "casting_time_options",
    "SelectNGroup": "select_n_group",
    "SelectNGroupReq": "select_n_group",
    "SelectNGroupRequest": "select_n_group",
    "SelectFromGroups": "select_from_groups",
    "SelectFromGroupsReq": "select_from_groups",
    "SelectFromGroupsRequest": "select_from_groups",
    "SearchFromGroups": "search_from_groups",
    "SearchFromGroupsReq": "search_from_groups",
    "SearchFromGroupsRequest": "search_from_groups",
    "Gather": "gather",
    "GatherReq": "gather",
    "GatherRequest": "gather",
    "RevealHand": "reveal_hand",
    "RevealHandReq": "reveal_hand",
    "RevealHandRequest": "reveal_hand",
}

# Reverse mapping for human-readable pending_decision labels
_BRIDGE_REQUEST_TO_LABEL: dict[str, str] = {
    "ActionsAvailable": "Action Required",
    "ActionsAvailableReq": "Action Required",
    "ActionsAvailableRequest": "Action Required",
    "SelectTargets": "Select Targets",
    "SelectTargetsReq": "Select Targets",
    "SelectTargetsRequest": "Select Targets",
    "SubmitDeck": "Sideboard",
    "SubmitDeckReq": "Sideboard",
    "SubmitDeckRequest": "Sideboard",
    "Mulligan": "Mulligan",
    "MulliganReq": "Mulligan",
    "MulliganRequest": "Mulligan",
    "Group": "Group Selection",
    "GroupReq": "Group Selection",
    "GroupRequest": "Group Selection",
    "GroupOption": "Choose Mode",
    "GroupOptionReq": "Choose Mode",
    "GroupOptionRequest": "Choose Mode",
    "DeclareAttackers": "Declare Attackers",
    "DeclareAttackersReq": "Declare Attackers",
    "DeclareAttackersRequest": "Declare Attackers",
    "DeclareBlockers": "Declare Blockers",
    "DeclareBlockersReq": "Declare Blockers",
    "DeclareBlockersRequest": "Declare Blockers",
    "Search": "Search Library",
    "SearchReq": "Search Library",
    "SearchRequest": "Search Library",
    "Distribution": "Distribute",
    "DistributionReq": "Distribute",
    "DistributionRequest": "Distribute",
    "NumericInput": "Choose Number",
    "NumericInputReq": "Choose Number",
    "NumericInputRequest": "Choose Number",
    "Prompt": "Prompt",
    "PromptReq": "Prompt",
    "PromptRequest": "Prompt",
    "PayCosts": "Pay Costs",
    "PayCostsReq": "Pay Costs",
    "PayCostsRequest": "Pay Costs",
    "AssignDamage": "Assign Damage",
    "AssignDamageReq": "Assign Damage",
    "AssignDamageRequest": "Assign Damage",
    "OrderCombatDamage": "Order Damage",
    "OrderCombatDamageReq": "Order Damage",
    "OrderCombatDamageRequest": "Order Damage",
    "SelectN": "Select Cards",
    "SelectNReq": "Select Cards",
    "SelectNRequest": "Select Cards",
    "ChooseStartingPlayer": "Play or Draw",
    "ChooseStartingPlayerReq": "Play or Draw",
    "ChooseStartingPlayerRequest": "Play or Draw",
    "SelectReplacement": "Order Replacement",
    "SelectReplacementReq": "Order Replacement",
    "SelectReplacementRequest": "Order Replacement",
    "SelectCounters": "Select Counters",
    "SelectCountersReq": "Select Counters",
    "SelectCountersRequest": "Select Counters",
    "Order": "Order Triggers",
    "OrderReq": "Order Triggers",
    "OrderRequest": "Order Triggers",
    "OrderTriggers": "Order Triggers",
    "OrderTriggersReq": "Order Triggers",
    "OrderTriggersRequest": "Order Triggers",
    "OptionalActionMessage": "Optional Action",
    "OptionalActionMessageRequest": "Optional Action",
    "OptionalActionMessageReq": "Optional Action",
    "OptionalAction": "Optional Action",
    "OptionalActionRequest": "Optional Action",
    "OptionalActionReq": "Optional Action",
    "CastingTimeOptions": "Casting Option",
    "CastingTimeOptionsReq": "Casting Option",
    "CastingTimeOptionRequest": "Casting Option",
    "SelectNGroup": "Select From Group",
    "SelectNGroupReq": "Select From Group",
    "SelectNGroupRequest": "Select From Group",
    "SelectFromGroups": "Select From Groups",
    "SelectFromGroupsReq": "Select From Groups",
    "SelectFromGroupsRequest": "Select From Groups",
    "SearchFromGroups": "Search From Groups",
    "SearchFromGroupsReq": "Search From Groups",
    "SearchFromGroupsRequest": "Search From Groups",
    "Gather": "Gather",
    "GatherReq": "Gather",
    "GatherRequest": "Gather",
    "RevealHand": "Reveal Hand",
    "RevealHandReq": "Reveal Hand",
    "RevealHandRequest": "Reveal Hand",
}

_ACTIONS_AVAILABLE_BRIDGE_REQUESTS = {
    "ActionsAvailable",
    "ActionsAvailableReq",
    "ActionsAvailableRequest",
}

_INTERMISSION_BRIDGE_REQUESTS = {
    "Intermission",
    "IntermissionReq",
    "IntermissionRequest",
}

_NON_ACTIONABLE_BRIDGE_REQUESTS = _INTERMISSION_BRIDGE_REQUESTS

# Tracks the last logged (from, to) pair for pending_decision overrides
# so the poll loop (~4 Hz) only emits one INFO line per transition.
_LAST_OVERRIDE_LOG: tuple[str, str] | None = None


def _get_bridge_decision_type(
    request_type: str | None,
    request_class: str | None = None,
) -> str | None:
    mapped = _BRIDGE_REQUEST_TO_DECISION_TYPE.get(request_type or "") or _BRIDGE_REQUEST_TO_DECISION_TYPE.get(
        request_class or ""
    )
    if mapped:
        return mapped
    if request_type or request_class:
        return UNMAPPED_INTERACTION_TYPE
    return None


def _get_bridge_request_label(
    request_type: str | None,
    request_class: str | None = None,
) -> str:
    if _get_bridge_decision_type(request_type, request_class) == UNMAPPED_INTERACTION_TYPE:
        return "Manual Required"
    return (
        _BRIDGE_REQUEST_TO_LABEL.get(request_type or "")
        or _BRIDGE_REQUEST_TO_LABEL.get(request_class or "")
        or request_type
        or request_class
        or "Unknown"
    )


def distribution_offer(poll):
    """A distribution's positive recipients and amount bounds, as offered by Arena."""
    targets = poll.get("distribution_target_ids")
    legal = poll.get("distribution_legal_ids")
    if not isinstance(targets, list) or not isinstance(legal, list):
        return None
    if any(type(iid) is not int or iid <= 0 for iid in (*targets, *legal)):
        return None
    bounds = {k: poll.get("distribution_" + k) for k in ("min", "max", "min_per", "max_per")}
    if any(type(n) is not int or not 0 <= n <= 0xFFFFFFFF for n in bounds.values()):
        return None
    if bounds["min"] > bounds["max"] or bounds["min_per"] > bounds["max_per"]:
        return None
    allowed = set(legal)
    return {"ids": [i for i in targets if i in allowed], **bounds}


def enrich_snapshot_from_pending_response(
    snapshot: dict[str, Any],
    poll: dict[str, Any] | None,
    *,
    bridge_connected: bool | None = None,
) -> None:
    """Overlay a raw get_pending_actions() response onto a snapshot dict.

    Composition wrapper. Each phase is its own helper so the cyclomatic
    complexity stays inside the function that actually needs it:

      1. _normalize_poll              — sanitize intermission/non-actionable
      2. _stamp_bridge_fields         — write _bridge_* fields onto snapshot
      3. _clear_snapshot_for_no_pending — fast-path when nothing's pending
      4. _apply_pending_decision_label — dedupe-aware label override
      5. _merge_decision_context_from_bridge — overlay bridge ctx + req tags
      6. _resolve_decision_context_type    — stale-vs-fresh type pick
      7. _refine_generic_selection_type    — promote generic → specific
    """
    if bridge_connected is not None:
        snapshot["_bridge_connected"] = bridge_connected

    if poll is None:
        return

    normalized = _normalize_poll(poll)
    is_intermission = normalized["is_intermission"]

    # Surface intermission as a durable signal so the coach loop can
    # detect end-of-match even after the request fields are zeroed out.
    snapshot["_bridge_in_intermission"] = is_intermission
    if is_intermission:
        snapshot["match_ended"] = True

    _stamp_bridge_fields(snapshot, poll, normalized)

    if not normalized["has_pending"]:
        _clear_snapshot_for_no_pending(snapshot, bridge_connected)
        return

    request_type = normalized["request_type"]
    request_class = normalized["request_class"]
    request_payload = normalized["request_payload"]
    bridge_decision_context = normalized["bridge_decision_context"]

    _apply_pending_decision_label(snapshot, request_type, request_class)
    if (
        request_type not in _ACTIONS_AVAILABLE_BRIDGE_REQUESTS
        and request_class not in _ACTIONS_AVAILABLE_BRIDGE_REQUESTS
    ):
        _drop_priority_window_actions(snapshot, request_type or request_class or "")

    decision_type = _get_bridge_decision_type(request_type, request_class)
    plugin_provided_type = bool(bridge_decision_context and bridge_decision_context.get("type"))
    existing_ctx = _merge_decision_context_from_bridge(
        snapshot,
        bridge_decision_context,
        request_type,
        request_class,
        request_payload=request_payload,
        source_instance_id=poll.get("source_instance_id"),
    )
    existing_ctx = _resolve_decision_context_type(existing_ctx, decision_type, plugin_provided_type)
    existing_ctx = _refine_generic_selection_type(
        snapshot,
        existing_ctx,
        request_payload,
        request_type,
        request_class,
        decision_type,
        poll=poll,
    )

    if decision_type == "distribution":
        # Refresh the offered IDs and limits even when a same-family log context survived.
        existing_ctx["distribution_offer"] = distribution_offer(poll)
    if existing_ctx:
        snapshot["decision_context"] = existing_ctx

    # Surface DeclareBlockers candidate data so the combat solver and the
    # advice prompt light up. The plugin sends an authoritative `blockers`
    # array (blockerInstanceId + the attackerInstanceIds each may block);
    # without this merge the bridge path leaves the snapshot with no attacker
    # flags and no legal_blocker_ids, so _format_block_combat / optimal_blocks
    # produce nothing and the coach can only give vague prose.
    _apply_bridge_blockers(snapshot, poll)
    _apply_bridge_attackers(snapshot, poll)


def _apply_bridge_attackers(snapshot: dict[str, Any], poll: dict[str, Any]) -> None:
    """Keep the live attack candidates even when log decision context was cleared."""
    request = str(poll.get("request_type") or poll.get("request_class") or "")
    if "DeclareAttack" not in request:
        return
    payload = poll.get("request_payload") or {}
    import sys

    from arenamcp.combat_targets import attack_request_needs_validation, merge_declare_attackers

    # Older Windows bridge payloads omit the readonly joint flags/collections.
    # Keep the refusal even if this poll also lost the individual attacker menu.
    marker = poll.get("attack_declaration_needs_validation")
    if marker or attack_request_needs_validation(
        payload, require_fields=sys.platform == "win32" and marker is not False
    ):
        snapshot["decision_context"] = {
            **(snapshot.get("decision_context") or {}),
            "attack_declaration_needs_validation": True,
        }
    raw_attackers = poll.get("attackers")
    if raw_attackers is None and isinstance(payload, dict):
        raw_attackers = merge_declare_attackers(payload) or None
    if not isinstance(raw_attackers, list):
        return
    attacker_ids = []
    for attacker in raw_attackers:
        if not isinstance(attacker, dict):
            continue
        try:
            instance_id = int(attacker.get("attackerInstanceId", attacker.get("instanceId", 0)))
        except (TypeError, ValueError):
            continue
        if instance_id > 0 and instance_id not in attacker_ids:
            attacker_ids.append(instance_id)
    names = {card.get("instance_id"): card.get("name") for card in snapshot.get("battlefield", [])}
    context = dict(snapshot.get("decision_context") or {})
    context.update(
        {
            "type": "declare_attackers",
            "raw_attackers": raw_attackers,
            "legal_attacker_ids": attacker_ids,
            "legal_attackers": [
                names.get(instance_id) or f"Creature {instance_id}" for instance_id in attacker_ids
            ],
        }
    )
    snapshot["decision_context"] = context


def _apply_bridge_blockers(snapshot: dict[str, Any], poll: dict[str, Any]) -> None:
    """Merge the plugin's DeclareBlockers `blockers` payload into the snapshot.

    Writes `raw_blockers` + `legal_blocker_ids` onto decision_context (the
    shape combat_solver.blocker_allowed_attackers_map / the autopilot block
    submitter already expect) and flags the GRE-authoritative attackers with
    `is_attacking=True` on the battlefield so _format_block_combat and
    optimal_blocks can enumerate the actual combat. Idempotent and defensive:
    a missing/empty `blockers` list is a no-op.
    """
    raw_blockers = poll.get("blockers")
    if not isinstance(raw_blockers, list) or not raw_blockers:
        return

    blocker_ids: list[int] = []
    attacker_ids: set[int] = set()
    for blk in raw_blockers:
        if not isinstance(blk, dict):
            continue
        bid = blk.get("blockerInstanceId", blk.get("instanceId"))
        try:
            if bid is not None:
                blocker_ids.append(int(bid))
        except (TypeError, ValueError):
            pass
        for aid in blk.get("attackerInstanceIds") or []:
            try:
                attacker_ids.add(int(aid))
            except (TypeError, ValueError):
                continue

    # Resolve blocker names paired 1:1 with legal_blocker_ids, so this matches
    # the log-path decision_context shape (gamestate.py), where names and ids
    # are parallel lists (len(names) == len(ids)).
    # Falls back to a stable per-id label when a name isn't on the battlefield
    # yet, so lengths always match and resolved names still map correctly.
    name_by_id: dict[int, str] = {}
    for card in snapshot.get("battlefield", []) or []:
        try:
            inst = int(card.get("instance_id") or 0)
        except (TypeError, ValueError):
            continue
        name = card.get("name") or card.get("modified_name") or ""
        if inst:
            name_by_id[inst] = name
    legal_blockers = [name_by_id.get(bid) or f"Creature {bid}" for bid in blocker_ids]

    ctx = dict(snapshot.get("decision_context") or {})
    ctx["raw_blockers"] = raw_blockers
    ctx["legal_blocker_ids"] = blocker_ids
    ctx["legal_blockers"] = legal_blockers
    if attacker_ids:
        ctx["attacker_ids"] = sorted(attacker_ids)
    snapshot["decision_context"] = ctx

    # Flag the attacking creatures so the existing combat machinery (which
    # keys off is_attacking) enumerates this combat instead of falling back to
    # the tapped-creature heuristic.
    if attacker_ids:
        for card in snapshot.get("battlefield", []) or []:
            try:
                inst = int(card.get("instance_id") or 0)
            except (TypeError, ValueError):
                continue
            if inst in attacker_ids:
                card["is_attacking"] = True


def _normalize_poll(poll: dict[str, Any]) -> dict[str, Any]:
    """Pull the request fields out of a poll, blanking out non-actionable ones.

    Returns a dict with normalized has_pending / request_type / request_class
    / actions / request_payload / bridge_decision_context plus an
    is_intermission flag (which stays True even after the actionable bits
    are zeroed, so the caller can mark match_ended).
    """
    has_pending = poll.get("has_pending", False)
    request_type = poll.get("request_type")
    request_class = poll.get("request_class")
    actions = poll.get("actions", [])
    request_payload = poll.get("request_payload")
    bridge_decision_context = poll.get("decision_context") or {}

    is_intermission = (request_type or "") in _INTERMISSION_BRIDGE_REQUESTS or (
        request_class or ""
    ) in _INTERMISSION_BRIDGE_REQUESTS
    if has_pending and _is_non_actionable_bridge_request(request_type, request_class):
        has_pending = False
        request_type = None
        request_class = None
        actions = []
        request_payload = None
        bridge_decision_context = {}

    return {
        "has_pending": has_pending,
        "request_type": request_type,
        "request_class": request_class,
        "actions": actions,
        "request_payload": request_payload,
        "bridge_decision_context": bridge_decision_context,
        "is_intermission": is_intermission,
    }


def _stamp_bridge_fields(
    snapshot: dict[str, Any],
    poll: dict[str, Any],
    normalized: dict[str, Any],
) -> None:
    """Write the `_bridge_*` overlay fields onto the snapshot."""
    has_pending = normalized["has_pending"]
    snapshot["_bridge_request_type"] = normalized["request_type"] if has_pending else None
    snapshot["_bridge_request_class"] = normalized["request_class"] if has_pending else None
    actions = normalized["actions"]
    snapshot["_bridge_actions"] = actions if actions else None
    snapshot["_bridge_can_pass"] = poll.get("can_pass", False)
    snapshot["_bridge_can_cancel"] = poll.get("can_cancel", False)
    snapshot["_bridge_allow_cancel"] = poll.get("allow_cancel") if has_pending else None
    snapshot["_bridge_allow_undo"] = poll.get("allow_undo", False)
    request_payload = normalized["request_payload"]
    snapshot["_bridge_request_payload"] = request_payload if has_pending and request_payload else None
    snapshot["_bridge_target_candidates"] = poll.get("target_candidates") if has_pending else None

    # X-cost constraints from the CastingTimeOption numeric child. The planner
    # prompt tells the model to pick a value "within shown min/max", but until
    # these were stamped onto the snapshot nothing was ever shown (issue #390).
    for field in (
        "numeric_min",
        "numeric_max",
        "numeric_step",
        "numeric_input_type",
        "numeric_disallowed",
        "numeric_suggested",
        "numeric_disallow_even",
        "numeric_disallow_odd",
    ):
        value = poll.get(field) if has_pending else None
        snapshot[f"_bridge_{field}"] = value if value not in (None, [], {}) else None


_PRIORITY_ACTION_PREFIXES = ("play land:", "cast ", "activate", "action: ", "pass")
_PRIORITY_RAW_ACTION_TYPES = {
    "ActionType_Play",
    "ActionType_PlayMdfc",
    "ActionType_PlayMDFC",
    *("ActionType_" + t for t in SPELL_CAST_TYPES),
    "ActionType_Activate",
    "ActionType_Activate_Mana",
    "ActionType_Pass",
}


def _drop_priority_window_actions(snapshot: dict[str, Any], request: str) -> None:
    """A non-ActionsAvailable request replaces the priority window's menu.

    An empty bridge action list is authoritative there (CLAUDE.md): the old
    Play/Cast/Pass entries cannot be submitted until Arena sends the next
    ActionsAvailableReq. The log-side list survived a same-family SelectN →
    SelectN overlay, so "Play Land: Swamp" was re-planned three times against
    Room of Refuge's colour choice (live 2026-10-07 18:39). Log-derived
    selection menus (e.g. "Choose Forest") are not priority actions and stay.
    """
    legal = snapshot.get("legal_actions") or []
    raw = snapshot.get("legal_actions_raw") or []
    stale = any(
        str(entry).strip().lower().startswith(_PRIORITY_ACTION_PREFIXES)
        and str(entry).strip().lower() != "cast normally"  # the casting-time default, not a priority cast
        for entry in legal
    ) or any(
        isinstance(entry, dict) and str(entry.get("actionType") or "") in _PRIORITY_RAW_ACTION_TYPES
        for entry in raw
    )
    if not stale:
        return
    logger.info(
        "Bridge %s replaces the priority window: dropping %d stale legal action(s) (%d raw)",
        request,
        len(legal),
        len(raw),
    )
    if "legal_actions" in snapshot:
        snapshot["legal_actions"] = []
    if "legal_actions_raw" in snapshot:
        snapshot["legal_actions_raw"] = []


def _clear_snapshot_for_no_pending(snapshot: dict[str, Any], bridge_connected: bool | None) -> None:
    """No bridge decision pending — clear stale decision/legal-action hints.

    Only does the clear when the bridge is *connected*. If we're disconnected,
    leave the log-parsed legal_actions in place so the coach can still work.
    """
    if not bridge_connected:
        return
    snapshot["pending_decision"] = None
    snapshot["decision_context"] = None
    if "legal_actions" in snapshot:
        snapshot["legal_actions"] = []
    if "legal_actions_raw" in snapshot:
        snapshot["legal_actions_raw"] = []


def _apply_pending_decision_label(
    snapshot: dict[str, Any],
    request_type: str | None,
    request_class: str | None,
) -> None:
    """Set or override `pending_decision` from the bridge request label.

    Bridge polls at ~4 Hz and each fresh snapshot carries the raw
    log-parsed pending_decision (often "Priority") even after we've
    overridden it once — without dedupe this produced hundreds of
    identical override-log lines per priority window.
    """
    label = _get_bridge_request_label(request_type, request_class)
    existing = snapshot.get("pending_decision")
    if not existing:
        snapshot["pending_decision"] = label
        logger.debug(f"Bridge set pending_decision: {label}")
        return
    if existing == label:
        return

    global _LAST_OVERRIDE_LOG
    key = (existing, label)
    if key != _LAST_OVERRIDE_LOG:
        logger.info(f"Bridge overriding stale pending_decision: {existing!r} → {label!r}")
        _LAST_OVERRIDE_LOG = key
    else:
        logger.debug(f"Bridge overriding stale pending_decision: {existing!r} → {label!r} (repeat)")
    snapshot["pending_decision"] = label


def _merge_decision_context_from_bridge(
    snapshot: dict[str, Any],
    bridge_decision_context: dict[str, Any],
    request_type: str | None,
    request_class: str | None,
    *,
    request_payload: Any = None,
    source_instance_id: Any = None,
) -> dict[str, Any]:
    """Overlay the live request without carrying a previous family's choices.

    Log snapshots can still describe OptionalAction after Arena has opened
    Search. Its old prompt, raw message and limits are not Search context.
    Source-card facts may survive that transition only for the same source.
    """
    existing_ctx = snapshot.get("decision_context") or {}
    old_family = _decision_context_family(existing_ctx)
    new_family = _get_bridge_decision_type(request_type, request_class)
    # Scry/surveil describe the effect, not its protocol family. Either a
    # SelectN or a Group request can carry one; use request tags/raw structure
    # when known, and avoid discarding details based on that label alone.
    compatible_effect = old_family in {"scry", "surveil"} and new_family in _GENERIC_SELECTION_TYPES
    if old_family and new_family and old_family != new_family and not compatible_effect:
        fresh_source = {
            **(request_payload if isinstance(request_payload, dict) else {}),
            **bridge_decision_context,
        }
        if source_instance_id:
            fresh_source["source_id"] = source_instance_id
        source_id = _decision_context_source_id(fresh_source)
        keep_source = source_id and source_id == _decision_context_source_id(existing_ctx)
        existing_ctx = {
            key: value
            for key, value in existing_ctx.items()
            if keep_source
            and key
            in {
                "source_card",
                "source_oracle_text",
                "source_card_oracle_text",
                "source_parent_instance_id",
            }
        }
        if source_id:
            existing_ctx["source_id"] = source_id
        # Legal actions belong to the consumed decision too. The live bridge
        # action menu is separately stamped in _bridge_actions above.
        if "legal_actions" in snapshot:
            snapshot["legal_actions"] = []
        if "legal_actions_raw" in snapshot:
            snapshot["legal_actions_raw"] = []

    if bridge_decision_context:
        existing_ctx = {**existing_ctx, **bridge_decision_context, "_bridge_source": True}

    if request_type:
        existing_ctx = {**existing_ctx, "requestType": request_type}
    if request_class:
        existing_ctx = {**existing_ctx, "requestClass": request_class}
    return existing_ctx


def _decision_context_family(context: dict[str, Any]) -> str | None:
    mapped = _get_bridge_decision_type(context.get("requestType"), context.get("requestClass"))
    if mapped and mapped != UNMAPPED_INTERACTION_TYPE:
        return mapped
    kind = str(context.get("type") or "")
    if kind.startswith("casting_time_"):
        return "casting_time_options"
    if kind == "mulligan_bottom":
        return "group_selection"
    raw = context.get("raw")
    if kind in {"scry", "surveil"} and isinstance(raw, dict) and "groupSpecs" in raw:
        return "group_selection"
    if kind in {
        "discard",
        "mill",
        "explore",
        "sacrifice",
        "exile",
        "destroy",
        "return",
        "select_n",
        "choose",
        "choose_color",
        "choose_basic_land_type",
        "choose_zone",
        "choose_creature",
        "choose_land",
        "choose_enchantment",
        "choose_artifact",
        "choose_permanent",
    }:
        return "selection_generic"
    return kind if kind and kind not in {"unknown_req", UNMAPPED_INTERACTION_TYPE} else None


def _decision_context_source_id(context: dict[str, Any]) -> int:
    raw = context.get("raw")
    candidates = [context]
    if isinstance(raw, dict):
        candidates.append(raw)
        candidates.extend(value for value in raw.values() if isinstance(value, dict))
    for candidate in candidates:
        for key in ("source_id", "sourceId"):
            try:
                value = int(candidate.get(key) or 0)
            except (TypeError, ValueError):
                continue
            if value > 0:
                return value
    return 0


def _resolve_decision_context_type(
    existing_ctx: dict[str, Any],
    decision_type: str | None,
    plugin_provided_type: bool,
) -> dict[str, Any]:
    """Pick the freshest `type` value for decision_context.

    Stale snapshots can carry a previous window's type (e.g.
    "actions_available") after the bridge has moved on to a Search /
    SelectTargets / PayCosts request. When the plugin didn't stamp a type
    this poll, trust the bridge-mapped one.
    """
    if not decision_type:
        return existing_ctx
    existing_type = existing_ctx.get("type")
    stale_disagrees = bool(existing_type and existing_type != decision_type and not plugin_provided_type)
    needs_update = (
        not existing_type or existing_type in {"unknown_req", UNMAPPED_INTERACTION_TYPE} or stale_disagrees
    )
    if not needs_update:
        return existing_ctx
    logger.debug(f"Bridge enriched decision_context: {existing_type} → {decision_type}")
    return {**existing_ctx, "type": decision_type, "_bridge_source": True}


def _refine_generic_selection_type(
    snapshot: dict[str, Any],
    existing_ctx: dict[str, Any],
    request_payload: Any,
    request_type: str | None,
    request_class: str | None,
    decision_type: str | None,
    *,
    poll: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Promote a generic "selection" type into a more specific one when the
    request payload has enough hints (count, ZoneToSearch, etc.).

    Also rewrites the human-readable pending_decision label when the
    current one is also generic.
    """
    current_type = str(existing_ctx.get("type") or "")
    if current_type not in _GENERIC_SELECTION_TYPES and decision_type not in _GENERIC_SELECTION_TYPES:
        return existing_ctx

    inferred_type = _infer_specific_decision_type(
        existing_ctx, request_payload, request_type, request_class, poll=poll
    )
    if not inferred_type:
        return existing_ctx

    if snapshot.get("pending_decision") in _GENERIC_SELECTION_LABELS:
        count = existing_ctx.get("max") if inferred_type == "choose_zone" else existing_ctx.get("count")
        if inferred_type == "choose_zone" and count is None and isinstance(poll, dict):
            count = poll.get("select_n_max")
        better_label = _label_for_decision_type(inferred_type, count)
        if better_label:
            snapshot["pending_decision"] = better_label
    logger.debug(
        "Bridge inferred specific decision type: %s → %s",
        current_type or decision_type,
        inferred_type,
    )
    return {**existing_ctx, "type": inferred_type, "_bridge_source": True}


def _is_non_actionable_bridge_request(
    request_type: str | None,
    request_class: str | None = None,
) -> bool:
    return (request_type or "") in _NON_ACTIONABLE_BRIDGE_REQUESTS or (
        request_class or ""
    ) in _NON_ACTIONABLE_BRIDGE_REQUESTS


class BridgeDecisionPoller:
    """Polls GRE bridge for decision state changes.

    Detects when a new game decision is pending (or cleared) by polling
    get_pending_actions() and comparing to previous state. When connected,
    this replaces the reactive log-diff trigger detection for decisions.

    Usage in the coaching loop:
        poller = BridgeDecisionPoller(bridge)
        # Each iteration:
        trigger = poller.poll()
        if trigger:
            poller.enrich_snapshot(curr_state)
    """

    _MAX_CONSECUTIVE_ERRORS = 30  # High tolerance — commands may time out when Update() is dead

    # Prefetch thread (start_prefetch). The coaching loop used to fetch the
    # pending request only between its 0.15-2.5 s sleeps, and not at all while
    # it was inside an autopilot LLM call. A ~50 ms thread fetches it instead,
    # wakes the loop when the request changes, and tells request watchers
    # (autopilot planning) so a superseded model call can be cancelled.
    _PREFETCH_INTERVAL_S = 0.05
    _PREFETCH_IDLE_S = 0.25  # bridge not connected: just wait for it
    # poll() answers from a prefetched response at most this old, else asks.
    _PREFETCH_MAX_AGE_S = 0.1

    def __init__(self, bridge: GREBridge):
        # Thread ownership: the _last_* diff state, _consecutive_errors,
        # _fallback_mode and _was_connected belong to the coaching thread
        # (poll/enrich_snapshot/reset). The prefetch thread only writes
        # _prefetched / _prefetch_fp and reads the listener list, all under
        # _prefetch_lock; listeners run on the prefetch thread.
        self._bridge = bridge
        self._last_request_type: str | None = None
        self._last_action_sig: str | None = None
        self._last_has_pending: bool = False
        self._last_poll_result: dict[str, Any] | None = None
        self._last_poll_at: float = 0.0
        self._consecutive_errors: int = 0
        self._fallback_mode: bool = False
        self._was_connected: bool = False
        self._prefetch_lock = threading.Lock()
        self._prefetched: tuple[float, dict[str, Any]] | None = None
        self._prefetch_fp: tuple | None = None
        self._prefetch_thread: threading.Thread | None = None
        self._prefetch_stop = threading.Event()
        self._prefetch_wake: threading.Event | None = None
        self._request_listeners: list[Any] = []

    # ----- prefetch thread --------------------------------------------------
    def start_prefetch(self, wake_event: threading.Event | None = None) -> None:
        """Start the background request fetcher (idempotent).

        ``wake_event`` is set whenever the pending request changes.
        """
        self._prefetch_wake = wake_event
        thread = self._prefetch_thread
        if thread is not None and thread.is_alive():
            return
        self._prefetch_stop.clear()
        self._prefetch_thread = threading.Thread(
            target=self._prefetch_loop, daemon=True, name="bridge-decision-prefetch"
        )
        self._prefetch_thread.start()

    def stop_prefetch(self) -> None:
        self._prefetch_stop.set()
        thread = self._prefetch_thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=1.0)
        self._prefetch_thread = None

    def watch_requests(self, listener: Any) -> Any:
        """Call ``listener(response)`` on each changed pending request; returns an unsubscribe."""
        with self._prefetch_lock:
            self._request_listeners.append(listener)

        def unsubscribe() -> None:
            with self._prefetch_lock, contextlib.suppress(ValueError):
                self._request_listeners.remove(listener)

        return unsubscribe

    @classmethod
    def _response_fingerprint(cls, resp: dict[str, Any]) -> tuple:
        return (
            bool(resp.get("has_pending")),
            resp.get("request_type"),
            resp.get("request_class"),
            resp.get("game_state_id"),
            resp.get("msg_id"),
            cls._compute_request_sig(resp),
        )

    def _prefetch_once(self) -> bool:
        """One fetch; True when the pending request changed. Prefetch thread only."""
        if not self.connected:
            return False
        generation = getattr(self._bridge, "connection_generation", 0)
        resp = self._bridge.get_pending_actions()
        if not isinstance(resp, dict) or generation != getattr(self._bridge, "connection_generation", 0):
            return False
        fp = (generation, self._response_fingerprint(resp))
        with self._prefetch_lock:
            self._prefetched = (time.monotonic(), resp)
            self._prefetched_generation = generation
            changed = fp != self._prefetch_fp
            self._prefetch_fp = fp
            listeners = list(self._request_listeners) if changed else []
        if not changed:
            return False
        wake = self._prefetch_wake
        if wake is not None:
            wake.set()
        for listener in listeners:
            try:
                listener(resp)
            except Exception as e:
                logger.debug(f"bridge request listener failed: {e}")
        return True

    def _prefetch_loop(self) -> None:
        while not self._prefetch_stop.is_set():
            connected = False
            try:
                connected = bool(self.connected)
                if connected:
                    self._prefetch_once()
            except Exception as e:
                logger.debug(f"bridge prefetch tick failed: {e}")
            self._prefetch_stop.wait(self._PREFETCH_INTERVAL_S if connected else self._PREFETCH_IDLE_S)

    def _fresh_prefetched(self) -> dict[str, Any] | None:
        """The prefetched response when it is recent enough to stand in for a fetch."""
        with self._prefetch_lock:
            entry = self._prefetched
        if (
            not self.connected
            or getattr(self, "_prefetched_generation", 0) != getattr(self._bridge, "connection_generation", 0)
            or entry is None
            or time.monotonic() - entry[0] > self._PREFETCH_MAX_AGE_S
        ):
            return None
        return entry[1]

    def _automation_blocked(self) -> bool:
        if not isinstance(self._bridge, GREBridge):
            return False
        if self._bridge.client_frozen_reason:
            return True
        return self._bridge.client_runtime == "il2cpp-macos" and bool(
            self._bridge.automation_blocker(fresh=False)
        )

    @property
    def connected(self) -> bool:
        """Whether bridge polling is active (connected and not in fallback)."""
        if self._automation_blocked():
            return False
        return self._bridge.connected and not self._fallback_mode

    def poll(self) -> dict[str, Any] | None:
        """Poll bridge for decision state changes.

        Returns a trigger dict when the decision state changes, None otherwise.

        Returns:
            None if no change, or a dict:
            {
                "trigger": "decision_required" | "decision_cleared",
                "request_type": str | None,
                "decision_type": str | None,  # mapped decision_context type
                "has_pending": bool,
                "actions": list[dict],  # full action data (ActionsAvailable only)
                "can_pass": bool,
                "can_cancel": bool,
            }
        """
        if self._fallback_mode:
            # Periodically try to recover (every ~10 polls from caller)
            if (self._bridge.connected or self._bridge.connect()) and not self._automation_blocked():
                self._fallback_mode = False
                self._consecutive_errors = 0
                logger.info("Bridge decision polling recovered from fallback")
            else:
                return None

        # Ensure connection
        if not self._bridge.connected and not self._bridge.connect():
            if self._was_connected:
                self._was_connected = False
                logger.info("Bridge disconnected, falling back to log-based detection")
            # NOT connected yet — don't count as error, just wait.
            # The bridge may not exist yet (MTGA still starting).
            return None

        if self._automation_blocked():
            self._consecutive_errors = 0
            if self._was_connected or self._last_has_pending or self._last_poll_result is not None:
                self._was_connected = False
                self.reset()
                with self._prefetch_lock:
                    self._prefetched = None
                    self._prefetch_fp = None
            return None

        if not self._was_connected:
            self._was_connected = True
            logger.info("Bridge decision detection active")

        # Opportunistic: resolve any dynamic grpIds the card lookups
        # couldn't name (runtime copies/modified cards). No-op when the
        # unresolved queue is empty.
        try:
            self._bridge.resolve_pending_dynamic_cards()
        except Exception as e:
            logger.debug(f"dynamic card resolve failed: {e}")

        # Poll (the prefetch thread's answer when it is fresh)
        generation = getattr(self._bridge, "connection_generation", 0)
        resp = self._fresh_prefetched() or self._bridge.get_pending_actions()
        if generation != getattr(self._bridge, "connection_generation", 0):
            self.reset()
            return None
        if resp is None:
            self._consecutive_errors += 1
            # Only enter fallback if we WERE connected and lost the connection.
            # Don't give up during initial connection attempts.
            if self._was_connected and self._consecutive_errors >= self._MAX_CONSECUTIVE_ERRORS:
                self._fallback_mode = True
                self._was_connected = False
                logger.info(
                    f"Bridge polling failed {self._consecutive_errors}x, "
                    "entering fallback (will recover automatically)"
                )
            return None

        self._consecutive_errors = 0
        if getattr(self, "_last_poll_generation", 0) != generation:
            self.reset()
        self._last_poll_generation = getattr(self._bridge, "connection_generation", 0)
        self._last_poll_result = resp
        self._last_poll_at = time.monotonic()

        raw_has_pending = resp.get("has_pending", False)
        request_type = resp.get("request_type") if raw_has_pending else None
        request_class = resp.get("request_class") if raw_has_pending else None
        actions = resp.get("actions", [])
        ignored_request = _is_non_actionable_bridge_request(request_type, request_class)
        has_pending = raw_has_pending and not ignored_request
        if ignored_request:
            logger.debug(f"Bridge ignoring non-actionable request: {request_type or request_class}")
            request_type = None
            request_class = None
            actions = []
        action_sig = self._compute_request_sig(resp) if has_pending else None

        # Detect state change
        changed = False
        trigger_name: str | None = None

        if has_pending and not self._last_has_pending:
            # New decision appeared
            changed = True
            trigger_name = "decision_required"
        elif not has_pending and self._last_has_pending:
            # Decision was cleared
            changed = True
            trigger_name = "decision_cleared"
        elif has_pending and request_type != self._last_request_type:
            # Different request type (e.g., ActionsAvailable → SelectTargets)
            changed = True
            trigger_name = "decision_required"
        elif has_pending and action_sig != self._last_action_sig:
            # Same request type but different actions (new legal actions set)
            changed = True
            trigger_name = "decision_required"

        # Update tracked state
        self._last_has_pending = has_pending
        self._last_request_type = request_type
        self._last_action_sig = action_sig

        if not changed:
            return None

        decision_type = _get_bridge_decision_type(request_type, request_class)

        result = {
            "trigger": trigger_name,
            "request_type": request_type,
            "request_class": request_class,
            "decision_type": decision_type,
            "has_pending": has_pending,
            "actions": actions,
            "can_pass": resp.get("can_pass", False),
            "can_cancel": resp.get("can_cancel", False),
            "allow_undo": resp.get("allow_undo", False),
            "request_payload": resp.get("request_payload") if has_pending else None,
            "decision_context": resp.get("decision_context") if has_pending else None,
        }

        if has_pending and request_class in ("DeclareAttackerRequest", "DeclareBlockersRequest"):
            # The Done-button path keeps this trigger until it submits. Preserve
            # its original identity so the recorder can refuse a newer window.
            for name in ("game_state_id", "msg_id"):
                if type(resp.get(name)) is int:
                    result[name] = resp[name]

        if trigger_name == "decision_required":
            label = _get_bridge_request_label(request_type, request_class)
            logger.info(f"Bridge detected decision: {label} (type={request_type}, actions={len(actions)})")
            # Pre-warm grp_ids in actions to eliminate resolution overhead during decision prompts
            act_grp_ids = [a.get("grpId") for a in actions if a.get("grpId")]
            if act_grp_ids:
                try:
                    self._bridge.prewarm_grp_ids(act_grp_ids)
                except Exception as e:
                    logger.debug(f"Action grp_ids prewarm failed: {e}")
        else:
            logger.info(f"Bridge detected decision cleared (was: {self._last_request_type})")

        return result

    def enrich_snapshot(self, snapshot: dict[str, Any]) -> None:
        """Overlay bridge decision data onto a game state snapshot dict.

        Adds bridge metadata fields and enriches decision/action data
        when bridge provides fresher information than log parsing.

        Modifies the snapshot dict in-place.
        """
        snapshot["_bridge_connected"] = self.connected

        poll = self._last_poll_result
        if getattr(self, "_last_poll_generation", 0) != getattr(self._bridge, "connection_generation", 0):
            poll = None
        enrich_snapshot_from_pending_response(
            snapshot,
            poll,
            bridge_connected=self.connected,
        )

    @staticmethod
    def _compute_action_sig(actions: list[dict[str, Any]]) -> str:
        """Compute a signature for an action list to detect changes."""
        # Use a lightweight hash of action types + grpIds + instanceIds
        parts = []
        for a in actions:
            parts.append(
                f"{a.get('actionType', '')}:{a.get('grpId', 0)}:"
                f"{a.get('instanceId', 0)}:{a.get('abilityGrpId', 0)}"
            )
        sig_str = "|".join(parts)
        return hashlib.md5(sig_str.encode()).hexdigest()[:12]

    @classmethod
    def _compute_request_sig(cls, resp: dict[str, Any]) -> str | None:
        """What a pending request offers: its actions, else its selection candidates.

        A native Search arrives while Arena still plays back the reveal, so its
        candidates carry grpId 0 and the autopilot waits for their names. The
        names landing is a new decision; with only the action list in the
        signature (always empty for Search) the poller never reported it and
        the autopilot was never woken (2026-10-18 18:35:41, lost on time).
        """
        actions = resp.get("actions") or []
        if actions:
            return cls._compute_action_sig(actions)
        candidates = resp.get("search_candidates") or resp.get("select_n_ids") or []
        if not candidates:
            return None
        parts = []
        for candidate in candidates:
            if isinstance(candidate, dict):
                parts.append(
                    f"{candidate.get('instanceId') or candidate.get('id') or 0}:"
                    f"{candidate.get('grpId') or 0}:{candidate.get('name') or ''}"
                )
            else:
                parts.append(str(candidate))
        return "sel:" + hashlib.md5("|".join(parts).encode()).hexdigest()[:12]

    # A poll older than this no longer describes what Arena shows.
    _LATEST_PENDING_MAX_AGE_S = 5.0

    def latest_pending(self) -> dict[str, Any] | None:
        """The last poll's response while it shows an actionable request of ours, else None.

        The coaching loop overlays bridge fields only when poll() reports a
        change, so its snapshot can read "no decision" while a request has
        been pending for minutes. On 2026-10-18 Arena summarized the Search's
        GreToClientEvent (an 89-card library reveal exceeds Player.log's
        50-object limit), the log never saw the SearchReq, and the autopilot
        backstop — keyed on the log's pending_decision — never fired.
        """
        if getattr(self, "_last_poll_generation", 0) != getattr(self._bridge, "connection_generation", 0):
            return None
        resp = self._last_poll_result
        if not isinstance(resp, dict) or not resp.get("has_pending") or not self.connected:
            return None
        if time.monotonic() - self._last_poll_at > self._LATEST_PENDING_MAX_AGE_S:
            return None
        if _is_non_actionable_bridge_request(resp.get("request_type"), resp.get("request_class")):
            return None
        return resp

    def reset(self) -> None:
        """Reset tracked state (e.g., on match start/end)."""
        self._last_request_type = None
        self._last_action_sig = None
        self._last_has_pending = False
        self._last_poll_result = None
        self._last_poll_at = 0.0


# Module-level singleton for convenience
_bridge: GREBridge | None = None
_poller: BridgeDecisionPoller | None = None


def get_bridge() -> GREBridge:
    """Get or create the module-level GRE bridge singleton.

    Also starts the keepalive thread so the pipe stays connected across
    MTGA scene transitions and idle periods without requiring callers to
    remember to reconnect.
    """
    global _bridge
    if _bridge is None:
        _bridge = GREBridge()
        try:
            _bridge.start_keepalive()
        except Exception as e:
            logger.debug(f"Could not start bridge keepalive: {e}")
    return _bridge


def shutdown_bridge() -> None:
    """Release the bridge port if this process ever opened it (pipe-mode exit).

    The next ``get_bridge()`` builds a fresh bridge, so an in-process restart
    can still bind the port again.
    """
    global _bridge
    bridge, _bridge = _bridge, None
    if bridge is not None:
        bridge.shutdown()


def get_poller() -> BridgeDecisionPoller:
    """Get or create the module-level bridge decision poller singleton."""
    global _poller
    if _poller is None:
        _poller = BridgeDecisionPoller(get_bridge())
    return _poller
