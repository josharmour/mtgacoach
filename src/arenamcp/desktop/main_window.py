"""Clean spoken-advice companion window for MTGA Coach Open."""

from __future__ import annotations

import contextlib
import html
import logging
import os
import sys
import threading
import webbrowser
from pathlib import Path
from typing import Any

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QAction, QKeySequence, QShortcut, QTextCursor
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from arenamcp import __version__
from arenamcp.debug_report import save_debug_report
from arenamcp.desktop.settings_dialog import SettingsDialog
from arenamcp.desktop.theme import repolish
from arenamcp.desktop.tts_manager import TtsManager
from arenamcp.desktop.visual_overlay import VisualOverlaySettingsDialog, VisualOverlayWindow
from arenamcp.llm_backend import create_backend
from arenamcp.open_coach import OpenCoachSession
from arenamcp.settings import get_settings
from arenamcp.subscription import TRIAL_URL


def _check_detailed_logs(log_path: str | Path) -> tuple[bool, str]:
    p = Path(log_path)
    if not p.is_file():
        return False, f"Player.log not found at {p}. Start MTG Arena once and enable Detailed Logs."
    try:
        head = p.read_text(encoding="utf-8", errors="ignore")[:65536]
        if "DETAILED LOGS: ENABLED" in head or "GreToClientEvent" in head:
            return True, f"Detailed Logs enabled ({p})"
    except OSError as exc:
        return False, f"Could not read {p}: {exc}"
    return (
        False,
        "Detailed Logs not detected yet. In Arena: Options -> Account -> Detailed Logs (Plugin Support), then restart Arena.",
    )


logger = logging.getLogger(__name__)


