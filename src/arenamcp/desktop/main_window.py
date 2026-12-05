"""Main application window shell for MTGA Coach."""

from __future__ import annotations

import logging
import os
import sys
import threading
import time

from PySide6.QtCore import QPoint, Qt, QTimer, Signal
from PySide6.QtGui import QAction, QActionGroup, QCloseEvent, QGuiApplication, QShowEvent
from PySide6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QFrame,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from arenamcp.settings import get_settings

from .access_badge import AccessBadge
from .coach_session import CoachSession
from .compact_coach import CompactCoachPanel
from .decks_tab import DecksTab
from .hotkeys import HotkeyManager
from .leaderboard_tab import LeaderboardTab
from .performance_tab import PerformanceTab
from .repair_tab import RepairTab
from .runtime import open_url, read_version
from .theme import apply_theme, available_themes, load_saved_theme, repolish, save_theme, span
from .ui_watchdog import UiAnrWatchdog, WatchdogPingBridge

logger = logging.getLogger(__name__)


def _build_page(
    title: str,
    body: QWidget,
    on_back,
    *,
    extra_header: QWidget | None = None,
) -> QWidget:
    """A secondary page: shared header (back + title) above a scrolling body."""
    page = QWidget()
    layout = QVBoxLayout(page)
    layout.setContentsMargins(8, 8, 8, 8)
    layout.setSpacing(8)

    header = QHBoxLayout()
    header.setSpacing(8)
    back = QPushButton("← Back")
    back.setToolTip("Back to the coach")
    back.clicked.connect(on_back)
    header.addWidget(back)
    heading = QLabel(title)
    heading.setProperty("role", "title")
    header.addWidget(heading, 1)
    if extra_header is not None:
        header.addWidget(extra_header)
    layout.addLayout(header)

    scroll = QScrollArea()
    scroll.setWidgetResizable(True)
    scroll.setFrameShape(QFrame.NoFrame)
    scroll.setWidget(body)
    layout.addWidget(scroll, 1)
    return page