class MainWindow(QMainWindow):
    """Read-only MTGA log-following spoken companion."""

    adviceArrived = Signal(str)
    stateUpdated = Signal(dict)
    statusUpdated = Signal(str)
    overlayFrameArrived = Signal(dict)

    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle(f"MTGA Coach Open {__version__}")
        self.resize(640, 700)

        self._settings = get_settings()
        self._visual_overlay_action: QAction | None = None
        self._overlay_settings_dialog: VisualOverlaySettingsDialog | None = None
        self._syncing_overlay = False
        self._tts = TtsManager(self)
        self._tts.statusLine.connect(lambda msg: self.statusBar().showMessage(msg, 5000))
        self._tts.errorLine.connect(lambda msg: self.statusBar().showMessage(msg, 6000))

        self.visual_overlay = VisualOverlayWindow(settings=self._settings)

        self.adviceArrived.connect(self._on_advice_ui)
        self.stateUpdated.connect(self._on_state_ui)
        self.statusUpdated.connect(lambda msg: self.statusBar().showMessage(msg, 6000))
        self.overlayFrameArrived.connect(self.visual_overlay.set_frame)

        self._engine = OpenCoachSession(
            on_advice=self.adviceArrived.emit,
            on_state=self.stateUpdated.emit,
            on_status=self.statusUpdated.emit,
            on_overlay=self.overlayFrameArrived.emit,
            log_path=str(self._settings.get("log_path") or "").strip() or None,
        )

        self._build_menu()
        self._build_ui()
        self._refresh_provider_chip()

        QShortcut(QKeySequence("F5"), self, activated=self._request_advice)
        QShortcut(QKeySequence("F10"), self, activated=self._engine.repeat_last_advice)
        QShortcut(QKeySequence("F12"), self, activated=self._save_debug_report)
        self._overlay_f8_shortcut = QShortcut(QKeySequence("F8"), self, activated=self._toggle_visual_overlay)
        self._overlay_f8_shortcut.setContext(Qt.ShortcutContext.ApplicationShortcut)
        self._overlay_combo_shortcut = QShortcut(
            QKeySequence("Ctrl+Shift+O"), self, activated=self._toggle_visual_overlay
        )
        self._overlay_combo_shortcut.setContext(Qt.ShortcutContext.ApplicationShortcut)

        if not os.environ.get("MTGACOACH_SKIP_ENGINE_START"):
            QTimer.singleShot(100, self._engine.start)

    def _build_menu(self) -> None:
        menu = self.menuBar()
        mod = "Cmd" if sys.platform == "darwin" else "Ctrl"

        view = menu.addMenu("View")
        visual_overlay_act = QAction("Visual Overlay\tF8", self)
        visual_overlay_act.setCheckable(True)
        visual_overlay_act.setChecked(bool(self._settings.get("overlay_enabled", True)))
        visual_overlay_act.setToolTip(
            f"Toggle click-through Visual Coaching Overlay over MTGA (F8 or {mod}+Shift+O)"
        )
        visual_overlay_act.toggled.connect(self._set_visual_overlay_enabled)
        view.addAction(visual_overlay_act)
        self._visual_overlay_action = visual_overlay_act

        overlay_cfg_act = QAction("Visual Overlay Settings…", self)
        overlay_cfg_act.setToolTip(
            "Configure Visual Overlay modes, opacity, draft badge detail, and grid layout"
        )
        overlay_cfg_act.triggered.connect(self._open_visual_overlay_settings)
        view.addAction(overlay_cfg_act)

        tools = menu.addMenu("Tools")
        adv = QAction("Get Advice Now\tF5", self)
        adv.triggered.connect(self._request_advice)
        tools.addAction(adv)

        rep = QAction("Repeat Last Advice\tF10", self)
        rep.triggered.connect(self._engine.repeat_last_advice)
        tools.addAction(rep)

        logs_act = QAction("Check Arena Detailed Logs…", self)
        logs_act.triggered.connect(self._check_logs)
        tools.addAction(logs_act)

        debug_act = QAction("Save Local Debug Report…", self)
        debug_act.setShortcut(QKeySequence("Ctrl+Shift+D"))
        debug_act.triggered.connect(self._save_debug_report)
        tools.addAction(debug_act)

        tools.addSeparator()
        cfg_act = QAction("Model && Voice Settings…", self)
        cfg_act.triggered.connect(self._open_settings)
        tools.addAction(cfg_act)

        upgrade_act = QAction("Start Free 7-Day Pro Trial…", self)
        upgrade_act.triggered.connect(lambda: webbrowser.open(TRIAL_URL))
        tools.addAction(upgrade_act)

    def _build_ui(self) -> None:
        central = QWidget(self)
        root = QVBoxLayout(central)
        root.setContentsMargins(14, 14, 14, 14)
        root.setSpacing(10)

        header = QHBoxLayout()
        title = QLabel("MTGA Coach Open")
        title.setProperty("role", "title")
        header.addWidget(title)
        header.addStretch(1)

        self.outlook_chip = QLabel("")
        self.outlook_chip.setProperty("chip", True)
        self.outlook_chip.setVisible(False)
        header.addWidget(self.outlook_chip)

        self.provider_chip = QLabel("Ollama")
        self.provider_chip.setProperty("chip", True)
        header.addWidget(self.provider_chip)
        root.addLayout(header)

        self.turn_label = QLabel("Waiting for MTG Arena match in Player.log…")
        self.turn_label.setObjectName("turnStrip")
        root.addWidget(self.turn_label)

        self.board_label = QLabel("Enable Detailed Logs (Plugin Support) in MTGA Options → Account.")
        self.board_label.setProperty("role", "muted")
        self.board_label.setWordWrap(True)
        root.addWidget(self.board_label)

        self.plan_label = QLabel("")
        self.plan_label.setProperty("role", "small")
        self.plan_label.setWordWrap(True)
        self.plan_label.setVisible(False)
        root.addWidget(self.plan_label)

        self.advice_log = QPlainTextEdit()
        self.advice_log.setReadOnly(True)
        self.advice_log.setPlaceholderText(
            "Spoken coaching advice, draft picks, and match plans appear here during games and drafts…"
        )
        root.addWidget(self.advice_log, 1)

        ask_row = QHBoxLayout()
        self.question_input = QLineEdit()
        self.question_input.setPlaceholderText(
            "Ask coach a question (e.g. What are my outs? Should I attack?)…"
        )
        self.question_input.returnPressed.connect(self._ask_question)
        ask_row.addWidget(self.question_input, 1)
        self.ask_btn = QPushButton("Ask")
        self.ask_btn.clicked.connect(self._ask_question)
        ask_row.addWidget(self.ask_btn)
        root.addLayout(ask_row)

        controls = QHBoxLayout()
        self.advice_btn = QPushButton("Get Advice (F5)")
        self.advice_btn.setProperty("variant", "primary")
        self.advice_btn.clicked.connect(self._request_advice)
        controls.addWidget(self.advice_btn)

        self.repeat_btn = QPushButton("Repeat (F10)")
        self.repeat_btn.clicked.connect(self._engine.repeat_last_advice)
        controls.addWidget(self.repeat_btn)

        self.stop_btn = QPushButton("Stop Speech")
        self.stop_btn.clicked.connect(self._tts.stop)
        controls.addWidget(self.stop_btn)

        overlay_on = bool(self._settings.get("overlay_enabled", True))
        mod = "Cmd" if sys.platform == "darwin" else "Ctrl"
        self.overlay_btn = QPushButton("Overlay: ON" if overlay_on else "Overlay: OFF")
        self.overlay_btn.setObjectName("overlayToggleButton")
        self.overlay_btn.setCheckable(True)
        self.overlay_btn.setChecked(overlay_on)
        self.overlay_btn.setProperty("state", "on" if overlay_on else "off")
        self.overlay_btn.setToolTip(
            f"Toggle click-through Visual Coaching Overlay over MTGA (F8 or {mod}+Shift+O)"
        )
        self.overlay_btn.toggled.connect(self._set_visual_overlay_enabled)
        controls.addWidget(self.overlay_btn)

        self.settings_btn = QPushButton("Model && Voice…")
        self.settings_btn.clicked.connect(self._open_settings)
        controls.addWidget(self.settings_btn)
        root.addLayout(controls)

        self.footer_label = QLabel()
        self.footer_label.setProperty("role", "small")
        self.footer_label.setOpenExternalLinks(True)
        self.footer_label.setAlignment(Qt.AlignCenter)
        root.addWidget(self.footer_label)

        self.setCentralWidget(central)
        self.statusBar().showMessage("Ready")

    def _refresh_provider_chip(self) -> None:
        prov = str(self._settings.get("provider", "ollama") or "ollama").strip().lower()
        license_key = str(self._settings.get("license_key", "") or "").strip()
        model = str(self._settings.get("ollama_model", "qwen3:8b") or "qwen3:8b").strip()
        if prov == "mtgacoach":
            self.provider_chip.setText("MTGA Coach Pro (Hosted)")
        else:
            self.provider_chip.setText(f"Ollama: {model}")
        if prov == "mtgacoach" and license_key:
            self.footer_label.setText("Read-only log companion · Hosted Magic AI Engine (Pro)")
        else:
            safe_model = html.escape(model)
            self.footer_label.setText(
                f"Free read-only log companion (Local · {safe_model}). "
                f'<a href="{TRIAL_URL}">'
                "Try MTGA Coach Pro free for 7 days (no card)</a>"
            )

    def _prepend_advice_entry(self, entry: str) -> None:
        """Prepend an entry at the top of the newest-first advice log."""
        clean = str(entry or "").rstrip("\n")
        if not clean:
            return
        sb = self.advice_log.verticalScrollBar()
        old_val = sb.value()
        old_max = sb.maximum()
        was_at_top = old_val <= 0

        existing = self.advice_log.toPlainText()
        cursor = QTextCursor(self.advice_log.document())
        cursor.movePosition(QTextCursor.MoveOperation.Start)
        cursor.insertText(f"{clean}\n\n" if existing else clean)

        if was_at_top:
            sb.setValue(0)
        else:
            delta = max(0, sb.maximum() - old_max)
            sb.setValue(min(sb.maximum(), old_val + delta))

    def _request_advice(self) -> None:
        self.statusBar().showMessage("Getting advice…", 15000)
        threading.Thread(
            target=self._engine.request_advice,
            kwargs={"force": True},
            daemon=True,
            name="open-coach-advice",
        ).start()

    def _ask_question(self) -> None:
        q = self.question_input.text().strip()
        if not q:
            return
        self.question_input.clear()
        self._prepend_advice_entry(f"> {q}")
        self.statusBar().showMessage("Asking coach…", 4000)
        threading.Thread(
            target=self._engine.ask_question,
            args=(q,),
            daemon=True,
            name="open-coach-question",
        ).start()

    def _on_advice_ui(self, text: str) -> None:
        self._prepend_advice_entry(f"• {text}")
        self._tts.speak(text)

    def _on_state_ui(self, snap: dict[str, Any]) -> None:
        turn = snap.get("turn") or {}
        tnum = int(turn.get("turn_number") or 0)
        if tnum <= 0 and not snap.get("pending_decision"):
            return
        you = snap.get("you") or {}
        opp = snap.get("opponent") or {}
        is_you = turn.get("priority_player") == snap.get("local_seat_id")
        phase = str(turn.get("phase") or "").removeprefix("Phase_")
        opp_hand = int(opp.get("hand_count") or 0)
        hand_word = "card" if opp_hand == 1 else "cards"
        self.turn_label.setText(
            f"Turn {tnum} · {phase} · You {you.get('life', 20)} / Opp {opp.get('life', 20)} ({opp_hand} {hand_word})"
        )
        self.turn_label.setProperty("who", "you" if is_you else "opp")
        hand_names = ", ".join(c.get("name", "") for c in you.get("hand") or []) or "(empty)"
        self.board_label.setText(f"Hand: {hand_names}")

        # Live deterministic Outlook chip
        outlook = snap.get("outlook") or {}
        label = str(outlook.get("label") or "").strip()
        pct = outlook.get("pct")
        if label:
            text = f"{label.title()} ({pct}%)" if isinstance(pct, int) else label.title()
            self.outlook_chip.setText(text)
            self.outlook_chip.setToolTip(str(outlook.get("facts") or outlook.get("headline") or ""))
            self.outlook_chip.setVisible(True)
        else:
            self.outlook_chip.setVisible(False)

        # Compact Playbook + Live GamePlan strip
        plan_lines: list[str] = []
        deck_pb = str(snap.get("deck_playbook") or "").strip()
        game_plan = str(snap.get("game_plan") or "").strip()
        if deck_pb:
            plan_lines.append(f"Deck: {deck_pb}")
        if game_plan:
            plan_lines.append(f"Plan: {game_plan}")
        if plan_lines:
            self.plan_label.setText("\n".join(plan_lines))
            self.plan_label.setVisible(True)
        else:
            self.plan_label.setVisible(False)

    def _save_debug_report(self) -> Path | None:
        try:
            history = [line for line in self.advice_log.toPlainText().splitlines() if line.strip()]
            path = save_debug_report(
                self._engine,
                settings=self._settings.as_dict(),
                advice_history=history,
            )
        except Exception as exc:
            logger.warning("Failed to save debug report: %s", exc)
            self.statusBar().showMessage(f"Debug report failed: {exc}", 8000)
            return None

        copied = False
        try:
            cb = QApplication.clipboard()
            if cb is not None:
                cb.setText(str(path))
                copied = True
        except Exception:
            pass

        self._prepend_advice_entry(f"[Debug report saved: {path}]")
        suffix = " (path copied)" if copied else ""
        self.statusBar().showMessage(f"Debug report saved: {path.name}{suffix}", 10000)
        return path

    def _check_logs(self) -> None:
        ok, msg = _check_detailed_logs(self._engine.watcher.log_path)
        if ok:
            QMessageBox.information(self, "Arena Detailed Logs", f"OK: {msg}")
        else:
            QMessageBox.warning(self, "Arena Detailed Logs", msg)

    def _sync_visual_overlay_controls(self, enabled: bool) -> None:
        flag = bool(enabled)
        if self._visual_overlay_action is not None and self._visual_overlay_action.isChecked() != flag:
            self._visual_overlay_action.blockSignals(True)
            try:
                self._visual_overlay_action.setChecked(flag)
            finally:
                self._visual_overlay_action.blockSignals(False)
        btn = getattr(self, "overlay_btn", None)
        if btn is not None:
            if btn.isChecked() != flag:
                btn.blockSignals(True)
                try:
                    btn.setChecked(flag)
                finally:
                    btn.blockSignals(False)
            btn.setText("Overlay: ON" if flag else "Overlay: OFF")
            btn.setProperty("state", "on" if flag else "off")
            repolish(btn)
        dlg = getattr(self, "_overlay_settings_dialog", None)
        if dlg is not None and dlg.panel.enable_cb.isChecked() != flag:
            dlg.panel.sync_from_settings()

    def _set_visual_overlay_enabled(self, enabled: bool) -> None:
        if self._syncing_overlay:
            return
        self._syncing_overlay = True
        try:
            flag = bool(enabled)
            self._settings.set("overlay_enabled", flag)
            if getattr(self, "visual_overlay", None) is not None:
                self.visual_overlay.reload_settings()
            self._sync_visual_overlay_controls(flag)
            self.statusBar().showMessage(
                "Visual Overlay enabled" if flag else "Visual Overlay disabled",
                4000,
            )
        finally:
            self._syncing_overlay = False

    def _toggle_visual_overlay(self) -> None:
        next_state = not bool(self._settings.get("overlay_enabled", True))
        self._set_visual_overlay_enabled(next_state)

    def _on_visual_overlay_settings_changed(self) -> None:
        if self._syncing_overlay:
            return
        self._syncing_overlay = True
        try:
            enabled = bool(self._settings.get("overlay_enabled", True))
            if getattr(self, "visual_overlay", None) is not None:
                self.visual_overlay.reload_settings()
            self._sync_visual_overlay_controls(enabled)
        finally:
            self._syncing_overlay = False

    def _open_visual_overlay_settings(self) -> None:
        if self._overlay_settings_dialog is None:
            dlg = VisualOverlaySettingsDialog(settings_obj=self._settings, parent=self)
            dlg.panel.settingsChanged.connect(self._on_visual_overlay_settings_changed)
            self._overlay_settings_dialog = dlg
        else:
            self._overlay_settings_dialog.panel.sync_from_settings()
        self._overlay_settings_dialog.show()
        self._overlay_settings_dialog.raise_()
        self._overlay_settings_dialog.activateWindow()

    def _open_settings(self) -> None:
        dlg = SettingsDialog(self)
        if dlg.exec() == QDialog.Accepted:
            try:
                self._engine.set_backend(create_backend())
                self._engine.set_advice_style(str(self._settings.get("advice_style", "quick") or "quick"))
            except Exception as exc:
                self.statusBar().showMessage(str(exc), 6000)
            self._on_visual_overlay_settings_changed()
            if self._overlay_settings_dialog is not None:
                self._overlay_settings_dialog.panel.sync_from_settings()
            self._refresh_provider_chip()

    def closeEvent(self, event) -> None:  # noqa: N802
        if getattr(self, "visual_overlay", None) is not None:
            with contextlib.suppress(Exception):
                self.visual_overlay.close()
        self._engine.stop()
        self._tts.shutdown()
        super().closeEvent(event)