class MainWindow(QMainWindow):
    """Top-level application window for the MTGA Coach desktop HUD."""

    _WINDOW_GEOMETRY_KEY = "desktop_window_geometry"
    _remoteReleaseFound = Signal(str)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._settings = get_settings()
        self._current_theme = load_saved_theme()
        self._theme_actions: dict[str, QAction] = {}
        self._debug_logging_action: QAction | None = None
        self._in_match = False
        self._remote_release_version: str | None = None
        self._remote_check_in_flight = False
        self._update_reminder_dialog: QMessageBox | None = None
        self._update_snoozed_version: str | None = None
        self._update_snoozed_until: float = 0.0
        self._matches_since_update_snooze: int = 0
        self._update_paused_auto_queue_version: str | None = None
        self._update_btn_variant: str = ""
        self._update_action: QAction | None = None
        self._update_timer: QTimer | None = None
        self._remote_update_timer: QTimer | None = None
        self._startup_update_timer: QTimer | None = None

        from .build_info import window_title

        self.setWindowTitle(window_title(read_version()))

        # Session & Controller
        self._session = CoachSession(self)
        # The engine's own between-matches request takes the button's path.
        self._session.engineReloadRequested.connect(self._safe_engine_reload)
        self._session.gameStateChanged.connect(self._on_game_state_for_updates)
        self._remoteReleaseFound.connect(self._on_remote_release_found)

        # Setup & Repair sub-interface
        self.repair_tab = RepairTab()
        self.repair_tab.restart_requested.connect(self._restart_coach)

        self._build_central_widget()
        self._build_menus()
        from .limited_preview import LimitedDeckPreview

        self._limited_preview = LimitedDeckPreview(self)
        self._session.limitedDeckPreviewChanged.connect(self._on_limited_deck_preview)
        self._build_dev_commit_button()
        self._build_access_badge()
        self._apply_window_geometry()
        self._setup_hotkeys()

        # Start coach process automatically — unless the window was already
        # closed (a start after shutdown would orphan a coach process).
        self._closed = False
        QTimer.singleShot(100, self._start_session)

        # ANR Watchdog
        if WatchdogPingBridge is not None:
            self._watchdog_bridge = WatchdogPingBridge(self)
            self._ui_watchdog = UiAnrWatchdog(
                ping_fn=self._watchdog_bridge.ping_requested.emit,
                stall_threshold_s=1.5,
            )
            self._ui_watchdog.start()
        else:
            self._ui_watchdog = None

    def _build_central_widget(self) -> None:
        """Stacked pages: the coach sidebar, then Setup & Repair and Match History."""
        self.coach_panel = CompactCoachPanel(session=self._session, parent=self)
        self.coach_panel.repair_requested.connect(self._show_repair_view)
        self.coach_panel.performance_requested.connect(self._show_performance_view)
        self.coach_panel.leaderboard_requested.connect(self._show_leaderboard_view)
        # Rank history opens in the companion workspace, keeping the fixed shell visible.
        self.coach_panel.restart_requested.connect(self._restart_coach)
        self.coach_panel.reload_engine_requested.connect(self._reload_engine)
        self.coach_panel.autopilot_bug_requested.connect(self._session.trigger_autopilot_bug)
        open_suggestions = getattr(self, "_open_wildcard_deck_suggestions", None)
        if callable(open_suggestions):
            self.coach_panel.deck_suggestions_requested.connect(open_suggestions)
        open_modify = getattr(self, "_open_modify_deck", None)
        if hasattr(self.coach_panel, "modify_deck_requested") and callable(open_modify):
            self.coach_panel.modify_deck_requested.connect(open_modify)
        open_choose = getattr(self, "_open_choose_better_deck", None)
        if hasattr(self.coach_panel, "choose_deck_requested") and callable(open_choose):
            self.coach_panel.choose_deck_requested.connect(open_choose)
        open_limited = getattr(self, "_open_limited_builder", None)
        if hasattr(self.coach_panel, "limited_builder_requested") and callable(open_limited):
            self.coach_panel.limited_builder_requested.connect(open_limited)

        container = QWidget(self)
        self._central_container = container
        container_layout = QVBoxLayout(container)
        container_layout.setContentsMargins(0, 0, 0, 0)
        container_layout.setSpacing(0)

        self._nav_bar = QFrame(container)
        self._nav_bar.setObjectName("topNavBar")
        nav_layout = QHBoxLayout(self._nav_bar)
        nav_layout.setContentsMargins(8, 4, 8, 4)
        nav_layout.setSpacing(4)
        self._nav_group = QButtonGroup(self)
        self._nav_group.setExclusive(True)

        self.nav_coach_btn = QPushButton("Coach")
        self.nav_coach_btn.setObjectName("navCoachButton")
        self.nav_coach_btn.setToolTip("Live Coach HUD")
        self.nav_coach_btn.setChecked(True)
        self.nav_coach_btn.clicked.connect(self._show_coach_view)

        self.nav_decks_btn = QPushButton("Decks")
        self.nav_decks_btn.setObjectName("navDecksButton")
        self.nav_decks_btn.setToolTip("My Decks, Build a Deck, Limited 40-Card Builder & Strategy")
        show_decks = getattr(self, "_show_decks_view", None)
        if callable(show_decks):
            self.nav_decks_btn.clicked.connect(show_decks)

        self.nav_history_btn = QPushButton("History")
        self.nav_history_btn.setObjectName("navHistoryButton")
        self.nav_history_btn.setToolTip("Match History & Community Leaderboard")
        self.nav_history_btn.clicked.connect(lambda: self._show_performance_view())

        self.nav_settings_btn = QPushButton("Settings")
        self.nav_settings_btn.setObjectName("navSettingsButton")
        self.nav_settings_btn.setToolTip("Setup, License & Repair")
        self.nav_settings_btn.clicked.connect(self._show_repair_view)

        for btn in (
            self.nav_coach_btn,
            self.nav_decks_btn,
            self.nav_history_btn,
            self.nav_settings_btn,
        ):
            btn.setCheckable(True)
            btn.setMinimumWidth(0)
            self._nav_group.addButton(btn)
            nav_layout.addWidget(btn, 1)

        self._stack = QStackedWidget()
        self._stack.addWidget(self.coach_panel)  # Index 0
        self._stack.addWidget(_build_page("Setup & Repair", self.repair_tab, self._show_coach_view))  # 1
        self.performance_tab = PerformanceTab()
        build_switcher = getattr(self, "_build_history_switcher", None)
        if callable(build_switcher):
            self._history_page_switcher, self._history_page_perf_btn, self._history_page_lb_btn = (
                build_switcher(active="history")
            )
        else:
            self._history_page_switcher = None
        self._stack.addWidget(
            _build_page(
                "Match History",
                self.performance_tab,
                self._show_coach_view,
                extra_header=self._history_page_switcher,
            )
        )  # 2
        self.decks_tab = DecksTab(session=self._session)
        self._stack.addWidget(_build_page("Decks", self.decks_tab, self._show_coach_view))  # 3
        self.leaderboard_tab = LeaderboardTab(session=self._session)
        if callable(build_switcher):
            self._lb_page_switcher, self._lb_page_perf_btn, self._lb_page_lb_btn = build_switcher(
                active="leaderboard"
            )
        else:
            self._lb_page_switcher = None
        self._stack.addWidget(
            _build_page(
                "Leaderboard & Community",
                self.leaderboard_tab,
                self._show_coach_view,
                extra_header=self._lb_page_switcher,
            )
        )  # 4
        sync_nav = getattr(self, "_sync_nav_bar", None)
        if callable(sync_nav):
            self._stack.currentChanged.connect(sync_nav)
            sync_nav(0)

        container_layout.addWidget(self._nav_bar)
        container_layout.addWidget(self._stack, 1)
        self.setCentralWidget(container)
        self._session.adviceReceived.connect(self._on_deck_invitation)
        intervention_sig = getattr(self._session, "deckInterventionRequested", None)
        on_intervention = getattr(self, "_on_deck_intervention", None)
        if intervention_sig is not None and callable(on_intervention):
            intervention_sig.connect(on_intervention)
        on_safeguard = getattr(self, "_on_loss_safeguard", None)
        if callable(on_safeguard):
            self._session.adviceReceived.connect(on_safeguard)

    def _build_dev_commit_button(self) -> None:
        self.dev_commit_button = None
        if not os.environ.get("MTGACOACH_DEV_CHECKOUT"):
            return
        # Snapshot the startup revision, never the checkout's newer HEAD.
        commit = os.environ.get("MTGACOACH_DEV_COMMIT", "")
        known = len(commit) in (40, 64) and all(c in "0123456789abcdefABCDEF" for c in commit)
        button = QPushButton("Copy commit" if known else "Commit unavailable", self)
        button.setEnabled(known)
        button.setToolTip(
            f"Copy the full commit running in this Coach: {commit}"
            if known
            else "Restart Coach with its source share connected to identify this build."
        )

        def copy_commit() -> None:
            QApplication.clipboard().setText(commit)
            self.statusBar().showMessage(f"Copied commit {commit[:7]}", 3000)

        button.clicked.connect(copy_commit)
        # Which model is answering, beside the commit: the switch itself has no
        # visible control, so this label is how the developer sees its state.
        model_label = QLabel("Model: starting", self)
        model_label.setToolTip("The model this Coach is sending decisions to.")

        def show_model(key: str, value: str) -> None:
            if key == "MODEL":
                model_label.setText("Model: " + (str(value).rsplit("/", 1)[-1] or "default"))

        self._session.statusChanged.connect(show_model)
        self.statusBar().addPermanentWidget(model_label)
        self.dev_model_label = model_label
        self.statusBar().addPermanentWidget(button)
        self.dev_commit_button = button

    def _build_access_badge(self) -> None:
        """Subscriber badge / trial countdown, pinned to the right of the status bar."""
        self.access_badge = AccessBadge(self)
        self.access_badge.setup_requested.connect(self._show_repair_view)
        self.repair_tab.license_changed.connect(lambda: self.access_badge.refresh(force=True))
        self.repair_tab.license_updated.connect(self._on_license_updated)
        self._session.backendHealthChanged.connect(self._on_backend_health_for_badge)
        self.statusBar().addPermanentWidget(self.access_badge)

    def _on_license_updated(self, key: str) -> None:
        cleaned = (key or "").strip()
        if cleaned and not self._closed:
            self._session.send_command("set_license_key", cleaned)

    def _on_backend_health_for_badge(self, snapshot: dict) -> None:
        if not isinstance(snapshot, dict):
            return
        if snapshot.get("last_status_code") in (401, 402, 403):
            self.access_badge.refresh(force=True)

    def _build_menus(self) -> None:
        menu_bar = self.menuBar()
        is_mac = sys.platform == "darwin"

        # Tools Menu. Shortcuts are registered app-wide by HotkeyManager, so the
        # menus only *display* them (text after a tab lands in the shortcut
        # column) instead of registering a second, ambiguous QAction shortcut.
        tools_menu = menu_bar.addMenu("Tools")
        if os.environ.get("MTGACOACH_DEV_DIRECT_CHALLENGE") == "1":
            from arenamcp.dev_challenge_pair import source_enabled

            if source_enabled():
                action = tools_menu.addAction("Check direct-challenge pairing…")
                action.triggered.connect(lambda: self._session.send_command("dev_challenge_preflight"))
                if os.environ.get("MTGACOACH_DEV_DC_PAIR_PROFILE") and os.environ.get(
                    "MTGACOACH_DEV_DC_ROOM_TICKET"
                ):
                    role = os.environ.get("MTGACOACH_DEV_DC_ROLE")
                    if role == "issuer":
                        receipt = tools_menu.addAction("Record sent developer invitation")
                        receipt.triggered.connect(
                            lambda: self._session.send_command("dev_challenge_record_offer")
                        )
                    elif role == "acceptor":
                        accept = tools_menu.addAction("Check incoming developer invitation")
                        accept.triggered.connect(
                            lambda: self._session.send_command("dev_challenge_verify_offer")
                        )
        if tools_menu.actions():
            tools_menu.addSeparator()
        advice_act = tools_menu.addAction("Get Advice Now\tF5")
        advice_act.triggered.connect(lambda: self._session.send_command("force_advice"))
        replay_act = tools_menu.addAction("Repeat Last Advice\tF10")
        replay_act.triggered.connect(lambda: self._session.send_command("replay_advice"))
        reload_act = tools_menu.addAction("Reload Coaching Engine")
        reload_act.triggered.connect(self._reload_engine)
        restart_act = tools_menu.addAction("Restart Coach")
        restart_act.triggered.connect(self._restart_coach)
        if is_mac:
            tools_menu.addSeparator()
            screen_act = tools_menu.addAction("Screen Recording Permissions\u2026")
            screen_act.triggered.connect(self._check_screen_capture_permission)
            permissions_act = tools_menu.addAction("Autoplay Permissions…")
            permissions_act.triggered.connect(self._check_autoplay_permissions)
            stop_autoplay_act = tools_menu.addAction("Stop Autoplay\tF11")
            stop_autoplay_act.triggered.connect(lambda: self._session.send_command("force_stop"))
        tools_menu.addSeparator()
        strategy_act = tools_menu.addAction("Separate Strategy Planning (Deprecated)")
        strategy_act.setCheckable(True)
        strategy_act.setChecked(bool(self._settings.get("separate_strategy_planning", False)))
        strategy_act.setToolTip(
            "Deprecated: enabling this disables Pivotal Thinking (E4) and forces flat low effort "
            "on combat and other critical turns. Leave off for normal play; takes effect after "
            "Reload Coaching Engine."
        )
        strategy_act.toggled.connect(
            lambda enabled: self._settings.set("separate_strategy_planning", bool(enabled))
        )
        commentary_act = tools_menu.addAction("Draft Pick Commentary")
        commentary_act.setCheckable(True)
        commentary_act.setChecked(bool(self._settings.get("draft_commentary", True)))
        commentary_act.toggled.connect(self._set_draft_commentary)
        research_act = tools_menu.addAction("Online Draft Research")
        research_act.setCheckable(True)
        research_act.setChecked(bool(self._settings.get("draft_research_online", False)))
        research_act.setToolTip(
            "Before a set's first draft, also read published draft guides and set reviews "
            "(archetypes, signposts, format speed) alongside 17lands data and card text. "
            "Off keeps the draft research local."
        )
        research_act.toggled.connect(self._set_draft_research_online)
        concede_act = tools_menu.addAction("Auto-Concede When Lost")
        concede_act.setCheckable(True)
        concede_act.setChecked(bool(self._settings.get("auto_concede", True)))
        concede_act.setToolTip(
            "When the board math says the next attack kills you whatever you do, autoplay "
            "concedes after a countdown you can cancel. The coach still recommends it when off."
        )
        concede_act.toggled.connect(self._set_auto_concede)
        oops_act = tools_menu.addAction("Send 'Oops' Emote")
        oops_act.setCheckable(True)
        oops_act.setChecked(bool(self._settings.get("oops_emote", True)))
        oops_act.setToolTip(
            "With autoplay on, send Arena's Oops emote to your opponent when the autopilot gets "
            "stuck on something it can't do or makes a clear blunder (at most twice a game)."
        )
        oops_act.toggled.connect(self._set_oops_emote)
        share_logs_act = tools_menu.addAction("Share Match Logs to Improve the Coach")
        share_logs_act.setCheckable(True)
        share_logs_act.setChecked(bool(self._settings.get("share_match_logs", True)))
        share_logs_act.setToolTip(
            "After each match, upload a redacted record of it (decisions, coach log, game events, "
            "bug reports) to mtgacoach.com. Names, keys and file paths are removed first; only "
            "this install's id is kept."
        )
        share_logs_act.toggled.connect(self._set_share_match_logs)
        self._build_guard_menu(tools_menu)
        aoa_act = tools_menu.addAction("Speech & voices…")
        aoa_act.triggered.connect(self._configure_commentary)
        tools_menu.addSeparator()
        mod = "Cmd" if sys.platform == "darwin" else "Ctrl"
        debug_act = tools_menu.addAction("Save Debug Report\tF12")
        debug_act.triggered.connect(self.coach_panel.trigger_save_debug_report)
        copy_debug_act = tools_menu.addAction(f"Copy Debug Report to Clipboard\t{mod}+Shift+C")
        copy_debug_act.triggered.connect(self.coach_panel.trigger_copy_debug_report_to_clipboard)
        discord_bug_act = tools_menu.addAction("Send Bug Report to Discord…")
        discord_bug_act.triggered.connect(self.coach_panel._on_bug_report_clicked)

        # View Menu
        view_menu = menu_bar.addMenu("View")
        subtitles_act = view_menu.addAction("Show Subtitles")
        subtitles_act.setToolTip("Open the scrollable live captions of everything Coach says aloud")
        subtitles_act.triggered.connect(self._show_subtitles_view)
        debug_logging_act = view_menu.addAction("Show Debug Logging")
        debug_logging_act.setCheckable(True)
        debug_logging_act.setChecked(bool(self._settings.get("desktop_debug_logging", False)))
        debug_logging_act.toggled.connect(self.coach_panel.set_debug_logging)
        self._debug_logging_action = debug_logging_act

        theme_menu = view_menu.addMenu("Theme")
        action_group = QActionGroup(self)
        action_group.setExclusive(True)
        for theme_name, theme_label in available_themes():
            action = QAction(theme_label, self)
            action.setCheckable(True)
            action.setChecked(theme_name == self._current_theme)
            action.setData(theme_name)
            action_group.addAction(action)
            theme_menu.addAction(action)
            self._theme_actions[theme_name] = action
        action_group.triggered.connect(self._handle_theme_action)

        # Help Menu
        from arenamcp.support import contact_support

        help_menu = menu_bar.addMenu("Help")
        from .release_updates import PENDING_ENV, REMOTE_CHECK_INTERVAL_MS, is_dev_checkout

        self._update_action = getattr(self, "_update_action", None)
        if hasattr(self.coach_panel, "update_btn"):
            self.coach_panel.update_btn.clicked.connect(self._on_update_button_clicked)
        if os.environ.get(PENDING_ENV):
            self._update_action = help_menu.addAction("No Coach update staged")
            self._update_action.triggered.connect(self._on_update_button_clicked)
            self.coach_panel.update_btn.show()
            self._update_timer = QTimer(self)
            self._update_timer.timeout.connect(self._show_pending_release)
            self._update_timer.start(3000)
            # Sync button label/state without popping a dialog inside __init__().
            self._show_pending_release(allow_prompt=False)
        if not is_dev_checkout():
            self._remote_update_timer = QTimer(self)
            self._remote_update_timer.timeout.connect(self._start_remote_release_check)
            self._remote_update_timer.start(REMOTE_CHECK_INTERVAL_MS)
        if os.environ.get(PENDING_ENV) or not is_dev_checkout():
            self._startup_update_timer = QTimer(self)
            self._startup_update_timer.setSingleShot(True)
            self._startup_update_timer.timeout.connect(self._on_startup_update_check)
            self._startup_update_timer.start(5000)
        contact_act = help_menu.addAction("Contact support…")
        contact_act.triggered.connect(lambda: contact_support(self))
        keys_act = help_menu.addAction("Keyboard Shortcuts")
        keys_act.triggered.connect(self._show_shortcuts)
        docs_act = help_menu.addAction("Online Documentation")
        docs_act.triggered.connect(lambda: open_url("https://mtgacoach.com"))

        # Single Settings gear button menu: surfaces every menu toggle and tool
        # in one instant-popup menu right inside the Command Deck header.
        gear_menu = QMenu(self)
        gear_menu.setToolTipsVisible(True)

        mute_voice_act = QAction("Mute Voice", self)
        mute_voice_act.setCheckable(True)
        mute_voice_act.setChecked(bool(getattr(self._session, "_muted", False)))
        mute_voice_act.triggered.connect(lambda _checked=False: self._session.toggle_mute())

        def _sync_mute_action(key: str, value: str) -> None:
            if key == "MUTE":
                mute_voice_act.setChecked(value.strip().lower() in {"on", "muted", "true"})

        self._session.statusChanged.connect(_sync_mute_action)
        self._mute_voice_action = mute_voice_act

        gear_menu.addAction(mute_voice_act)
        gear_menu.addAction(aoa_act)
        gear_menu.addAction(concede_act)
        gear_menu.addAction(oops_act)
        gear_menu.addAction(commentary_act)
        gear_menu.addAction(research_act)
        gear_menu.addAction(share_logs_act)
        gear_menu.addAction(debug_logging_act)
        gear_menu.addSeparator()
        gear_decks_act = QAction("Decks…", self)
        gear_decks_act.triggered.connect(self._show_decks_view)
        gear_perf_act = QAction("Match History…", self)
        gear_perf_act.triggered.connect(lambda: self._show_performance_view())
        gear_lb_act = QAction("Leaderboard && Community…", self)
        gear_lb_act.triggered.connect(self._show_leaderboard_view)
        gear_repair_act = QAction("Setup && Repair…", self)
        gear_repair_act.triggered.connect(self._show_repair_view)
        gear_profile_act = QAction("Open mtgacoach.com Profile ↗", self)
        gear_profile_act.triggered.connect(lambda: self.leaderboard_tab.open_web_profile())
        gear_menu.addAction(gear_decks_act)
        gear_menu.addAction(gear_perf_act)
        gear_menu.addAction(gear_lb_act)
        gear_menu.addAction(gear_repair_act)
        gear_menu.addAction(gear_profile_act)
        gear_menu.addSeparator()
        gear_menu.addAction(advice_act)
        gear_menu.addAction(replay_act)
        if is_mac:
            gear_menu.addAction(stop_autoplay_act)
        gear_menu.addAction(reload_act)
        gear_menu.addAction(restart_act)
        if getattr(self, "_update_action", None) is not None:
            gear_menu.addAction(self._update_action)
        # Share QActions (Qt-safe), never share QMenu widget instances across parents.
        gear_guards_menu = gear_menu.addMenu("Autopilot Guards")
        gear_guards_menu.setToolTipsVisible(True)
        for kind, actions in getattr(self, "_guard_actions", {}).items():
            sub_title = kind.replace("_", " ").title()
            sub = gear_guards_menu.addMenu(sub_title)
            for act in actions.values():
                sub.addAction(act)
        if getattr(self, "_restore_guards_action", None) is not None:
            gear_guards_menu.addSeparator()
            gear_guards_menu.addAction(self._restore_guards_action)
        gear_theme_menu = gear_menu.addMenu("Theme")
        for act in self._theme_actions.values():
            gear_theme_menu.addAction(act)
        if is_mac:
            gear_menu.addSeparator()
            gear_menu.addAction(screen_act)
            gear_menu.addAction(permissions_act)
        gear_menu.addSeparator()
        gear_menu.addAction(copy_debug_act)
        gear_menu.addAction(debug_act)
        gear_menu.addAction(discord_bug_act)
        gear_menu.addSeparator()
        gear_menu.addAction(keys_act)
        gear_menu.addAction(contact_act)
        gear_menu.addAction(docs_act)

        self._settings_gear_menu = gear_menu
        if hasattr(self.coach_panel, "settings_gear_btn"):
            self.coach_panel.settings_gear_btn.setMenu(gear_menu)
        if not is_mac:
            # Non-macOS windows hide the redundant top menu bar in favor of
            # the single Command Deck ⚙ button (macOS keeps its native top bar).
            menu_bar.setVisible(False)

    def _shortcut_rows(self) -> list[tuple[str, str]]:
        mod = "Cmd" if sys.platform == "darwin" else "Ctrl"
        rows = [
            ("F5", "Get advice now"),
            ("F10", "Repeat the last advice"),
            (f"F12 or {mod}+Shift+D", "Save debug report (file link on the clipboard)"),
            (f"{mod}+Shift+C", "Copy redacted debug report text to clipboard (for chat)"),
        ]
        if sys.platform == "darwin":
            rows.insert(2, ("F11", "Stop autoplay"))
        return rows

    def _show_shortcuts(self) -> None:
        rows = "".join(
            f"<tr><td style='padding:3px 16px 3px 0'>{span(key, weight=700)}</td>"
            f"<td style='padding:3px 0'>{span(action)}</td></tr>"
            for key, action in self._shortcut_rows()
        )
        box = QMessageBox(self)
        box.setWindowTitle("Keyboard Shortcuts")
        box.setTextFormat(Qt.RichText)
        box.setText(f"<table>{rows}</table>")
        box.exec()

    def _check_screen_capture_permission(self) -> None:
        from .screen_capture_permissions import ensure_screen_capture_permission

        if ensure_screen_capture_permission(self):
            QMessageBox.information(
                self, "Screen Recording", "Arena screenshots are allowed for this Coach session."
            )

    def _check_autoplay_permissions(self) -> None:
        from arenamcp.native_mac_input import NativeMacInput

        try:
            NativeMacInput().check_permissions(request=True)
            message = "Accessibility and Screen Recording are allowed. This check does not send game input."
        except RuntimeError as exc:
            message = str(exc)
        QMessageBox.information(self, "Autoplay Permissions", message)

    def _build_guard_menu(self, tools_menu) -> None:
        """Tools > Autopilot Guards: each guard On / Shadow (log only) / Off, saved and applied live."""
        from arenamcp.guard_settings import GUARD_DEFAULTS, GUARD_LABELS, MODE_LABELS, setting_mode

        guards_menu = tools_menu.addMenu("Autopilot Guards")
        self._guards_menu = guards_menu
        guards_menu.setToolTipsVisible(True)
        self._guard_actions: dict[str, dict[str, QAction]] = {}
        for kind, (title, tip) in GUARD_LABELS.items():
            submenu = guards_menu.addMenu(title)
            submenu.setToolTipsVisible(True)
            submenu.menuAction().setToolTip(tip)
            group = QActionGroup(self)
            group.setExclusive(True)
            current = setting_mode(kind, self._settings)
            actions: dict[str, QAction] = {}
            for mode, label in MODE_LABELS.items():
                action = QAction(f"{label} (recommended)" if mode == GUARD_DEFAULTS[kind] else label, self)
                action.setCheckable(True)
                action.setChecked(mode == current)
                action.setToolTip(tip)
                action.setData(f"{kind}|{mode}")
                group.addAction(action)
                submenu.addAction(action)
                actions[mode] = action
            group.triggered.connect(self._handle_guard_action)
            self._guard_actions[kind] = actions
        guards_menu.addSeparator()
        restore_act = guards_menu.addAction("Restore Recommended Settings")
        self._restore_guards_action = restore_act
        restore_act.setToolTip("Clears your choices so every guard follows its recommended mode.")
        restore_act.triggered.connect(self._restore_recommended_guards)

    def _handle_guard_action(self, action: QAction) -> None:
        kind, _, mode = str(action.data() or "").partition("|")
        self._set_guard_mode(kind, mode)

    def _set_guard_mode(self, kind: str, mode: str) -> None:
        """Save a guard's mode ('default' clears it) and apply it to the running engine."""
        from arenamcp.guard_settings import GUARD_SETTINGS

        if kind not in GUARD_SETTINGS:
            return
        self._settings.set(GUARD_SETTINGS[kind], None if mode == "default" else mode)
        self._session.set_guard_mode(kind, mode)

    def _restore_recommended_guards(self) -> None:
        """Every guard back to its recommended mode (the setting cleared, so later defaults apply)."""
        from arenamcp.guard_settings import GUARD_DEFAULTS

        for kind, mode in GUARD_DEFAULTS.items():
            action = self._guard_actions.get(kind, {}).get(mode)
            if action is not None:
                action.setChecked(True)  # no triggered signal: the save below is the only one
            self._set_guard_mode(kind, "default")

    def _set_draft_commentary(self, enabled: bool) -> None:
        """Explain each draft pick aloud, or just name it; applies to the running engine."""
        self._settings.set("draft_commentary", bool(enabled))
        self._session.set_draft_commentary(bool(enabled))

    def _set_draft_research_online(self, enabled: bool) -> None:
        """Read published draft guides when building a set's strategy; applies to the running engine."""
        self._settings.set("draft_research_online", bool(enabled))
        self._session.set_draft_research_online(bool(enabled))

    def _set_auto_concede(self, enabled: bool) -> None:
        """Let autoplay concede a lost game after a countdown; applies to the running engine."""
        self._settings.set("auto_concede", bool(enabled))
        self._session.set_auto_concede(bool(enabled))

    def _set_oops_emote(self, enabled: bool) -> None:
        """Let autoplay send Arena's Oops emote when it's stuck or blunders; applies to the running engine."""
        self._settings.set("oops_emote", bool(enabled))
        self._session.set_oops_emote(bool(enabled))

    def _set_share_match_logs(self, enabled: bool) -> None:
        """Upload a redacted record of each finished match, or keep it local; applies to the running engine."""
        self._settings.set("share_match_logs", bool(enabled))
        self._session.set_share_match_logs(bool(enabled))

    def _configure_commentary(self) -> None:
        from .commentary_settings import CommentarySettingsDialog

        CommentarySettingsDialog(self._settings, self._session, self).exec()

    def _configure_voice_engine(self) -> None:
        self._configure_commentary()

    def _configure_remote_tts(self) -> None:
        current_url = str(self._settings.get("tts_server_url") or "")
        url, accepted = QInputDialog.getText(
            self,
            "Remote TTS Server",
            "OpenAI-compatible speech endpoint URL (e.g. http://10.0.0.2:8000/v1):\n"
            "Leave blank to use local Kokoro voice only.",
            text=current_url,
        )
        if accepted:
            clean_url = url.strip()
            self._settings.set("tts_server_url", clean_url)
            status_text = f"Remote TTS: {clean_url}" if clean_url else "Local TTS"
            if self.statusBar():
                self.statusBar().showMessage(status_text, 3000)

    def _setup_hotkeys(self) -> None:
        self._hotkeys = HotkeyManager(self)
        self._hotkeys.register("F5", lambda: self._session.send_command("force_advice"))
        self._hotkeys.register("F10", lambda: self._session.send_command("replay_advice"))
        self._hotkeys.register("F12", self.coach_panel.trigger_save_debug_report)
        self._hotkeys.register("Ctrl+Shift+D", self.coach_panel.trigger_save_debug_report)
        self._hotkeys.register("Ctrl+Shift+C", self.coach_panel.trigger_copy_debug_report_to_clipboard)
        if sys.platform == "darwin":
            self._hotkeys.register("F11", lambda: self._session.send_command("force_stop"))
        from arenamcp.settings import is_developer_mode

        if is_developer_mode():
            # Developer machines only: step through "current" and the gateway's
            # outside test models. The engine ignores the command for customers.
            self._hotkeys.register("Ctrl+Shift+M", lambda: self._session.send_command("cycle_model"))

    def _build_history_switcher(self, *, active: str) -> tuple[QWidget, QPushButton, QPushButton]:
        """Compact sub-header switcher toggling Match History [2] and Community Leaderboard [4]."""
        holder = QWidget()
        lay = QHBoxLayout(holder)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        group = QButtonGroup(holder)
        group.setExclusive(True)

        perf_btn = QPushButton("Match History")
        perf_btn.setCheckable(True)
        perf_btn.setChecked(active == "history")
        perf_btn.setProperty("seg", "left")
        perf_btn.setToolTip("Show local Match History")
        perf_btn.clicked.connect(lambda: self._show_performance_view())

        lb_btn = QPushButton("Community Leaderboard")
        lb_btn.setCheckable(True)
        lb_btn.setChecked(active == "leaderboard")
        lb_btn.setProperty("seg", "right")
        lb_btn.setToolTip("Show Community Leaderboard & Profiles")
        lb_btn.clicked.connect(self._show_leaderboard_view)

        group.addButton(perf_btn)
        group.addButton(lb_btn)
        lay.addWidget(perf_btn)
        lay.addWidget(lb_btn)
        return holder, perf_btn, lb_btn

    def _sync_nav_bar(self, index: int | None = None) -> None:
        if index is None and hasattr(self, "_stack"):
            index = self._stack.currentIndex()
        btn_map = {
            0: getattr(self, "nav_coach_btn", None),
            1: getattr(self, "nav_settings_btn", None),
            2: getattr(self, "nav_history_btn", None),
            3: getattr(self, "nav_decks_btn", None),
            4: getattr(self, "nav_history_btn", None),
        }
        target = btn_map.get(index)
        if target is not None:
            target.setChecked(True)
        if hasattr(self, "_history_page_perf_btn") and hasattr(self, "_history_page_lb_btn"):
            self._history_page_perf_btn.setChecked(True)
            self._history_page_lb_btn.setChecked(False)
        if hasattr(self, "_lb_page_perf_btn") and hasattr(self, "_lb_page_lb_btn"):
            self._lb_page_perf_btn.setChecked(False)
            self._lb_page_lb_btn.setChecked(True)

    def _on_limited_deck_preview(self, data: dict | None = None) -> None:
        payload = dict(data) if isinstance(data, dict) else {}
        load_fn = getattr(self.decks_tab, "load_limited_preview", None)
        if callable(load_fn):
            load_fn(payload)
        self.coach_panel.show_limited_pool_prompt(payload)

    def _open_limited_builder(self, data: dict | None = None) -> None:
        payload = dict(data) if isinstance(data, dict) else {}
        self._stack.setCurrentIndex(3)
        self._sync_nav_bar(3)
        open_fn = getattr(self.decks_tab, "open_limited_builder", None)
        if callable(open_fn):
            open_fn(payload)
        else:
            self._show_decks_view()

    def _show_coach_view(self) -> None:
        self._stack.setCurrentIndex(0)
        self._sync_nav_bar(0)

    def _show_subtitles_view(self) -> None:
        self._show_coach_view()
        self.coach_panel._show_detail("subtitles")

    def _show_repair_view(self) -> None:
        self._stack.setCurrentIndex(1)
        self._sync_nav_bar(1)

    def _show_performance_view(self, ladder: str | None = None) -> None:
        self.performance_tab.set_ladder(ladder)
        self._stack.setCurrentIndex(2)
        self._sync_nav_bar(2)

    def _show_decks_view(self) -> None:
        """The Decks page; lists the decks on first open."""
        self._stack.setCurrentIndex(3)
        self._sync_nav_bar(3)
        if not self.decks_tab._decks:
            self.decks_tab.refresh()

    def _show_leaderboard_view(self) -> None:
        """The Community Leaderboard & Web Deck Sync page."""
        self._stack.setCurrentIndex(4)
        self._sync_nav_bar(4)
        self.leaderboard_tab.refresh()

    def _close_intervention_dialogs(self) -> None:
        for attr in ("_deck_intervention_dialog", "_loss_safeguard_dialog"):
            dlg = getattr(self, attr, None)
            if dlg is not None:
                try:
                    if dlg.isVisible():
                        dlg.close()
                except RuntimeError:
                    pass

    def _open_wildcard_deck_suggestions(self, target_format: str = "") -> None:
        self._close_intervention_dialogs()
        self._show_decks_view()
        self.decks_tab.open_builder(prefer_wildcard_filter=True, target_format=target_format)

    def _open_modify_deck(self, payload: dict | None = None) -> None:
        info = dict(payload or {})
        self._close_intervention_dialogs()
        # Switch directly to Decks without double-refreshing; open_editor_for_deck refreshes if needed.
        if hasattr(self, "_stack"):
            self._stack.setCurrentIndex(3)
            self._sync_nav_bar(3)
        self.decks_tab.open_editor_for_deck(
            deck_id=str(info.get("deck_id") or ""),
            deck_name=str(info.get("deck_name") or info.get("name") or ""),
            format_name=str(
                info.get("format_name")
                or info.get("format_label")
                or info.get("format_key")
                or info.get("format")
                or ""
            ),
            auto_tune=True,
        )

    def _open_choose_better_deck(self, payload: dict | None = None) -> None:
        info = dict(payload or {})
        target_format = str(info.get("format_bucket") or info.get("format_name") or "")
        self._open_wildcard_deck_suggestions(target_format=target_format)

    def _on_deck_intervention(self, payload: dict) -> None:
        if not isinstance(payload, dict):
            return
        current = getattr(self, "_deck_intervention_dialog", None)
        if current is not None and current.isVisible():
            return
        is_paused = payload.get("mode") == "auto_queue_paused"
        headline = str(payload.get("headline") or "Coach paused to help with your deck")
        summary = str(payload.get("summary") or "").strip()
        dialog = QMessageBox(self)
        dialog.setWindowTitle(
            "Auto-queue paused — Coach deck check" if is_paused else "Losing streak — Coach deck check"
        )
        dialog.setTextFormat(Qt.PlainText)
        dialog.setText(f"{headline}\n\n{summary}" if summary else headline)
        dialog.setInformativeText(
            "Coach can review this deck and propose in-place card/commander fixes, or help you "
            "choose a stronger deck for this format using your cards and wildcards."
        )
        modify_btn = dialog.addButton("Modify this deck", QMessageBox.AcceptRole)
        choose_btn = dialog.addButton("Choose a better deck", QMessageBox.ActionRole)
        resume_btn = dialog.addButton("Clear safeguard", QMessageBox.ActionRole) if is_paused else None
        dialog.addButton("Keep paused" if is_paused else "Keep playing", QMessageBox.RejectRole)
        dialog.setDefaultButton(modify_btn)

        def chosen(button):
            panel = getattr(self, "coach_panel", None)
            if button is modify_btn:
                if is_paused and panel is not None and hasattr(panel, "_clear_paused_without_resuming"):
                    panel._clear_paused_without_resuming()
                elif panel is not None and hasattr(panel, "_dismiss_deck_intervention"):
                    panel._dismiss_deck_intervention()
                self._open_modify_deck(payload)
            elif button is choose_btn:
                if is_paused and panel is not None and hasattr(panel, "_clear_paused_without_resuming"):
                    panel._clear_paused_without_resuming()
                elif panel is not None and hasattr(panel, "_dismiss_deck_intervention"):
                    panel._dismiss_deck_intervention()
                self._open_choose_better_deck(payload)
            elif resume_btn is not None and button is resume_btn:
                if panel is not None and hasattr(panel, "_clear_loss_safeguard"):
                    panel._clear_loss_safeguard()

        dialog.buttonClicked.connect(chosen)
        self._deck_intervention_dialog = dialog
        dialog.setModal(False)
        dialog.show()

    def _on_loss_safeguard(self, text: str, label: str) -> None:
        from arenamcp.standalone_auto_queue import LOSS_SAFEGUARD_LABEL

        if label != LOSS_SAFEGUARD_LABEL:
            return
        # If the structured Coach deck-check dialog is already showing, avoid stacking two popups.
        intervention_dlg = getattr(self, "_deck_intervention_dialog", None)
        if intervention_dlg is not None and intervention_dlg.isVisible():
            return
        current = getattr(self, "_loss_safeguard_dialog", None)
        if current is not None and current.isVisible():
            return
        dialog = QMessageBox(self)
        dialog.setWindowTitle("Auto-queue paused — loss safeguard")
        dialog.setTextFormat(Qt.PlainText)
        dialog.setText(text)
        dialog.setInformativeText(
            "You can modify this deck with Coach, choose a stronger deck for this format "
            "using your cards and wildcards, or clear the safeguard to resume queueing."
        )
        modify_btn = dialog.addButton("Modify this deck", QMessageBox.ActionRole)
        suggest_btn = dialog.addButton("Choose a better deck", QMessageBox.ActionRole)
        clear_btn = dialog.addButton("Clear safeguard", QMessageBox.AcceptRole)
        dialog.addButton("Keep paused", QMessageBox.RejectRole)
        dialog.setDefaultButton(modify_btn)

        def chosen(button):
            if button is clear_btn:
                self.coach_panel._clear_loss_safeguard()
            elif button is modify_btn:
                if hasattr(self.coach_panel, "_on_intervention_modify_clicked"):
                    self.coach_panel._on_intervention_modify_clicked()
                else:
                    self._open_modify_deck({})
            elif button is suggest_btn:
                if hasattr(self.coach_panel, "_on_intervention_choose_clicked"):
                    self.coach_panel._on_intervention_choose_clicked()
                else:
                    self.coach_panel._open_safeguard_deck_suggestions()

        dialog.buttonClicked.connect(chosen)
        self._loss_safeguard_dialog = dialog
        dialog.setModal(False)
        dialog.show()

    def _on_deck_invitation(self, text: str, label: str) -> None:
        from arenamcp.deck_recommendation import ADVICE_LABEL

        if label != ADVICE_LABEL:
            return
        current = getattr(self, "_deck_invitation", None)
        if current is not None and current.isVisible():
            return
        dialog = QMessageBox(self)
        dialog.setWindowTitle("Try building a stronger deck")
        dialog.setTextFormat(Qt.PlainText)
        dialog.setText(text)
        dialog.setInformativeText(
            "Compare source decks using cards you own or cards within your wildcard balance. "
            "You can find this anytime in Decks → Build a stronger deck."
        )
        build = dialog.addButton("Help me build a deck", QMessageBox.AcceptRole)
        dialog.addButton("Not now", QMessageBox.RejectRole)
        dialog.setDefaultButton(build)

        def chosen(button):
            if button is build:
                self._show_decks_view()
                self.decks_tab.open_builder()

        dialog.buttonClicked.connect(chosen)
        self._deck_invitation = dialog
        dialog.setModal(False)
        dialog.show()

    def _on_game_state_for_updates(self, state: dict) -> None:
        from .release_updates import state_is_in_match

        now_in_match = state_is_in_match(state)
        was_in_match = self._in_match
        self._in_match = now_in_match
        if was_in_match and not now_in_match:
            if self._update_snoozed_version is not None:
                self._matches_since_update_snooze += 1
            self._maybe_prompt_update_reminder()

    def _on_startup_update_check(self) -> None:
        if self._closed:
            return
        self._start_remote_release_check()
        self._maybe_prompt_update_reminder()

    def _start_remote_release_check(self) -> None:
        from .release_updates import fetch_latest_published_version, is_dev_checkout

        if self._closed or self._remote_check_in_flight or is_dev_checkout():
            return
        self._remote_check_in_flight = True

        def _worker() -> None:
            try:
                latest = fetch_latest_published_version()
                if latest and not self._closed:
                    try:
                        self._remoteReleaseFound.emit(latest)
                    except RuntimeError:
                        pass
            finally:
                self._remote_check_in_flight = False

        threading.Thread(target=_worker, name="mtgacoach-release-check", daemon=True).start()

    def _on_remote_release_found(self, latest_version: str) -> None:
        if self._closed or not latest_version:
            return
        self._remote_release_version = latest_version
        self._show_pending_release()

    def _current_update_reminder(self):
        from .release_updates import build_update_reminder, is_downloading_update, pending_update

        return build_update_reminder(
            read_version(),
            staged_update=pending_update(),
            remote_version=self._remote_release_version,
            downloading=is_downloading_update(),
        )

    def _set_update_button_variant(self, button, variant: str) -> None:
        if variant == self._update_btn_variant:
            return
        self._update_btn_variant = variant
        button.setProperty("variant", variant)
        repolish(button)

    def _show_pending_release(self, *, allow_prompt: bool = True):
        from .release_updates import is_outdated, update_status

        update = update_status()
        downloading = bool(update and update[1] is None)
        staged_ready = bool(update and update[1] is not None)
        remote_ver = self._remote_release_version
        remote_outdated = bool(not downloading and remote_ver and is_outdated(read_version(), remote_ver))
        actionable = staged_ready or remote_outdated

        if self._update_action is not None:
            self._update_action.setEnabled(actionable)
        button = self.coach_panel.update_btn
        button.setEnabled(actionable)

        if staged_ready and update is not None:
            text = f"Restart to install Coach {update[0]}…"
            button.setText(f"Update to {update[0]}")
            button.setToolTip(text)
            self._set_update_button_variant(button, "primary")
            if self._update_action is not None and self._update_action.text() != text:
                self._update_action.setText(text)
                message = (
                    "Coach will restart between matches."
                    if update[1]
                    else "A runtime or bridge update is ready. Click Update to install it."
                )
                self.statusBar().showMessage(message)
        elif downloading and update is not None:
            if self._update_action is not None:
                self._update_action.setText("No Coach update staged")
            button.setText(f"Downloading {update[0]}…")
            button.setToolTip("Coach is downloading an update.")
            self._set_update_button_variant(button, "")
        elif remote_outdated and remote_ver is not None:
            text = f"Update available: Coach {remote_ver}…"
            if self._update_action is not None:
                self._update_action.setText(text)
            button.setText(f"Update to {remote_ver}")
            button.setToolTip(text)
            button.show()
            self._set_update_button_variant(button, "primary")
        else:
            if self._update_action is not None:
                self._update_action.setText("No Coach update staged")
            button.setText("Update")
            button.setToolTip("No update is ready to install.")
            self._set_update_button_variant(button, "")

        if allow_prompt and actionable:
            self._maybe_prompt_update_reminder()

    def _on_update_button_clicked(self) -> None:
        from .release_updates import pending_update

        if pending_update() is not None:
            if self._update_reminder_dialog is not None:
                self._update_reminder_dialog.close()
                self._update_reminder_dialog = None
            self._approve_release()
            return
        self._maybe_prompt_update_reminder(force=True)

    def _maybe_prompt_update_reminder(self, *, force: bool = False) -> bool:
        from .release_updates import (
            PENDING_ENV,
            SNOOZE_SECONDS,
            download_url,
            format_reminder_copy,
            should_prompt_reminder,
        )

        if self._closed:
            return False
        reminder = self._current_update_reminder()
        if reminder is None:
            return False
        current_dialog = self._update_reminder_dialog
        if current_dialog is not None and current_dialog.isVisible():
            if force:
                current_dialog.raise_()
                current_dialog.activateWindow()
            return False

        now = time.monotonic()
        if not force and not should_prompt_reminder(
            reminder,
            in_match=self._in_match,
            snoozed_version=self._update_snoozed_version,
            snoozed_until=self._update_snoozed_until,
            matches_since_snooze=self._matches_since_update_snooze,
            now=now,
        ):
            return False

        # If a player is urgently behind (>= 10 builds or major/minor jump) on Auto-queue,
        # pause Auto-queue once for this session without modifying saved settings.
        paused_auto_queue = False
        if (
            not force
            and reminder.urgent
            and not (reminder.staged and reminder.automatic)
            and self._update_paused_auto_queue_version != reminder.target_version
            and getattr(self.coach_panel, "_auto_queue_enabled", False)
        ):
            self._update_paused_auto_queue_version = reminder.target_version
            paused_auto_queue = self.coach_panel.pause_auto_queue(
                f"Paused: MTGA Coach {reminder.target_version} update waiting."
            )

        managed_host = bool(os.environ.get(PENDING_ENV))
        title, main_text, info_text = format_reminder_copy(
            reminder,
            managed_host=managed_host,
            paused_auto_queue=paused_auto_queue,
        )

        # Record prompt immediately so repeated 3s polls never stack dialogs.
        self._update_snoozed_version = reminder.target_version
        self._update_snoozed_until = now + SNOOZE_SECONDS
        self._matches_since_update_snooze = 0

        dialog = QMessageBox(self)
        dialog.setAttribute(Qt.WA_DeleteOnClose, True)
        dialog.setWindowTitle(title)
        dialog.setTextFormat(Qt.PlainText)
        dialog.setText(main_text)
        dialog.setInformativeText(info_text)

        download_btn = None
        if reminder.staged:
            primary_btn = dialog.addButton("Update & Restart Now", QMessageBox.AcceptRole)
        elif managed_host:
            primary_btn = dialog.addButton("Quit to Update", QMessageBox.AcceptRole)
            download_btn = dialog.addButton("Download Page", QMessageBox.ActionRole)
        else:
            primary_btn = dialog.addButton("Open Download Page", QMessageBox.AcceptRole)
        later_btn = dialog.addButton("Later", QMessageBox.RejectRole)
        dialog.setDefaultButton(primary_btn)

        def _chosen(button) -> None:
            if button is primary_btn:
                if reminder.staged:
                    self._apply_release(approved=True)
                elif managed_host:
                    # Exit cleanly (code 0) so reopening from the shortcut triggers
                    # Velopack's startup CheckForUpdatesAsync() (exit 42 keeps the old host).
                    self.close()
                else:
                    open_url(download_url())
            elif download_btn is not None and button is download_btn:
                open_url(download_url())
            elif button is later_btn:
                self._update_snoozed_version = reminder.target_version
                self._update_snoozed_until = time.monotonic() + SNOOZE_SECONDS
                self._matches_since_update_snooze = 0

        def _clear_dialog(_result: int = 0) -> None:
            if self._update_reminder_dialog is dialog:
                self._update_reminder_dialog = None

        dialog.buttonClicked.connect(_chosen)
        dialog.finished.connect(_clear_dialog)
        self._update_reminder_dialog = dialog
        dialog.setModal(False)
        dialog.show()
        return True

    def _approve_release(self):
        from .release_updates import pending_update

        update = pending_update()
        if (
            update
            and QMessageBox.question(
                self,
                "Install Coach update",
                f"Restart Coach to install {update[0]}? Finish your match first.",
            )
            == QMessageBox.Yes
        ):
            self._apply_release(approved=True)

    def _safe_engine_reload(self, reason):
        from .release_updates import pending_update

        update = pending_update()
        if update and update[1]:
            self._apply_release()
        else:
            self._reload_engine(reason)

    def _apply_release(self, approved=False):
        from .release_updates import APPLY_APPROVED_EXIT, APPLY_UPDATE_EXIT

        # Shut down engine, TTS, and the UI normally before the host applies.
        app = QApplication.instance()
        if app and not self._closed:
            self.close()
            app.exit(APPLY_APPROVED_EXIT if approved else APPLY_UPDATE_EXIT)

    def _reload_engine(self, *_args) -> None:
        """Apply engine code fixes without closing this UI or restarting MTGA."""
        if not self._closed:
            self._session.restart()

    def _restart_coach(self, *args, **kwargs) -> None:
        """Perform a full UI restart, cleanly shutting down and relaunching the entire desktop app."""
        if self._closed:
            return
        self._closed = True
        self.coach_panel.restart_btn.setEnabled(False)
        self.coach_panel.restart_btn.setText("Restarting…")
        logger.info("Restart Coach requested: closing and relaunching desktop UI...")
        if not self.isMaximized() and not self.isMinimized():
            geom = self.frameGeometry()
            self._settings.set(
                self._WINDOW_GEOMETRY_KEY,
                {
                    "x": geom.x(),
                    "y": geom.y(),
                    "width": self.width(),
                    "height": self.height(),
                },
            )

        for timer_attr in ("_update_timer", "_remote_update_timer", "_startup_update_timer"):
            timer = getattr(self, timer_attr, None)
            if timer is not None:
                timer.stop()
        reminder_dialog = getattr(self, "_update_reminder_dialog", None)
        if reminder_dialog is not None:
            reminder_dialog.close()
            self._update_reminder_dialog = None

        if hasattr(self, "_ui_watchdog") and self._ui_watchdog:
            self._ui_watchdog.stop()

        for child_name in ("decks_tab", "leaderboard_tab", "coach_panel"):
            child = getattr(self, child_name, None)
            if child is not None:
                disconn = getattr(child, "_disconnect_signals", None)
                if callable(disconn):
                    try:
                        disconn()
                    except Exception:
                        pass
                try:
                    child.close()
                except Exception:
                    pass

        self._session.shutdown()
        self._hotkeys.unregister_all()

        app = QApplication.instance()
        if app is not None:
            from .app import RESTART_EXIT_CODE

            app.exit(RESTART_EXIT_CODE)
        else:
            from .app import relaunch_application

            relaunch_application()

    def _handle_theme_action(self, action: QAction) -> None:
        theme_name = str(action.data() or "")
        if not theme_name:
            return
        app = QApplication.instance()
        if app is not None:
            applied = apply_theme(app, theme_name)
            self._current_theme = save_theme(applied)
            for name, act in self._theme_actions.items():
                act.setChecked(name == self._current_theme)

    def _apply_window_geometry(self) -> None:
        self.setMinimumWidth(320)
        saved = self._settings.get(self._WINDOW_GEOMETRY_KEY)
        if isinstance(saved, dict):
            pos_x = saved.get("x")
            pos_y = saved.get("y")
            w = saved.get("width")
            h = saved.get("height")
            if w and h:
                if pos_x is not None and pos_y is not None:
                    screen = (
                        QGuiApplication.screenAt(QPoint(int(pos_x), int(pos_y)))
                        or self.screen()
                        or QGuiApplication.primaryScreen()
                    )
                    if screen is not None:
                        avail = screen.availableGeometry()
                        clamped_x = max(avail.left(), min(int(pos_x), avail.right() - 100))
                        clamped_y = max(avail.top(), min(int(pos_y), avail.bottom() - 100))
                    else:
                        clamped_x = max(0, int(pos_x))
                        clamped_y = max(0, int(pos_y))
                    self.resize(w, h)
                    self.move(clamped_x, clamped_y)
                else:
                    self.resize(w, h)
                return

        screen = self.screen() or QGuiApplication.primaryScreen()
        if screen is not None:
            avail = screen.availableGeometry()
            width = min(480, max(320, avail.width() - 40))
            height = max(650, min(860, avail.height() - 60))
            self.resize(width, height)
            self.move(avail.right() - width - 16, avail.top() + 24)
        else:
            self.resize(480, 780)

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        QTimer.singleShot(0, self._keep_window_on_screen)

    def _keep_window_on_screen(self) -> None:
        if self.isMaximized() or self.isMinimized():
            return
        frame = self.frameGeometry()
        screen = QGuiApplication.screenAt(frame.topLeft()) or self.screen() or QGuiApplication.primaryScreen()
        if screen is None:
            return
        available = screen.availableGeometry()
        border_width = frame.width() - self.width()
        border_height = frame.height() - self.height()
        self.resize(
            min(self.width(), max(1, available.width() - border_width)),
            min(self.height(), max(1, available.height() - border_height)),
        )
        frame = self.frameGeometry()
        self.move(
            max(available.left(), min(frame.x(), available.right() - frame.width() + 1)),
            max(available.top(), min(frame.y(), available.bottom() - frame.height() + 1)),
        )

    def _start_session(self) -> None:
        if not self._closed:
            self._session.start()

    def closeEvent(self, event: QCloseEvent) -> None:  # type: ignore[override]
        self._closed = True
        if not self.isMaximized() and not self.isMinimized():
            geom = self.frameGeometry()
            self._settings.set(
                self._WINDOW_GEOMETRY_KEY,
                {
                    "x": geom.x(),
                    "y": geom.y(),
                    "width": self.width(),
                    "height": self.height(),
                },
            )

        for timer_attr in ("_update_timer", "_remote_update_timer", "_startup_update_timer"):
            timer = getattr(self, timer_attr, None)
            if timer is not None:
                timer.stop()
        reminder_dialog = getattr(self, "_update_reminder_dialog", None)
        if reminder_dialog is not None:
            reminder_dialog.close()
            self._update_reminder_dialog = None

        if hasattr(self, "_ui_watchdog") and self._ui_watchdog:
            self._ui_watchdog.stop()

        for child_name in ("decks_tab", "leaderboard_tab", "coach_panel"):
            child = getattr(self, child_name, None)
            if child is not None:
                disconn = getattr(child, "_disconnect_signals", None)
                if callable(disconn):
                    try:
                        disconn()
                    except Exception:
                        pass
                try:
                    child.close()
                except Exception:
                    pass

        self._session.shutdown()
        self._hotkeys.unregister_all()
        self.access_badge.shutdown()
        super().closeEvent(event)
