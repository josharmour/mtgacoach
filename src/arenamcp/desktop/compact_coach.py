"""Compact, svelte sidebar HUD for MTGA Coach."""

from __future__ import annotations

import datetime
import html
import logging
import math
import re
import sys
import time
from collections import Counter
from collections.abc import Callable
from typing import Any

from PySide6.QtCore import QEvent, QPoint, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QTextCursor
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QFrame,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QMenu,
    QPushButton,
    QSizePolicy,
    QSlider,
    QStackedWidget,
    QTextBrowser,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from arenamcp import settings as settings
from arenamcp.forecast_identity import forecast_key

from . import theme
from .coach_session import CoachSession
from .companion_widgets import DetailPager, SummaryButton, SummaryLabel, plain_text
from .flow_layout import FlowLayout
from .plan_text import plan_steps_text
from .rank_strip import RankStrip
from .strategy_model import decision_heading, is_current, number
from .strategy_view import Disclosure, StrategyView, text_label
from .theme import block, span

logger = logging.getLogger(__name__)


def _history_row_html(record: Any) -> str:
    """Format one recent ranked match row with local timestamp and metadata."""
    from .performance_tab import _fmt_ts, _result_tone

    raw_result = str(getattr(record, "result", "") or "")
    result_label = raw_result.upper() or "?"
    tone = _result_tone(raw_result.lower())
    opp = str(getattr(record, "opponent_name", "") or "Opponent")
    deck = str(getattr(record, "deck_name", "") or "").strip()
    fmt = str(getattr(record, "format_name", "") or "").strip()
    turns = getattr(record, "turns", None)
    when = _fmt_ts(str(getattr(record, "timestamp", "") or ""))
    meta_parts = [p for p in (deck, fmt, f"{turns}t" if turns else "", when) if p]
    head = span(result_label, tone, weight=700) + span(f" · {opp}", weight=600)
    if meta_parts:
        head += "<br>" + span(" · ".join(meta_parts), "muted", size="caption")
    return block(head, gap=6)


def _plain_feed_text(text: str) -> str:
    """Collapse the markdown/TTS differences that make one line look like two."""
    plain = text.replace("**", "").replace("*", "").replace("#", "").replace("`", "")
    return " ".join(plain.replace("...", " ").split())


def _same_feed_line(previous: str, spoken: str) -> bool:
    """True when a spoken line repeats the advice already shown in the feed."""
    return _plain_feed_text(previous) == _plain_feed_text(spoken)


# Where MTGA runs; "android" = a phone tethered over adb (arenamcp.android_link).
GAME_DEVICES = ("desktop", "android")


def _device_label(device: str) -> str:
    if device == "android":
        return "Android phone"
    return "This Mac" if sys.platform == "darwin" else "This PC"


MAX_FEED_LINES = 500

# Feed role → (tone, size, weight).
_FEED_STYLE = {
    "spoken": ("text", "body", 600),
    "advice": ("accent", "body", 400),
    "error": ("bad", "body", 600),
    "status": ("text", "caption", 400),
    "info": ("muted", "caption", 400),
    "debug": ("muted", "caption", 400),
}

# Strategic role (board_assessment) → tone on the plan card.
_ROLE_TONES = {
    "aggressor": "good",
    "race": "accent",
    "defender": "warn",
    "control/stabilize": "bad",
    "undetermined": "muted",
}


def _plan_step_text(step: dict[str, Any]) -> str:
    """'Island + Undulating Witness' for one validated game-plan turn."""
    parts = [str(step.get("land") or "")] + [str(c) for c in step.get("cast") or []]
    text = " + ".join(p for p in parts if p) or "—"
    attack = str(step.get("attack") or "").strip()
    if attack and attack.lower() not in ("none", "no", "-"):
        text += f", attack: {attack}"
    return text


# Line-search postures worth a word on the Line row: 'either' says nothing and
# 'lethal' repeats the outcome.
_POSTURE_WORDS = ("attack", "hold")
_ALT_STEP_CHARS = 64


def _int_or_none(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _line_lives(line: dict[str, Any]) -> list[tuple[int, int | None]]:
    """(our life, turn of their attack) after each opponent attack in a searched line.

    The attack under way (``now_life``) comes first; every later one follows
    our step on ``turn``, so it lands on ``turn + 1``.
    """
    steps = [s for s in line.get("steps") or [] if isinstance(s, dict)]
    first = _int_value(steps[0].get("turn")) if steps else 0
    lives = []
    if _int_or_none(line.get("now_life")) is not None:
        lives.append((line["now_life"], first - 1 if first > 1 else None))
    for step in steps:
        life, turn = _int_or_none(step.get("life_after")), _int_value(step.get("turn"))
        if life is not None:
            lives.append((life, turn + 1 if turn > 0 else None))
    return lives


def _line_outcome(line: dict[str, Any], lives: list[tuple[int, int | None]]) -> str:
    """'survive' / 'dead T17' / 'lethal T15' for one searched line ('' when unknown)."""
    outcome = str(line.get("outcome") or "")
    if outcome == "alive":
        return "survive"
    if outcome == "dead":
        turn = next((t for life, t in lives if life <= 0), None)
        return f"dead T{turn}" if turn else "dead"
    if outcome == "win":
        for step in line.get("steps") or []:
            opp_life = _int_or_none(step.get("opp_life_after")) if isinstance(step, dict) else None
            turn = _int_value(step.get("turn")) if opp_life is not None and opp_life <= 0 else 0
            if turn > 0:
                return f"lethal T{turn}"
        return "lethal"
    return ""


def _line_chain(lives: list[tuple[int, int | None]], *, turns: bool) -> str:
    """'7 → 5 (T13, T15)': our life after each of their attacks (0 once dead)."""
    text = " → ".join(str(max(0, life)) for life, _ in lives)
    if turns and lives and all(t for _, t in lives):
        text += f" ({', '.join(f'T{t}' for _, t in lives)})"
    return text


def _line_step_text(step: dict[str, Any]) -> str:
    """One searched turn from the payload, like ``line_search.Step.text`` (no targets)."""
    modes = step.get("modes") if isinstance(step.get("modes"), dict) else {}
    parts = [str(step.get("land") or "")]
    for name in step.get("casts") or []:
        mode = str(modes.get(name) or "")
        parts.append(f"{name} ({mode})" if mode else str(name))
    parts += [f"landcycle {name}" for name in step.get("cycles") or []]
    text = " + ".join(p for p in parts if p)
    attack = [str(a) for a in step.get("attack") or [] if a]
    if attack:
        text += f"{', ' if text else ''}attack with {', '.join(attack)}"
    held = [str(h) for h in step.get("held") or [] if h]
    return (text or "no play") + (f", hold {', '.join(held)}" if held else "")


def _line_rows(facts: dict[str, Any], label: Callable[[str], str]) -> list[str]:
    """The plan card's Line / Alt rows from the board facts' searched lines ([] without them)."""
    search = facts.get("search") if isinstance(facts.get("search"), dict) else {}
    lines = [x for x in facts.get("lines") or [] if isinstance(x, dict)]
    if not lines or search.get("truncated"):
        return []
    rows = []
    best = lines[0]
    lives = _line_lives(best)
    outcome = _line_outcome(best, lives)
    bits = [_line_chain(lives, turns=True)]
    posture = str(facts.get("posture") or "")
    if posture in _POSTURE_WORDS:
        bits.append(posture)
    tail = " · ".join(b for b in bits if b)
    if outcome or tail:
        text = span(outcome, "bad" if best.get("outcome") == "dead" else None) if outcome else ""
        text += span((" · " if outcome and tail else "") + tail)
        rows.append(block(label("Line") + text, size="caption"))
    if len(lines) > 1:
        alt = lines[1]
        steps = [s for s in alt.get("steps") or [] if isinstance(s, dict)]
        head = _line_step_text(steps[0]) if steps else str(alt.get("summary") or "").split(" — ")[0]
        if len(head) > _ALT_STEP_CHARS:
            head = head[: _ALT_STEP_CHARS - 1].rstrip(" ,;+") + "…"
        alt_lives = _line_lives(alt)
        alt_outcome = _line_outcome(alt, alt_lives)
        text = ": ".join(b for b in (head, _line_chain(alt_lives, turns=False)) if b)
        if alt_outcome and alt_outcome != "survive":
            text += f" · {alt_outcome}"
        if text:
            rows.append(block(label("Alt") + span(text, "muted"), size="caption"))
    return rows


def _outlook_html(outlook: dict[str, Any]) -> str:
    """A qualitative outlook: the internal heuristic score is not a win probability."""
    pct = max(0, min(100, int(outlook.get("pct") or 0)))
    tone = str(outlook.get("tone") or "muted")
    filled = int(round(pct / 10))
    bar = span("▮" * filled, tone, weight=700) + span("▯" * (10 - filled), "muted")
    text = f" {outlook.get('label') or 'unknown'}"
    trend = [p for p in (outlook.get("trend") or []) if isinstance(p, (list, tuple)) and len(p) == 2]
    arrow = ""
    if len(trend) >= 2:
        delta = pct - int(trend[-2][1])
        if abs(delta) >= 5:
            arrow = f" · {'improving' if delta > 0 else 'declining'} since T{trend[-2][0]}"
    return bar + span(text, tone, weight=600) + (span(arrow, "muted") if arrow else "")


def _plan_status_html(status: dict[str, Any]) -> str:
    """'formed T8' in good, 'forming… 6s' in warn, 'NO GAME PLAN' in bad, with the last attempt's outcome."""
    state = str(status.get("state") or "none")
    outcome = str(status.get("last_outcome") or "")
    if state == "ready":
        age = int(status.get("age_turns") or 0)
        text = f"formed T{status.get('turn_formed')}" + (f", {age} turns old" if age >= 4 else "")
        if status.get("effort") == "low":
            text += " (quick)"
        tone = "warn" if age >= 4 else "good"
        if status.get("inflight"):
            text += f" · updating ({status.get('inflight_s', 0)}s)"
        return span(text, tone, weight=600)
    if state == "forming":
        text = f"forming… {status.get('inflight_s', 0)}s"
        if status.get("inflight_for_turn"):
            text += f" for T{status['inflight_for_turn']}"
        html = span(text, "warn", weight=600)
    else:
        html = span("NO GAME PLAN", "bad", weight=700)
    attempts, cancels = int(status.get("attempts") or 0), int(status.get("cancels") or 0)
    detail = []
    if attempts:
        detail.append(f"{attempts} attempt{'s' if attempts != 1 else ''}")
    if cancels:
        detail.append(f"{cancels} cancelled")
    if outcome and outcome != "ok":
        detail.append(f"last: {outcome}")
    if detail:
        html += span(" · " + ", ".join(detail), "muted")
    return html


_NOW_EMPTY = "Advice shows up here when you have a decision to make."
_BUG_REPORT_LABEL = "Report bug"


def _str_value(value: Any, default: str = "") -> str:
    if value is None:
        return default
    return str(value).strip()


def _int_value(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _pretty_phase(phase: str) -> str:
    if phase in {"None", "Phase_None", "Step_None"}:
        return ""
    text = phase.replace("Phase_", "").replace("Step_", " ").strip()
    return re.sub(r"(?<=[a-z])(?=[A-Z0-9])", " ", text)


def _plural(count: int, word: str) -> str:
    return f"{count} {word}" if count == 1 else f"{count} {word}s"


def _caption(text: str) -> QLabel:
    label = QLabel(text.upper())
    label.setProperty("role", "caption")
    return label


def _card() -> tuple[QFrame, QVBoxLayout]:
    frame = QFrame()
    frame.setProperty("card", True)
    layout = QVBoxLayout(frame)
    layout.setContentsMargins(10, 4, 10, 4)
    layout.setSpacing(4)
    return frame, layout


def _divider() -> QFrame:
    line = QFrame()
    line.setProperty("divider", True)
    return line


class VoiceStylePopover(QFrame):
    """Pop-up panel behind the ⋯ button: voice, speed, style, detail, mute.

    Clicking a setting cycles it in place; the panel stays open until the
    user clicks elsewhere.
    """

    def __init__(self, parent: QWidget, title: str = "Voice & style") -> None:
        super().__init__(parent, Qt.Popup)
        self.setObjectName("voiceStylePopover")
        self.setAttribute(Qt.WA_StyledBackground, True)
        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(6, 8, 6, 6)
        self._layout.setSpacing(1)
        heading = _caption(title)
        heading.setContentsMargins(10, 0, 0, 4)
        self._layout.addWidget(heading)
        self.setMinimumWidth(220)

    def add_button(self, button: QPushButton) -> None:
        button.setProperty("variant", "menuitem")
        self._layout.addWidget(button)

    def add_divider(self) -> None:
        self._layout.addSpacing(3)
        self._layout.addWidget(_divider())
        self._layout.addSpacing(3)

    def popup_from(self, anchor: QWidget) -> None:
        self.adjustSize()
        top_right = anchor.mapToGlobal(QPoint(anchor.width(), 0))
        x = top_right.x() - self.width()
        y = top_right.y() - self.height() - 4
        screen = anchor.screen()
        if screen is not None:
            avail = screen.availableGeometry()
            if y < avail.top():
                y = anchor.mapToGlobal(QPoint(0, anchor.height())).y() + 4
            x = max(avail.left(), min(x, avail.right() - self.width()))
        self.move(x, y)
        self.show()


class CompactCoachPanel(QWidget):
    """Svelte, single-column sidebar layout of the MTGA Coach HUD (320px minimum width)."""

    repair_requested = Signal()
    performance_requested = Signal()
    leaderboard_requested = Signal()
    restart_requested = Signal()
    reload_engine_requested = Signal()
    autopilot_bug_requested = Signal()
    deck_suggestions_requested = Signal()
    modify_deck_requested = Signal(dict)
    choose_deck_requested = Signal(dict)
    limited_builder_requested = Signal(dict)

    _PERTINENT_LOG_ROLES = frozenset({"spoken", "error", "status", "advice"})

    def __init__(self, session: CoachSession | None = None, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setMinimumWidth(320)
        self._settings = settings.get_settings()
        self._session = session or CoachSession(self)
        self._bug_report_dialog_open = False
        self._pending_discord_bug_dialog = False
        self._pending_clipboard_debug_report = False
        self._last_bug_report_path = ""
        self._dot_values: dict[str, str] = {}
        self._auto_queue_enabled = bool(self._settings.get("auto_queue_enabled", False))
        self._auto_queue_detail = "Waiting for coaching to start." if self._auto_queue_enabled else ""
        self._startup_status: dict[str, Any] = {}
        # Latest backend-health snapshot (#215): transient trouble renders as
        # a small status line, never as the startup card.
        self._backend_health: dict[str, Any] = {}
        self._startup_elapsed_s = 0.0
        self._startup_updated_at = time.monotonic()
        self._startup_timer = QTimer(self)
        self._startup_timer.setInterval(1000)
        self._startup_timer.timeout.connect(self._render_startup_status)
        # Auto-concede countdown (engine "concede_countdown" events).
        self._concede: dict[str, Any] = {}
        self._concede_deadline = 0.0
        self._concede_since = 0.0
        self._concede_timer = QTimer(self)
        self._concede_timer.setInterval(250)
        self._concede_timer.timeout.connect(self._render_concede)
        # Takes a finished countdown's banner down after a few seconds.
        self._concede_clear_timer = QTimer(self)
        self._concede_clear_timer.setSingleShot(True)
        self._concede_clear_timer.timeout.connect(self._clear_concede)
        self._concede_style = ""
        self._game_plan: dict[str, Any] = {}
        self._latest_advice: tuple[str, str] | None = None
        self._debug_logging = bool(self._settings.get("desktop_debug_logging", False))
        # Chronological (oldest first): (HH:MM, text, role).
        self._activity_history: list[tuple[str, str, str]] = []
        # Chronological (oldest first): (HH:MM:SS, speaker, text).
        self._subtitle_history: list[tuple[str, str, str]] = []
        # Unified Command Deck stream entries (oldest first; rendered newest-first).
        self._stream_entries: list[dict[str, Any]] = []
        self._stream_filter: str = "all"
        self._last_streamed_plan_sig: str = ""
        # Dual-brain live inference telemetry (GPU 1 Strategic + GPU 0 Tactical).
        self._strategy_telemetry: dict[str, Any] = {
            "state": "idle",
            "in_flight_since": 0.0,
            "landed": 0,
            "failed": 0,
            "last_ms": None,
            "last_rtok": None,
            "last_otok": None,
            "last_cached": None,
            "last_finish": "",
            "last_turn": None,
            "last_reason": "",
            "last_error": "",
        }
        self._tactical_telemetry: dict[str, Any] = {
            "state": "idle",
            "calls": 0,
            "errors": 0,
            "last_ms": None,
            "last_rtok": None,
            "last_call_class": "",
            "last_finish": "",
            "last_at": 0.0,
            "last_error": "",
        }
        self._strategy_thinking_timer = QTimer(self)
        self._strategy_thinking_timer.setInterval(1000)
        self._strategy_thinking_timer.timeout.connect(self._render_inference_health)
        self._subtitles_follow_latest = True
        self._subtitles_updating = False
        self._last_state: dict[str, Any] = {}
        self._last_mcts: Any = None
        self._last_plan: Any = None
        self._now: tuple[str, str] | None = None
        self._active_limited_preview: dict[str, Any] = {}
        self._active_deck_screen_context: dict[str, Any] = {}

        self._build_ui()
        self._wire_session()
        for signal in (
            self._session.statusChanged,
            self._session.startupStatusChanged,
            self._session.backendHealthChanged,
            self._session.concedeCountdownChanged,
        ):
            signal.connect(self._refresh_companion)
        theme.on_theme_changed(self._restyle)

    @property
    def session(self) -> CoachSession:
        return self._session

    # ------------------------------------------------------------------
    # Layout
    # ------------------------------------------------------------------
    def _build_ui(self) -> None:
        shell = QVBoxLayout(self)
        shell.setContentsMargins(0, 0, 0, 0)
        shell.setSpacing(0)
        self.content_body = QWidget()
        root = QVBoxLayout(self.content_body)
        root.setContentsMargins(8, 8, 8, 8)
        root.setSpacing(8)
        shell.addWidget(self.content_body)

        # Turn strip: whose turn, turn number, phase.
        self.turn_strip = QLabel("Waiting for MTGA…")
        self.turn_strip.setObjectName("turnStrip")
        self.turn_strip.setProperty("who", "none")
        self.turn_strip.setAlignment(Qt.AlignCenter)
        self.turn_strip.setWordWrap(True)
        root.addWidget(self.turn_strip)

        self.rank_details = Disclosure("Rank & recent matches")
        self.rank_strip = RankStrip(self)
        self.rank_details.content.addWidget(self.rank_strip)

        # Status chips: model and game source.
        self.status_row = QWidget()
        chips = FlowLayout(self.status_row)
        chips.setSpacing(6)
        self.model_chip = self._make_chip()
        self.source_chip = self._make_chip()
        for chip in (self.model_chip, self.source_chip):
            chips.addWidget(chip)
        root.addWidget(self.status_row)
        self.commentary_label = QLabel()
        self.commentary_label.setTextFormat(Qt.PlainText)
        self.commentary_label.setWordWrap(True)
        self.commentary_label.hide()
        root.addWidget(self.commentary_label)

        # Keep startup visible even when a model name or game state has arrived.
        # Neither of those means the coaching request path is ready yet.
        self.startup_banner, startup_layout = _card()
        self.startup_banner.setObjectName("startupBanner")
        self.startup_label = QLabel()
        self.startup_label.setObjectName("startupStatusLabel")
        self.startup_label.setTextFormat(Qt.RichText)
        self.startup_label.setWordWrap(True)
        self.startup_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        startup_layout.addWidget(self.startup_label)
        from arenamcp.support import contact_support

        support = QPushButton("Contact support…")
        support.clicked.connect(lambda: contact_support(self))
        startup_layout.addWidget(support)
        self.startup_banner.hide()
        root.addWidget(self.startup_banner)

        # Auto-concede countdown: the reason, seconds left and a Cancel button.
        self.concede_banner, concede_layout = _card()
        self.concede_banner.setObjectName("concedeBanner")
        self.concede_label = QLabel()
        self.concede_label.setObjectName("concedeLabel")
        self.concede_label.setTextFormat(Qt.RichText)
        self.concede_label.setWordWrap(True)
        concede_layout.addWidget(self.concede_label)
        self.concede_cancel_btn = QPushButton("Cancel — keep playing")
        self.concede_cancel_btn.setObjectName("concedeCancelButton")
        self.concede_cancel_btn.setProperty("variant", "primary")
        self.concede_cancel_btn.setToolTip("Stop the auto-concede and keep playing this game")
        self.concede_cancel_btn.clicked.connect(self._on_concede_cancel_clicked)
        concede_layout.addWidget(self.concede_cancel_btn)
        self.concede_banner.hide()
        root.addWidget(self.concede_banner)

        # Loss-streak / safeguard deck intervention card (both Auto-queue and manual play).
        self._active_deck_intervention: dict[str, Any] = {}
        self.deck_intervention_banner, intervention_layout = _card()
        self.deck_intervention_banner.setObjectName("deckInterventionBanner")
        self.deck_intervention_label = QLabel()
        self.deck_intervention_label.setObjectName("deckInterventionLabel")
        self.deck_intervention_label.setTextFormat(Qt.RichText)
        self.deck_intervention_label.setWordWrap(True)
        intervention_layout.addWidget(self.deck_intervention_label)
        intervention_btn_row = QWidget()
        intervention_btns = FlowLayout(intervention_btn_row)
        intervention_btns.setSpacing(6)
        self.intervention_modify_btn = QPushButton("Modify this deck")
        self.intervention_modify_btn.setObjectName("interventionModifyButton")
        self.intervention_modify_btn.setProperty("variant", "primary")
        self.intervention_modify_btn.setToolTip(
            "Open this deck in place with legality checks and Coach tune suggestions"
        )
        self.intervention_modify_btn.clicked.connect(self._on_intervention_modify_clicked)
        self.intervention_choose_btn = QPushButton("Choose a better deck")
        self.intervention_choose_btn.setObjectName("interventionChooseButton")
        self.intervention_choose_btn.setToolTip(
            "Compare stronger decks for this format against your cards and wildcards"
        )
        self.intervention_choose_btn.clicked.connect(self._on_intervention_choose_clicked)
        self.intervention_resume_btn = QPushButton("Resume queueing")
        self.intervention_resume_btn.setObjectName("interventionResumeButton")
        self.intervention_resume_btn.clicked.connect(self._clear_loss_safeguard)
        self.intervention_dismiss_btn = QPushButton("Dismiss")
        self.intervention_dismiss_btn.setObjectName("interventionDismissButton")
        self.intervention_dismiss_btn.clicked.connect(self._dismiss_deck_intervention)
        for btn in (
            self.intervention_modify_btn,
            self.intervention_choose_btn,
            self.intervention_resume_btn,
            self.intervention_dismiss_btn,
        ):
            intervention_btns.addWidget(btn)
        intervention_layout.addWidget(intervention_btn_row)
        self.deck_intervention_banner.hide()
        root.addWidget(self.deck_intervention_banner)

        # Limited Pool Detected prompt card (non-intrusive alternative to auto-popping modal).
        self.limited_pool_banner, limited_pool_layout = _card()
        self.limited_pool_banner.setObjectName("limitedPoolBanner")
        self.limited_pool_label = QLabel()
        self.limited_pool_label.setObjectName("limitedPoolLabel")
        self.limited_pool_label.setTextFormat(Qt.PlainText)
        self.limited_pool_label.setWordWrap(True)
        limited_pool_layout.addWidget(self.limited_pool_label)
        limited_pool_btns = QHBoxLayout()
        limited_pool_btns.setContentsMargins(0, 0, 0, 0)
        limited_pool_btns.setSpacing(6)
        self.limited_pool_open_btn = QPushButton("Open 40-Card Builder")
        self.limited_pool_open_btn.setObjectName("limitedPoolOpenButton")
        self.limited_pool_open_btn.setProperty("variant", "primary")
        self.limited_pool_open_btn.setToolTip(
            "Open the interactive 40-card Limited Deck Builder in Decks → Build a Deck"
        )
        self.limited_pool_open_btn.clicked.connect(self._on_limited_pool_open_clicked)
        self.limited_pool_dismiss_btn = QPushButton("Dismiss")
        self.limited_pool_dismiss_btn.setObjectName("limitedPoolDismissButton")
        self.limited_pool_dismiss_btn.clicked.connect(self._dismiss_limited_pool_prompt)
        limited_pool_btns.addWidget(self.limited_pool_open_btn)
        limited_pool_btns.addWidget(self.limited_pool_dismiss_btn)
        limited_pool_btns.addStretch(1)
        limited_pool_layout.addLayout(limited_pool_btns)
        self.limited_pool_banner.hide()

        # Arena Deck-Screen Context Companion chip (shows legality & Show Modifications shortcut).
        self.deck_screen_banner, deck_screen_layout = _card()
        self.deck_screen_banner.setObjectName("deckScreenBanner")
        self.deck_screen_label = QLabel()
        self.deck_screen_label.setObjectName("deckScreenLabel")
        self.deck_screen_label.setTextFormat(Qt.PlainText)
        self.deck_screen_label.setWordWrap(True)
        deck_screen_layout.addWidget(self.deck_screen_label)
        deck_screen_btns = QHBoxLayout()
        deck_screen_btns.setContentsMargins(0, 0, 0, 0)
        deck_screen_btns.setSpacing(6)
        self.deck_screen_modify_btn = QPushButton("Show Modifications")
        self.deck_screen_modify_btn.setObjectName("deckScreenModifyButton")
        self.deck_screen_modify_btn.setProperty("variant", "primary")
        self.deck_screen_modify_btn.setToolTip(
            "Open this deck in DecksTab editor with legality checks and Coach tune suggestions"
        )
        self.deck_screen_modify_btn.clicked.connect(self._on_deck_screen_modify_clicked)
        self.deck_screen_dismiss_btn = QPushButton("Dismiss")
        self.deck_screen_dismiss_btn.setObjectName("deckScreenDismissButton")
        self.deck_screen_dismiss_btn.clicked.connect(self._dismiss_deck_screen_context)
        deck_screen_btns.addWidget(self.deck_screen_modify_btn)
        deck_screen_btns.addWidget(self.deck_screen_dismiss_btn)
        deck_screen_btns.addStretch(1)
        deck_screen_layout.addLayout(deck_screen_btns)
        self.deck_screen_banner.hide()

        self.arena_status_label = QLabel()
        self.arena_status_label.setObjectName("arenaConnectionStatus")
        self.arena_status_label.setTextFormat(Qt.RichText)
        self.arena_status_label.setWordWrap(True)
        self.arena_status_label.hide()
        root.addWidget(self.arena_status_label)

        # Transient backend trouble (#215): "Model slow, retrying…" as a small
        # caption line. The red startup card stays reserved for real startup
        # failures; mid-match stalls recover on their own.
        self.backend_status_label = QLabel()
        self.backend_status_label.setObjectName("backendStatus")
        self.backend_status_label.setTextFormat(Qt.RichText)
        self.backend_status_label.setWordWrap(True)
        self.backend_status_label.hide()
        root.addWidget(self.backend_status_label)

        # Now card: the latest spoken advice, then the tactical line and plan.
        self.now_card, now_layout = _card()
        now_head = QHBoxLayout()
        now_head.addWidget(_caption("Your next decision"))
        now_head.addStretch()
        self.now_time = QLabel("")
        self.now_time.setProperty("role", "small")
        now_head.addWidget(self.now_time)
        now_layout.addLayout(now_head)

        self.now_text = SummaryLabel(_NOW_EMPTY, lines=1, role="emphasis")
        self.now_text.setObjectName("nowText")
        self.now_text.setProperty("role", "emphasis")
        self.now_text.setProperty("empty", False)
        self.now_text.setWordWrap(True)
        self.now_text.setTextInteractionFlags(Qt.TextSelectableByMouse)
        now_layout.addWidget(self.now_text)
        self.priority_label = SummaryLabel()
        now_layout.addWidget(self.priority_label)
        self.now_reason = text_label()
        now_layout.addWidget(self.now_reason)
        self.watch_label = text_label()
        self.watch_label.setProperty("tone", "warn")
        now_layout.addWidget(self.watch_label)
        self.plan_details = Disclosure("Plan & advice details")
        self.advice_detail = text_label(role="body")
        self.plan_details.content.addWidget(self.advice_detail)

        self.now_divider = _divider()
        self.now_divider.hide()
        now_layout.addWidget(self.now_divider)

        self.mcts_pill_label = QLabel()
        self.mcts_pill_label.setObjectName("mctsPillLabel")
        self.mcts_pill_label.setWordWrap(True)
        self.mcts_pill_label.setTextFormat(Qt.RichText)
        self.mcts_pill_label.setToolTip(
            "Rule-of-thumb suggestion from the heuristic hints (not a simulation)"
        )
        self.mcts_pill_label.hide()
        self.plan_details.content.addWidget(self.mcts_pill_label)

        self.turn_plan_label = QLabel()
        self.turn_plan_label.setObjectName("turnPlanLabel")
        self.turn_plan_label.setWordWrap(True)
        self.turn_plan_label.setTextFormat(Qt.RichText)
        self.turn_plan_label.hide()
        self.plan_details.content.addWidget(self.turn_plan_label)

        # Strategy: role (who's the beatdown), clocks, and the 3-turn plan.
        self.game_plan_label = QLabel()
        self.game_plan_label.setObjectName("gamePlanLabel")
        self.game_plan_label.setWordWrap(True)
        self.game_plan_label.setTextFormat(Qt.RichText)
        self.game_plan_label.hide()
        self.plan_details.content.addWidget(self.game_plan_label)
        root.addWidget(self.now_card)
        self.strategy_view = StrategyView()
        self.strategy_view.hide()
        self.strategy_view.scale.set_motion(bool(self._settings.get("desktop_animate_outlook", True)))
        root.addWidget(self.strategy_view)
        root.addWidget(self.plan_details)
        self.position_summary = SummaryLabel(role="body")
        root.addWidget(self.position_summary)

        # Board card: sized to its content.
        board_card, board_layout = _card()
        self.game_state_view = QLabel()
        self.game_state_view.setObjectName("gameStateView")
        self.game_state_view.setTextFormat(Qt.RichText)
        self.game_state_view.setWordWrap(True)
        self.game_state_view.setTextInteractionFlags(Qt.TextSelectableByMouse)
        board_layout.addWidget(self.game_state_view)
        self.board_details = Disclosure("Hand & board")
        self.board_details.content.addWidget(board_card)
        root.addWidget(self.board_details)

        # Feed card: proactive advice and chronological activity log.
        feed_card, feed_layout = _card()
        feed_head = QHBoxLayout()
        self.feed_caption = _caption("Activity history")
        feed_head.addWidget(self.feed_caption)
        feed_head.addStretch()
        self.latest_feed_btn = QPushButton("Latest ↓")
        self.latest_feed_btn.setToolTip("Show the newest entry and keep following the feed")
        self.latest_feed_btn.hide()
        self.latest_feed_btn.clicked.connect(self._follow_feed_latest)
        feed_head.addWidget(self.latest_feed_btn)
        feed_layout.addLayout(feed_head)

        self.log_view = QTextEdit()
        self.log_view.setObjectName("logView")
        self.log_view.setProperty("bare", True)
        self.log_view.setReadOnly(True)
        self.log_view.setMinimumHeight(90)
        self.log_view.setMaximumHeight(220)
        self._feed_follow_latest = True
        self._feed_updating = False
        self.log_view.verticalScrollBar().valueChanged.connect(self._on_feed_scrolled)
        self.log_view.verticalScrollBar().rangeChanged.connect(self._on_feed_range_changed)
        feed_layout.addWidget(self.log_view, 1)

        self.latest_event = text_label()
        root.addWidget(self.latest_event)
        self.feed_details = Disclosure("Activity history")
        self.feed_details.content.addWidget(feed_card)
        root.addWidget(self.feed_details)

        # Primary controls.
        self.primary_controls = QWidget()
        controls = FlowLayout(self.primary_controls)
        controls.setContentsMargins(8, 8, 8, 8)
        controls.setSpacing(6)
        self.ap_btn = QPushButton("Enable autoplay")
        self.ap_btn.setObjectName("apButton")
        self.ap_btn.setProperty("state", "off")
        self.ap_btn.setToolTip("Toggle autoplay — automatically plays the current match")
        self.ap_btn.clicked.connect(self._session.toggle_autopilot)
        controls.addWidget(self.ap_btn)

        self.auto_queue_btn = QPushButton()
        self.auto_queue_btn.setObjectName("autoQueueButton")
        self.auto_queue_btn.setToolTip(
            "After each match, queue again with the most recently played queue and deck. "
            "Stops after three consecutive match losses. Requires Autoplay to be on."
        )
        self.auto_queue_btn.clicked.connect(self._toggle_auto_queue)
        self.after_match_popover = VoiceStylePopover(self, "After this match")
        self.after_match_popover.setAccessibleName("After this match")
        self.after_match_popover.add_button(self.auto_queue_btn)
        self.auto_queue_winning_btn = QPushButton("Queue mode: Same deck")
        self.auto_queue_winning_btn.setObjectName("autoQueueWinningButton")
        self.auto_queue_winning_btn.setProperty("state", "off")
        self.auto_queue_winning_btn.setToolTip(
            "Cycle Auto-queue mode between Same deck, Winning decks, and Draft / Event."
        )
        self.auto_queue_winning_btn.clicked.connect(self._toggle_auto_queue_winning)
        self.after_match_popover.add_button(self.auto_queue_winning_btn)
        self.choose_event_btn = QPushButton("Choose event…")
        self.choose_event_btn.setObjectName("chooseEventButton")
        self.choose_event_btn.setToolTip("Inspect available MTG Arena events and choose what to play")
        self.choose_event_btn.clicked.connect(self._open_event_mode_picker)
        self.after_match_popover.add_button(self.choose_event_btn)
        self.choose_event_btn.setVisible(self._current_auto_queue_mode() == "draft")
        self.loss_limit_btn = QPushButton()
        self.loss_limit_btn.setObjectName("lossLimitButton")
        self.loss_limit_btn.setToolTip(
            "Cycle how many consecutive match losses pause Auto-queue (3, 5, 7, or Off)."
        )
        self.loss_limit_btn.clicked.connect(self._cycle_auto_queue_loss_limit)
        self._render_loss_limit_button()
        self.after_match_popover.add_button(self.loss_limit_btn)
        self.after_match_btn = QPushButton("After match…")
        self.after_match_btn.setObjectName("afterMatchButton")
        self.after_match_btn.clicked.connect(
            lambda: self.after_match_popover.popup_from(self.after_match_btn)
        )
        controls.addWidget(self.after_match_btn)
        self._grind_enabled = False
        self.auto_quest_btn = QPushButton("Grind: Off")
        self.auto_quest_btn.setToolTip(
            "Complete quests, then earn remaining daily and weekly mastery XP. Requires Autoplay and an initial match."
        )
        self.auto_quest_btn.clicked.connect(self._configure_auto_quest)
        self.after_match_popover.add_button(self.auto_quest_btn)

        self.stop_speech_btn = QPushButton("Stop speech")
        self.stop_speech_btn.setObjectName("stopSpeechButton")
        self.stop_speech_btn.setToolTip("Stop speaking")
        self.stop_speech_btn.setAccessibleName("Stop speaking")
        self.stop_speech_btn.clicked.connect(self._session.stop_speaking)
        controls.addWidget(self.stop_speech_btn)

        self.more_btn = QPushButton("Speech && voices")
        self.more_btn.setObjectName("moreButton")
        self.more_btn.setToolTip(
            "Voice engine, advice or announcers, volume (0% = silent subtitles), and voice preview"
        )
        self.more_btn.clicked.connect(self._show_voice_style)
        controls.addWidget(self.more_btn)
        shell.addWidget(self.primary_controls)

        self.auto_queue_status_label = QLabel()
        self.auto_queue_status_label.setObjectName("autoQueueStatus")
        self.auto_queue_status_label.setTextFormat(Qt.RichText)
        self.auto_queue_status_label.setWordWrap(True)
        self.after_match_popover._layout.addWidget(self.auto_queue_status_label)
        self._render_auto_queue_status()
        self.auto_quest_status_label = QLabel("Grind: Off")
        self.auto_quest_status_label.setTextFormat(Qt.PlainText)
        self.auto_quest_status_label.setWordWrap(True)
        self.after_match_popover._layout.addWidget(self.auto_quest_status_label)
        self.auto_quest_status_label.hide()

        self.clear_safeguard_btn = QPushButton("Clear safeguard && resume")
        self.clear_safeguard_btn.setObjectName("clearSafeguardButton")
        self.clear_safeguard_btn.setToolTip(
            "Reset the consecutive-loss safeguard counter and resume Auto-queue"
        )
        self.clear_safeguard_btn.clicked.connect(self._clear_loss_safeguard)
        self.after_match_popover.add_button(self.clear_safeguard_btn)
        self.clear_safeguard_btn.hide()

        self.safeguard_decks_btn = QPushButton("Suggest decks (cards && wildcards)…")
        self.safeguard_decks_btn.setObjectName("safeguardDecksButton")
        self.safeguard_decks_btn.setToolTip(
            "Compare stronger Standard & Brawl decks against cards you own and wildcards collected"
        )
        self.safeguard_decks_btn.clicked.connect(self._open_safeguard_deck_suggestions)
        self.after_match_popover.add_button(self.safeguard_decks_btn)
        self.safeguard_decks_btn.hide()

        self.help_details = Disclosure("Help & settings")
        self.autopilot_bug_btn = QPushButton("Autopilot bug")
        self.autopilot_bug_btn.setObjectName("autopilotBugButton")
        self.autopilot_bug_btn.setProperty("variant", "flat")
        self.autopilot_bug_btn.setToolTip(
            "Report an incorrect autoplay decision with the current game context"
        )
        self.autopilot_bug_btn.clicked.connect(self._on_autopilot_bug_clicked)
        self.help_details.content.addWidget(self.autopilot_bug_btn)
        self.autopilot_report_link = QLabel()
        self.autopilot_report_link.setWordWrap(True)
        self.autopilot_report_link.setTextFormat(Qt.RichText)
        self.autopilot_report_link.setTextInteractionFlags(Qt.TextBrowserInteraction)
        self.autopilot_report_link.setOpenExternalLinks(True)
        self.autopilot_report_link.hide()
        root.addWidget(self.autopilot_report_link)

        # Keep reporting and recovery controls directly accessible.
        recovery_controls = FlowLayout()
        recovery_controls.setSpacing(6)
        self.bug_report_btn = QPushButton(_BUG_REPORT_LABEL)
        self.bug_report_btn.setObjectName("bugReportButton")
        self.bug_report_btn.setStyleSheet("padding: 3px 6px;")
        self.bug_report_btn.setToolTip(
            "Report a bug to MTGA Coach Discord (press F12 or Ctrl+Shift+D for a local debug snapshot)"
        )
        self.bug_report_btn.clicked.connect(self._on_bug_report_clicked)
        recovery_controls.addWidget(self.bug_report_btn)
        self.support_btn = QPushButton("Contact support")
        self.support_btn.setStyleSheet("padding: 3px 6px;")
        self.support_btn.clicked.connect(lambda: contact_support(self))
        recovery_controls.addWidget(self.support_btn)

        self.reload_engine_btn = QPushButton("Reload engine")
        self.reload_engine_btn.setObjectName("reloadEngineButton")
        self.reload_engine_btn.setStyleSheet("padding: 3px 6px;")
        self.reload_engine_btn.setToolTip("Apply coaching-code fixes; keep Arena and this window open.")
        self.reload_engine_btn.clicked.connect(self.reload_engine_requested.emit)
        recovery_controls.addWidget(self.reload_engine_btn)

        self.restart_btn = QPushButton("Restart Coach")
        self.restart_btn.setObjectName("restartCoachButton")
        self.restart_btn.setStyleSheet("padding: 3px 6px;")
        self.restart_btn.setToolTip("Reload the Coach app and coaching engine. MTGA stays open.")
        self.restart_btn.clicked.connect(self.restart_requested.emit)
        recovery_controls.addWidget(self.restart_btn)

        self.update_btn = SummaryButton("Update")
        self.update_btn.setStyleSheet("padding: 3px 6px;")
        self.update_btn.hide()  # The managed host enables the update controls.
        recovery_controls.addWidget(self.update_btn)
        self.help_details.content.addLayout(recovery_controls)
        self.animate_outlook = QCheckBox("Animate outlook changes")
        self.animate_outlook.setChecked(bool(self._settings.get("desktop_animate_outlook", True)))
        self.animate_outlook.toggled.connect(self._set_outlook_motion)
        self.help_details.content.addWidget(self.animate_outlook)
        root.addWidget(self.help_details)
        root.addWidget(self.rank_details)
        root.addStretch()

        self._build_voice_style_popover()
        self._refresh_status_dots()
        self._render_board({})
        self._install_companion_layout()

    def _install_companion_layout(self) -> None:
        """Unified single-view Command Deck shell: fixed top half, scrollable Match Stream below."""
        shell = self.layout()
        shell.removeWidget(self.content_body)
        self.content_body.hide()  # Legacy labels are data sources, never a second UI.
        old_controls = self.primary_controls
        shell.removeWidget(old_controls)
        old_controls.hide()
        # Bounded chrome: fixed-height top deck prevents jitter while the
        # unified Match Stream absorbs all vertical growth.
        shell.setContentsMargins(8, 1, 8, 1)
        shell.setSpacing(1)
        shell.addWidget(self.rank_strip)
        self.rank_strip.show()

        # Header bar: live turn strip + single ⚙ Settings gear button.
        self.header_row = QWidget()
        header_layout = QHBoxLayout(self.header_row)
        header_layout.setContentsMargins(0, 0, 0, 0)
        header_layout.setSpacing(4)
        self.turn_strip.setFixedHeight(26)
        self.turn_strip.setWordWrap(False)
        header_layout.addWidget(self.turn_strip, 1)

        self.settings_gear_btn = QPushButton("⚙")
        self.settings_gear_btn.setObjectName("settingsGearButton")
        self.settings_gear_btn.setAccessibleName("Settings and tools")
        self.settings_gear_btn.setToolTip("Settings, quick toggles, views & bug reports")
        self.settings_gear_btn.setProperty("compactRecovery", True)
        self.settings_gear_btn.setFixedSize(26, 26)
        self.settings_gear_btn.setStyleSheet(
            "QPushButton { padding: 0px 2px; } QPushButton::menu-indicator { image: none; width: 0px; }"
        )
        header_layout.addWidget(self.settings_gear_btn)
        self.header_row.setFixedHeight(28)
        shell.addWidget(self.header_row)

        # Dual-Brain Inference Health strip (GPU 1 Strategic + GPU 0 Tactical).
        self.inference_strip = QWidget()
        self.inference_strip.setObjectName("inferenceHealthStrip")
        inf_layout = QHBoxLayout(self.inference_strip)
        inf_layout.setContentsMargins(0, 0, 0, 0)
        inf_layout.setSpacing(4)
        self.strategy_health_pill = SummaryLabel("● Strategy · Ready", role="small")
        self.strategy_health_pill.setObjectName("strategyHealthPill")
        self.strategy_health_pill.setProperty("chip", True)
        self.strategy_health_pill.setProperty("tone", "muted")
        self.strategy_health_pill.setToolTip(
            "Strategic planner (thinking ON): forms and refreshes your 2–3 turn game plan."
        )
        self.tactical_health_pill = SummaryLabel("● Tactical · Ready", role="small")
        self.tactical_health_pill.setObjectName("tacticalHealthPill")
        self.tactical_health_pill.setProperty("chip", True)
        self.tactical_health_pill.setProperty("tone", "muted")
        self.tactical_health_pill.setToolTip(
            "Tactical engine: fast routine plays + bounded thinking on pivotal turns."
        )
        inf_layout.addWidget(self.strategy_health_pill, 1)
        inf_layout.addWidget(self.tactical_health_pill, 1)
        self.inference_strip.setFixedHeight(22)
        shell.addWidget(self.inference_strip)

        self.notice_row = QWidget()
        row = QHBoxLayout(self.notice_row)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(4)
        self.notice_button = SummaryButton("Coach starting…")
        self.notice_button.setProperty("variant", "flat")
        self.notice_button.clicked.connect(lambda: self._show_detail("status"))
        row.addWidget(self.notice_button, 1)
        row.addWidget(self.concede_cancel_btn)
        self.concede_cancel_btn.hide()
        self.notice_row.setFixedHeight(24)
        shell.addWidget(self.notice_row)
        shell.addWidget(self.deck_screen_banner)
        shell.addWidget(self.limited_pool_banner)

        # Essential information uses stable line budgets, even while stale or idle.
        self.now_reason.setParent(self.content_body)
        self.watch_label.setParent(self.content_body)
        self.now_reason.hide()
        self.watch_label.hide()
        now_lay = self.now_card.layout()
        now_lay.setContentsMargins(8, 2, 8, 2)
        now_lay.setSpacing(0)
        now_lay.addWidget(self.position_summary)
        self.now_time.hide()
        shell.addWidget(self.now_card)
        self.now_card.show()
        shell.addWidget(self.strategy_view)
        self.strategy_view.show()

        self.workspace = QStackedWidget()
        self.workspace.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Ignored)
        self.workspace.setMinimumSize(0, 32)
        self.overview = QWidget()
        overview_layout = QVBoxLayout(self.overview)
        overview_layout.setContentsMargins(0, 2, 0, 0)
        overview_layout.setSpacing(4)

        # Keep legacy summary labels updated as hidden data mirrors for compatibility.
        self.overview_board = SummaryLabel(lines=3)
        self.overview_reason = SummaryLabel(lines=2)
        self.overview_event = SummaryLabel(lines=2)
        for label in (self.overview_board, self.overview_reason, self.overview_event):
            label.setParent(self.content_body)
            label.hide()

        # Inline filter chips for the unified Match Stream (All · Plays · Subtitles · Plans · Board · Leaders).
        filter_row = QHBoxLayout()
        filter_row.setContentsMargins(0, 0, 0, 0)
        filter_row.setSpacing(3)
        self.stream_filter_buttons: dict[str, QPushButton] = {}
        self.detail_buttons = {}
        for key, title, tip in (
            ("all", "All", "Unified chronological stream of plays, advice, subtitles, and strategic plans"),
            ("play", "Plays", "Coach plays, advice, and autopilot decisions"),
            ("subtitle", "Subtitles", "Live spoken captions from Coach and commentators"),
            ("plan", "Plans", "Strategic game-plan updates with latency and reasoning budgets"),
            ("board", "Board", "Current hand, life totals, and battlefield snapshot"),
        ):
            btn = QPushButton(title)
            btn.setObjectName(f"streamFilter_{key}")
            btn.setCheckable(True)
            btn.setChecked(key == "all")
            btn.setToolTip(tip)
            btn.setMinimumWidth(0)
            btn.setProperty("compactRecovery", True)
            btn.clicked.connect(lambda checked=False, f=key: self._set_stream_filter(f))
            self.stream_filter_buttons[key] = btn
            filter_row.addWidget(btn, 1)
        leaders_btn = QPushButton("Leaders")
        leaders_btn.setToolTip("Open community Leaderboard, Winning Decks, and mtgacoach.com Profile")
        leaders_btn.setMinimumWidth(0)
        leaders_btn.setProperty("compactRecovery", True)
        leaders_btn.clicked.connect(self.leaderboard_requested.emit)
        self.detail_buttons["leaders"] = leaders_btn
        self.detail_buttons["subtitles"] = self.stream_filter_buttons["subtitle"]
        self.detail_buttons["board"] = self.stream_filter_buttons["board"]
        self.detail_buttons["activity"] = self.stream_filter_buttons["all"]
        self.detail_buttons["settings"] = self.settings_gear_btn
        filter_row.addWidget(leaders_btn, 1)
        overview_layout.addLayout(filter_row)

        # Unified Match Stream body (switches cleanly between chronological stream and inline Board view).
        self.stream_stack = QStackedWidget()
        self.stream_stack.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Ignored)
        self.stream_stack.setMinimumSize(1, 1)

        self.stream_view = QTextBrowser()
        self.stream_view.setObjectName("matchStreamView")
        self.stream_view.setProperty("bare", True)
        self.stream_view.setReadOnly(True)
        self.stream_view.setOpenLinks(False)
        self.stream_view.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.stream_view.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.stream_view.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Ignored)
        self.stream_view.setMinimumSize(1, 1)
        self.stream_stack.addWidget(self.stream_view)

        self.board_inline_view = QTextBrowser()
        self.board_inline_view.setObjectName("boardInlineView")
        self.board_inline_view.setProperty("bare", True)
        self.board_inline_view.setReadOnly(True)
        self.board_inline_view.setOpenLinks(False)
        self.board_inline_view.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.board_inline_view.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.board_inline_view.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Ignored)
        self.board_inline_view.setMinimumSize(1, 1)
        self.stream_stack.addWidget(self.board_inline_view)

        overview_layout.addWidget(self.stream_stack, 1)
        self.workspace.addWidget(self.overview)
        self.detail_pager = DetailPager()
        self.detail_pager.closed.connect(self._close_detail)
        self.detail_pager.linkActivated.connect(self._detail_link)
        # QSize(0, 0) is null, so Qt falls back to the document-driven
        # minimumSizeHint and page switches inflate the workspace minimum. A
        # real (non-null) minimum keeps the workspace reservation constant;
        # long content is disclosed through the pager's Next/Previous pages.
        self.detail_pager.browser.setMinimumSize(1, 1)
        self.workspace.addWidget(self.detail_pager)
        self.subtitles_page = QWidget()
        subtitles_layout = QVBoxLayout(self.subtitles_page)
        subtitles_layout.setContentsMargins(0, 0, 0, 0)
        subtitles_layout.setSpacing(4)
        sub_head = QHBoxLayout()
        self.subtitles_title = SummaryLabel("Subtitles · live speech", role="body")
        self.subtitles_live_btn = QPushButton("Live ↓")
        self.subtitles_live_btn.setToolTip("Jump to the latest spoken line and keep auto-following")
        self.subtitles_live_btn.hide()
        self.subtitles_live_btn.clicked.connect(self._follow_subtitles_latest)
        self.subtitles_back_btn = QPushButton("Back")
        self.subtitles_back_btn.clicked.connect(self._close_detail)
        sub_head.addWidget(self.subtitles_title, 1)
        sub_head.addWidget(self.subtitles_live_btn)
        sub_head.addWidget(self.subtitles_back_btn)
        subtitles_layout.addLayout(sub_head)
        self.subtitles_view = QTextBrowser()
        self.subtitles_view.setObjectName("subtitlesView")
        self.subtitles_view.setProperty("bare", True)
        self.subtitles_view.setReadOnly(True)
        self.subtitles_view.setOpenLinks(False)
        self.subtitles_view.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.subtitles_view.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.subtitles_view.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Ignored)
        self.subtitles_view.setMinimumSize(1, 1)
        self.subtitles_view.verticalScrollBar().valueChanged.connect(self._on_subtitles_scrolled)
        self.subtitles_view.verticalScrollBar().rangeChanged.connect(self._on_subtitles_range_changed)
        subtitles_layout.addWidget(self.subtitles_view, 1)
        self.workspace.addWidget(self.subtitles_page)
        self.settings_page = QWidget()
        settings_layout = QVBoxLayout(self.settings_page)
        settings_layout.setContentsMargins(0, 0, 0, 0)
        settings_layout.setSpacing(2)
        self.settings_back = QPushButton("Back")
        self.settings_back.clicked.connect(self._close_detail)
        settings_layout.addWidget(self.settings_back)
        settings_layout.addWidget(self.animate_outlook)
        settings_layout.addStretch()
        self.workspace.addWidget(self.settings_page)
        self._detail_kind = ""
        shell.addWidget(self.workspace, 1)
        self.strategy_view.detailRequested.connect(lambda: self._show_detail("paths"))
        self.rank_strip.history_requested.connect(self._show_rank_history)

        self.primary_controls = QWidget()
        footer = QVBoxLayout(self.primary_controls)
        footer.setContentsMargins(0, 0, 0, 0)
        footer.setSpacing(2)
        for buttons in (
            (self.ap_btn, self.more_btn),
            (self.stop_speech_btn, self.after_match_btn, self.autopilot_bug_btn),
            (self.bug_report_btn, self.reload_engine_btn, self.restart_btn),
        ):
            controls = QHBoxLayout()
            controls.setSpacing(4)
            for button in buttons:
                button.setStyleSheet("padding: 3px 3px;")
                button.setMinimumWidth(0)
                recovery = button in (self.bug_report_btn, self.reload_engine_btn, self.restart_btn)
                if recovery:
                    button.setProperty("compactRecovery", True)
                    button.setStyleSheet("")
                # Respect each recovery label's native font/style size before sharing surplus space.
                # Equal-width ignored hints clipped Reload engine on Linux at 320px.
                button.setSizePolicy(
                    QSizePolicy.Minimum if recovery else QSizePolicy.Ignored, QSizePolicy.Fixed
                )
                controls.addWidget(button, 1)
                button.show()
            footer.addLayout(controls)
        self.autopilot_bug_btn.setText("Autoplay bug")

        initial_vol = settings.clamp_voice_volume(
            getattr(self._session, "voice_volume", None),
            default=settings.clamp_voice_volume(self._settings.get("voice_volume", 1.0)),
        )
        initial_pct = max(0, min(100, int(round(initial_vol * 100))))
        self.volume_control = QWidget()
        self.volume_control.setObjectName("voiceVolumeRow")
        vol_layout = QHBoxLayout(self.volume_control)
        vol_layout.setContentsMargins(0, 0, 0, 0)
        vol_layout.setSpacing(6)
        vol_title = QLabel("Vol")
        vol_title.setProperty("role", "muted")
        self.volume_slider = QSlider(Qt.Horizontal)
        self.volume_slider.setObjectName("voiceVolumeSlider")
        self.volume_slider.setAccessibleName("Coach voice volume")
        self.volume_slider.setToolTip("Coach voice volume — set to 0% for silent Subtitles")
        self.volume_slider.setRange(0, 100)
        self.volume_slider.setSingleStep(5)
        self.volume_slider.setPageStep(10)
        self.volume_slider.setMinimumWidth(64)
        self.volume_slider.setValue(initial_pct)
        self.volume_value_label = QLabel(f"{initial_pct}%")
        self.volume_value_label.setFixedWidth(36)
        self.volume_value_label.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        vol_layout.addWidget(vol_title)
        vol_layout.addWidget(self.volume_slider, 1)
        vol_layout.addWidget(self.volume_value_label)
        self.volume_slider.valueChanged.connect(self._on_volume_slider_changed)
        self.volume_slider.sliderReleased.connect(self._on_volume_slider_released)
        footer.addWidget(self.volume_control)

        contact = QHBoxLayout()
        contact.addWidget(self.support_btn)
        self.support_btn.setProperty("variant", "flat")
        self.support_btn.show()
        contact.addStretch()
        contact.addWidget(self.update_btn, 1)
        policy = self.update_btn.sizePolicy()
        policy.setRetainSizeWhenHidden(True)
        self.update_btn.setSizePolicy(policy)
        footer.addLayout(contact)
        # Settle polished metrics before the first layout pass: late style
        # polish must never reflow the footer after the window has been sized.
        for button in self.findChildren(QPushButton):
            button.ensurePolished()
        shell.addWidget(self.primary_controls)
        self._refresh_companion()
        self._render_subtitles()
        self._render_stream()
        self._render_inference_health()
        self._fit_overview()

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        if hasattr(self, "workspace"):
            self._fit_overview()
            QTimer.singleShot(0, self._fit_overview)

    def _fit_overview(self) -> None:
        # Command Deck uses a single unified scrollable stream; keep overview
        # chrome fixed regardless of window height or live content updates.
        return

    def _set_stream_filter(self, kind: str) -> None:
        """Switch inline filter on the unified Match Stream (All / Plays / Subtitles / Plans / Board)."""
        self._stream_filter = kind
        if hasattr(self, "stream_filter_buttons"):
            for key, btn in self.stream_filter_buttons.items():
                btn.setChecked(key == kind)
        if hasattr(self, "workspace") and self.workspace.currentWidget() is not self.overview:
            self._detail_kind = ""
            self.workspace.setCurrentWidget(self.overview)
        if hasattr(self, "stream_stack"):
            if kind == "board":
                self.stream_stack.setCurrentWidget(self.board_inline_view)
                self._render_inline_board()
            else:
                self.stream_stack.setCurrentWidget(self.stream_view)
                self._render_stream()

    def _render_inline_board(self) -> None:
        if not hasattr(self, "board_inline_view"):
            return
        self.board_inline_view.document().setDefaultStyleSheet(theme.rich_text_css())
        content = self.game_state_view.text()
        if not content:
            content = block(span("Waiting for match board state…", "muted"), size="caption")
        self.board_inline_view.setHtml(content)

    def _append_stream_entry(
        self,
        *,
        kind: str,
        badge: str,
        text: str,
        meta: str = "",
        tone: str = "text",
        badge_tone: str = "accent",
    ) -> None:
        clean = (text or "").strip()
        if not clean:
            return
        stamp = datetime.datetime.now().strftime("%H:%M:%S")
        if self._stream_entries:
            last = self._stream_entries[-1]
            if last["kind"] == kind and _same_feed_line(last["text"], clean):
                if meta and not last["meta"]:
                    last["meta"] = meta
                    self._render_stream()
                return
        self._stream_entries.append(
            {
                "stamp": stamp,
                "kind": kind,
                "badge": badge,
                "text": clean,
                "meta": meta,
                "tone": tone,
                "badge_tone": badge_tone,
            }
        )
        if len(self._stream_entries) > MAX_FEED_LINES:
            del self._stream_entries[: len(self._stream_entries) - MAX_FEED_LINES]
        self._render_stream()

    def _stream_entry_html(self, entry: dict[str, Any]) -> str:
        header = (
            span(entry["stamp"], "muted", size="caption")
            + "&nbsp;&nbsp;"
            + span(entry["badge"], entry["badge_tone"], size="caption", weight=700)
        )
        if entry.get("meta"):
            header += "&nbsp;&nbsp;" + span(entry["meta"], "muted", size="caption")
        body_text = entry["text"]
        if entry["kind"] == "subtitle":
            body_html = f"<i>{span(body_text, entry['tone'], size='body', weight=400)}</i>"
        else:
            body_html = span(
                body_text,
                entry["tone"],
                size="body" if entry["kind"] in ("play", "plan") else "caption",
                weight=600 if entry["kind"] == "play" else 400,
            )
        return block(header + "<br>" + body_html, gap=6)

    def _render_stream(self) -> None:
        if not hasattr(self, "stream_view"):
            return
        self.stream_view.document().setDefaultStyleSheet(theme.rich_text_css())
        filt = getattr(self, "_stream_filter", "all")
        items = [
            e
            for e in reversed(self._stream_entries)
            if filt == "all"
            or (filt == "play" and e["kind"] in ("play", "error"))
            or (filt == "subtitle" and e["kind"] == "subtitle")
            or (filt == "plan" and e["kind"] == "plan")
        ]
        if items:
            body = "".join(self._stream_entry_html(entry) for entry in items)
        else:
            empty_msg = {
                "play": "Plays, advice, and autopilot decisions will appear here.",
                "subtitle": "Spoken Coach and commentary subtitles will appear here.",
                "plan": "Strategic 2–3 turn GamePlan updates will appear here.",
            }.get(filt, "Plays, spoken subtitles, and strategic plan updates appear here chronologically.")
            body = block(span(empty_msg, "muted"), size="caption")
        self.stream_view.setHtml(body)

    def _on_inference_metrics(self, metrics: dict[str, Any]) -> None:
        """Update live Dual-Brain Strategic & Tactical health pills from proxy/game_plan metrics."""
        if not isinstance(metrics, dict):
            return
        call_class = str(metrics.get("call_class") or "")
        status = str(metrics.get("status") or "ok").lower()
        total_ms = number(metrics.get("total_ms"))
        rtok = number(metrics.get("reasoning_tokens"))
        otok = number(metrics.get("output_tokens"))
        cached = number(metrics.get("cached_input_tokens"))
        finish = str(metrics.get("finish_reason") or "").lower()
        error = str(metrics.get("error") or "")

        if call_class in ("background.game_plan", "background.deck_playbook"):
            st = self._strategy_telemetry
            if status == "in_flight":
                st["state"] = "thinking"
                st["in_flight_since"] = time.monotonic()
                st["last_reason"] = str(metrics.get("reason") or "")
                if not self._strategy_thinking_timer.isActive():
                    self._strategy_thinking_timer.start()
            elif status == "cancelled":
                # Intentional preemption (board changed / match ended) — not a server error.
                self._strategy_thinking_timer.stop()
                st["in_flight_since"] = 0.0
                if st["state"] == "thinking":
                    st["state"] = "ok" if st["landed"] > 0 else "idle"
            else:
                self._strategy_thinking_timer.stop()
                st["in_flight_since"] = 0.0
                st["last_ms"] = total_ms
                st["last_rtok"] = int(rtok) if rtok is not None else None
                st["last_otok"] = int(otok) if otok is not None else None
                st["last_cached"] = int(cached) if cached is not None else None
                st["last_finish"] = finish
                st["last_error"] = error
                cur_turn = number((self._last_state.get("turn") or {}).get("turn_number")) or number(
                    self._last_state.get("turn_number")
                )
                if cur_turn is not None:
                    st["last_turn"] = int(cur_turn)
                if status == "ok" and finish != "length":
                    st["state"] = "ok"
                    st["landed"] += 1
                else:
                    st["state"] = "warn"
                    st["failed"] += 1
        elif call_class.startswith("decision."):
            if status == "cancelled":
                return
            tac = self._tactical_telemetry
            tac["calls"] += 1
            tac["last_ms"] = total_ms
            tac["last_rtok"] = int(rtok) if rtok is not None else 0
            tac["last_call_class"] = call_class
            tac["last_finish"] = finish
            tac["last_at"] = time.monotonic()
            tac["last_error"] = error
            if status == "ok":
                tac["state"] = "ok"
            else:
                tac["state"] = "warn"
                tac["errors"] += 1
        else:
            return
        self._render_inference_health()

    def _render_inference_health(self) -> None:
        if not hasattr(self, "strategy_health_pill"):
            return
        st = self._strategy_telemetry
        s_state = st["state"]
        plan_status = self._game_plan.get("plan_status") if isinstance(self._game_plan, dict) else None
        if s_state == "thinking":
            elapsed = max(0, int(time.monotonic() - float(st.get("in_flight_since") or time.monotonic())))
            s_text = f"◐ Strategy · Thinking {elapsed}s"
            s_tone = "accent"
            s_tip = f"Strategic GamePlan thinking ON ({st.get('last_reason') or 'updating'})."
        elif s_state == "warn":
            reason = (
                "truncated" if st.get("last_finish") == "length" else (st.get("last_error") or "degraded")
            )
            s_text = f"▲ Strategy · {reason[:22]}"
            s_tone = "warn"
            s_tip = f"Last strategic call issue: {reason} (landed {st['landed']}, failed {st['failed']})."
        elif s_state == "ok":
            lat = f"{st['last_ms'] / 1000.0:.1f}s" if st.get("last_ms") is not None else "ok"
            rtok = f" · {st['last_rtok']}t" if st.get("last_rtok") else ""
            turn_tag = f"T{st['last_turn']} · " if st.get("last_turn") is not None else ""
            total = st["landed"] + st["failed"]
            s_text = f"● Strategy · {turn_tag}{lat}{rtok}"
            s_tone = "good"
            s_tip = (
                f"Strategic planner healthy ({st['landed']}/{total} landed). "
                f"Last: {lat}, reasoning {st.get('last_rtok') or 0} tok, output {st.get('last_otok') or 0} tok, "
                f"cached {st.get('last_cached') or 0} tok."
            )
        elif isinstance(plan_status, dict) and plan_status.get("state") == "ready":
            tf = plan_status.get("turn_formed")
            s_text = f"● Strategy · Plan T{tf}" if tf is not None else "● Strategy · Ready"
            s_tone = "good"
            s_tip = "Strategic game plan is active."
        else:
            s_text = "● Strategy · Ready"
            s_tone = "muted"
            s_tip = "Strategic planner (thinking ON): waiting for next game-plan call."
        self.strategy_health_pill.setText(s_text)
        self.strategy_health_pill.setToolTip(s_tip)
        if self.strategy_health_pill.property("tone") != s_tone:
            self.strategy_health_pill.setProperty("tone", s_tone)
            theme.repolish(self.strategy_health_pill)

        tac = self._tactical_telemetry
        t_state = tac["state"]
        bh_state = str((self._backend_health or {}).get("state") or "").lower()
        if bh_state in ("degraded", "down") or t_state == "warn":
            err = tac.get("last_error") or str((self._backend_health or {}).get("detail") or "retrying")
            t_text = f"▲ Tactical · {err[:20]}"
            t_tone = "warn"
            t_tip = f"Tactical lane issue: {err}"
        elif t_state == "ok":
            lat = f"{tac['last_ms'] / 1000.0:.1f}s" if tac.get("last_ms") is not None else "ok"
            rtok = tac.get("last_rtok") or 0
            mode_tag = f" · {rtok}t" if rtok > 0 else " fast"
            t_text = f"● Tactical · {lat}{mode_tag}"
            t_tone = "good"
            t_tip = (
                f"Tactical engine healthy ({tac['calls']} calls, {tac['errors']} errors). "
                f"Last {tac.get('last_call_class') or 'decision'}: {lat}, reasoning {rtok} tok."
            )
        else:
            t_text = "● Tactical · Ready"
            t_tone = "muted"
            t_tip = "Tactical engine: fast routine plays + bounded thinking on pivotal turns."
        self.tactical_health_pill.setText(t_text)
        self.tactical_health_pill.setToolTip(t_tip)
        if self.tactical_health_pill.property("tone") != t_tone:
            self.tactical_health_pill.setProperty("tone", t_tone)
            theme.repolish(self.tactical_health_pill)

    def _show_detail(self, kind: str) -> None:
        reset = kind != self._detail_kind
        self._detail_kind = kind
        if kind == "settings":
            self.workspace.setCurrentWidget(self.settings_page)
        elif kind == "subtitles":
            self.workspace.setCurrentWidget(self.subtitles_page)
            if self._subtitles_follow_latest:
                self._scroll_subtitles_to_latest()
        else:
            self.workspace.setCurrentWidget(self.detail_pager)
        self._refresh_detail(reset=reset)

    def _close_detail(self) -> None:
        self._detail_kind = ""
        self.workspace.setCurrentWidget(self.overview)
        self._fit_overview()

    def _show_rank_history(self, ladder: str) -> None:
        self._show_detail("history:" + ladder)

    def _detail_link(self, link: str) -> None:
        if link.startswith("path:") and link[5:].isdigit():
            self.strategy_view.inspect(int(link[5:]))
            self._refresh_detail(reset=True)
        elif link == "advice:":
            self._show_detail("advice")
        elif link.startswith("file:"):
            from PySide6.QtGui import QDesktopServices

            # Only the exact local report generated by Coach is exposed here.
            if link in self.autopilot_report_link.text():
                QDesktopServices.openUrl(QUrl(link))

    def _refresh_detail(self, *, reset=False) -> None:
        if not hasattr(self, "_detail_kind") or self._detail_kind in ("", "settings", "subtitles"):
            return
        kind = self._detail_kind
        if kind == "paths":
            title, text = "Paths & assumptions", self.strategy_view.detail_html()
            text += '<p><a href="advice:">Coaching explanation</a></p>'
        elif kind == "advice":
            title = "Coaching explanation"
            text = self.game_plan_label.text() + block(span(self.advice_detail.text()))
            if not text:
                text = "No current explanation."
        elif kind == "board":
            title, text = "Hand & board", self.game_state_view.text()
        elif kind == "activity":
            title = "Activity · newest first"
            text = (
                "".join(self._feed_line_html(*item) for item in reversed(self._activity_history))
                or "No activity yet."
            )
        elif kind.startswith("history:"):
            ladder = kind.split(":", 1)[1]
            if ladder == "Event":
                ev = getattr(self.rank_strip, "active_event", None) or {}
                ev_label = ev.get("display_name") or "Active Event"
                title = f"Recent {ev_label} · newest first"
                rows = getattr(self.rank_strip, "recent_event", [])
                empty = f"No matches recorded for {ev_label} yet."
            elif ladder == "Unranked":
                title = "Recent Unranked · newest first"
                rows = self.rank_strip.recent_unranked
                empty = "No recent unranked matches recorded."
            else:
                title = f"Recent {ladder} · newest first (ranked)"
                rows = self.rank_strip.recent.get(ladder, [])
                empty = "No recent ranked matches recorded."
            text = "".join(_history_row_html(record) for record in rows) or empty
        else:
            title = "Coach status"
            text = self.concede_label.text() if not self.concede_banner.isHidden() else ""
            text += self.startup_label.text() if not self.startup_banner.isHidden() else ""
            text += "".join(
                label.text()
                for label in (self.backend_status_label, self.arena_status_label)
                if not label.isHidden()
            )
            text += self.autopilot_report_link.text()
            text = text or block(span(self.notice_button.text()))
        self.detail_pager.set_content(title, text, reset=reset)

    def _sync_workspace_floor(self) -> None:
        """Reserve one constant workspace height across stacked pages.

        QStackedWidget reports only the current page's minimum, so switching
        pages would otherwise change the shell's space split mid-session. The
        overview page is excluded: it self-adjusts through _fit_overview
        disclosure, while the detail and settings pages have fixed chrome. The
        floor is derived from page geometry (fonts/styles), never from content,
        and is re-derived only when those change.
        """
        if not hasattr(self, "workspace"):
            return
        floor = 0
        for index in range(self.workspace.count()):
            page = self.workspace.widget(index)
            if page is not None and page is not getattr(self, "overview", None):
                floor = max(floor, page.minimumSizeHint().height())
        if floor and self.workspace.minimumHeight() != floor:
            self.workspace.setMinimumHeight(floor)

    def _settle_geometry(self) -> None:
        """Converge layout synchronously after content or style updates.

        Polish-time re-measures (font/style changes on summary labels and
        styled buttons) invalidate the layout through posted events; draining
        them here keeps section geometry identical within a single event-loop
        turn instead of drifting one pass behind the content or the theme.
        Re-polishing descendants first is what lets a theme switch converge
        immediately: freshly styled buttons report their settled metrics on
        the very next layout pass, so the footer never reflows afterwards.
        """
        if getattr(self, "_settling", False):
            return
        self._settling = True
        try:
            self._sync_workspace_floor()
            for widget in self.findChildren(QWidget):
                widget.ensurePolished()
            layout = self.layout()
            if layout is None:
                return
            for _ in range(4):
                rows = [
                    layout.itemAt(i).widget()
                    for i in range(layout.count())
                    if layout.itemAt(i).widget() is not None
                ]
                before = [row.geometry() for row in rows]
                layout.activate()
                QApplication.sendPostedEvents(None, QEvent.LayoutRequest)
                self._fit_overview()
                layout.activate()
                QApplication.sendPostedEvents(None, QEvent.LayoutRequest)
                if [row.geometry() for row in rows] == before:
                    break
        finally:
            self._settling = False

    def changeEvent(self, event) -> None:  # noqa: N802
        super().changeEvent(event)
        if event.type() in (
            QEvent.FontChange,
            QEvent.ApplicationFontChange,
            QEvent.StyleChange,
            QEvent.ThemeChange,
        ):
            # Font/style changes re-measure children asynchronously; converge
            # now (descendants are re-polished inside _settle_geometry) and
            # once more on the next event-loop turn for late-arriving events,
            # so later page switches and content updates stay inert.
            self._settle_geometry()
            QTimer.singleShot(0, self._settle_geometry)

    def _refresh_companion(self, *_) -> None:
        if not hasattr(self, "workspace"):
            return
        if not self.concede_banner.isHidden():
            message = plain_text(self.concede_label.text())
            tone = "bad"
        elif not self.startup_banner.isHidden():
            message = plain_text(self.startup_label.text())
            tone = "warn"
        elif not self.backend_status_label.isHidden():
            message = plain_text(self.backend_status_label.text())
            tone = "warn"
        elif not self.arena_status_label.isHidden():
            message = plain_text(self.arena_status_label.text())
            tone = "warn"
        else:
            message = plain_text(self.model_chip.text() + " · " + self.source_chip.text())
            tone = "muted"
        self.notice_button.setText(" · ".join(message.splitlines()))
        self.notice_button.setToolTip(message)
        self.notice_button.setProperty("tone", tone)
        theme.repolish(self.notice_button)
        local = self._last_state.get("local_seat_id")
        ours, theirs = [], []
        for card in self._last_state.get("battlefield") or []:
            dest = ours if card.get("controller_seat_id") == local else theirs
            dest.append(str(card.get("name") or "Unknown"))
        hand = [str(c.get("name") or "Unknown") for c in self._last_state.get("hand") or []]

        def summarize(cards):
            return ", ".join(
                f"{name} ×{count}" if count > 1 else name for name, count in Counter(cards).items()
            )

        self.overview_board.setText(
            f"You: {summarize(ours) or 'No board'} · Opponent: {summarize(theirs) or 'No board'} · "
            f"Hand ({len(hand)}): {summarize(hand) or 'empty'}"
        )
        self.overview_reason.setText(
            " · ".join(filter(None, (self.now_reason.text(), self.watch_label.text())))
        )
        self.overview_event.setText(self.latest_event.text())
        self._refresh_detail()
        self._settle_geometry()

    def _set_outlook_motion(self, enabled: bool) -> None:
        self._settings.set("desktop_animate_outlook", enabled)
        self.strategy_view.scale.set_motion(enabled)

    def _build_voice_style_popover(self) -> None:
        self.voice_style_popover = VoiceStylePopover(self)
        pop = self.voice_style_popover

        self.voice_btn = QPushButton("Voice: Auto")
        self.voice_btn.setObjectName("voiceButton")
        self.voice_btn.setToolTip("Choose the text-to-speech voice (F6 cycles)")
        self.voice_btn.setMenu(self._voice_menu())
        pop.add_button(self.voice_btn)

        saved_speed = settings.get_settings().get("voice_speed", 1.0)
        self.speed_btn = QPushButton(f"Speed: {saved_speed}x")
        self.speed_btn.setObjectName("speedButton")
        self.speed_btn.setToolTip("Cycle speech speed (0.8x, 1.0x, 1.2x, 1.5x)")
        self.speed_btn.clicked.connect(self._session.cycle_speed)
        pop.add_button(self.speed_btn)

        self.style_btn = QPushButton("Advice: Quick")
        self.style_btn.setObjectName("styleButton")
        self.style_btn.setToolTip("Turn-advice length: Quick (short, speakable) or Chatty (explains why)")
        self.style_btn.clicked.connect(self._session.toggle_style)
        pop.add_button(self.style_btn)

        self.mute_btn = QPushButton("Mute: Off")
        self.mute_btn.setObjectName("muteButton")
        self.mute_btn.setProperty("state", "off")
        self.mute_btn.setToolTip("Mute / unmute spoken advice")
        self.mute_btn.clicked.connect(self._session.toggle_mute)
        pop.add_button(self.mute_btn)

        pop.add_divider()
        self.device_btn = QPushButton(f"Play on: {_device_label(self._game_device())}")
        self.device_btn.setObjectName("deviceButton")
        self.device_btn.setToolTip(
            "Where MTGA runs: this computer, or an Android phone tethered over adb. Restarts the coach."
        )
        self.device_btn.clicked.connect(self._cycle_game_device)
        pop.add_button(self.device_btn)

    def _voice_menu(self) -> QMenu:
        """Every Kokoro voice, grouped by accent and gender."""
        from arenamcp.kokoro_voices import KOKORO_VOICES, VOICE_GROUPS

        menu = QMenu(self)
        submenus: dict[str, QMenu] = {}
        for voice_id, label in KOKORO_VOICES:
            group = VOICE_GROUPS.get(voice_id[:2], "Other")
            if group not in submenus:
                submenus[group] = menu.addMenu(group)
            action = submenus[group].addAction(label.split(" (")[0])
            action.triggered.connect(lambda _checked=False, v=voice_id: self._session.set_voice(v))
        return menu

    @staticmethod
    def _make_chip() -> QLabel:
        chip = QLabel()
        chip.setProperty("chip", True)
        chip.setTextFormat(Qt.RichText)
        return chip

    def _show_voice_style(self) -> None:
        from arenamcp.desktop.commentary_settings import CommentarySettingsDialog
        from arenamcp.settings import get_settings

        if getattr(self, "_speech_dialog", None) is None or not self._speech_dialog.isVisible():
            self._speech_dialog = CommentarySettingsDialog(get_settings(), self._session, self)
        self._speech_dialog.show()
        self._speech_dialog.raise_()

    def _on_bug_report_clicked(self) -> None:
        self.voice_style_popover.hide()
        self._pending_clipboard_debug_report = False
        self._pending_discord_bug_dialog = True
        self._session.trigger_debug_report()

    def trigger_save_debug_report(self) -> None:
        """Save a local debug snapshot and copy its file link to the clipboard."""
        self.voice_style_popover.hide()
        self._pending_discord_bug_dialog = False
        self._pending_clipboard_debug_report = False
        self._session.trigger_debug_report()

    def trigger_copy_debug_report_to_clipboard(self) -> None:
        """Save a local debug snapshot and copy its redacted text summary straight to clipboard."""
        self.voice_style_popover.hide()
        self._pending_discord_bug_dialog = False
        self._pending_clipboard_debug_report = True
        self._session.trigger_debug_report()

    def _configure_auto_quest(self) -> None:
        if self._grind_enabled:
            self._session.set_auto_quest(False)
            return
        minutes, ok = QInputDialog.getInt(self, "Grind", "Play for up to this many minutes:", 60, 1, 1440)
        if ok:
            self._session.set_auto_quest(True, "mastery", minutes)

    _LOSS_LIMIT_CYCLE = (3, 5, 7, 0)

    def _current_loss_limit(self) -> int:
        from arenamcp.standalone_auto_queue import AUTO_QUEUE_LOSS_LIMIT

        raw = self._settings.get("auto_queue_loss_limit")
        if raw is None:
            return AUTO_QUEUE_LOSS_LIMIT
        try:
            return max(0, int(raw))
        except (TypeError, ValueError):
            return AUTO_QUEUE_LOSS_LIMIT

    def _render_loss_limit_button(self) -> None:
        if not hasattr(self, "loss_limit_btn"):
            return
        limit = self._current_loss_limit()
        label = "Loss stop: Off" if limit == 0 else f"Loss stop: {limit} losses"
        self.loss_limit_btn.setText(label)

    def _cycle_auto_queue_loss_limit(self) -> None:
        current = self._current_loss_limit()
        try:
            idx = self._LOSS_LIMIT_CYCLE.index(current)
            nxt = self._LOSS_LIMIT_CYCLE[(idx + 1) % len(self._LOSS_LIMIT_CYCLE)]
        except ValueError:
            nxt = self._LOSS_LIMIT_CYCLE[0]
        self._settings.set("auto_queue_loss_limit", nxt)
        self._render_loss_limit_button()
        msg = (
            "Auto-queue loss stop disabled (won't auto-pause on loss streaks)."
            if nxt == 0
            else f"Auto-queue loss stop set to {nxt} consecutive losses."
        )
        self.append_log(msg, role="status")

    def _current_auto_queue_mode(self) -> str:
        raw = str(self._settings.get("auto_queue_mode") or "").strip().lower()
        if raw in ("winning", "draft"):
            return raw
        return "same"

    def _rearm_if_safeguard_tripped(self) -> None:
        # An explicit re-arm after the safety stop works even with the
        # engine offline. Ordinary navigation retries retain every loss.
        streak = settings.Settings().get("auto_queue_streak") or {}
        limit = self._current_loss_limit()
        if limit > 0 and streak.get("losses", 0) >= limit:
            cut = max(time.time(), float(streak.get("through") or 0.0))
            fresh = {"since": cut, "rearmed_at": cut, "through": cut, "losses": 0}
            if streak.get("last"):
                fresh["last"] = streak["last"]
            self._settings.set("auto_queue_streak", fresh)

    def _log_queue_plan_on_start(self, mode: str) -> None:
        try:
            from arenamcp.between_match_coach import evaluate_live_queue_plan

            plan = evaluate_live_queue_plan()
            if not plan.decks:
                return
            if mode == "winning":
                self.append_log(f"Auto-queue (Winning decks) ON.\n{plan.summary}", role="status")
            else:
                tip = ""
                if len(plan.decks) >= 2 and plan.recommended is not None:
                    best = plan.recommended
                    if best.total >= 5 and best.rate >= 0.50:
                        tip = (
                            f"\nTip: {best.label} is your strongest deck ({best.wins}W-{best.losses}L, "
                            f"{best.rate:.0%}) — use 'Winning decks' to auto-queue it."
                        )
                self.append_log(f"Auto-queue (Same deck) ON.\n{plan.summary}{tip}", role="status")
        except Exception:
            pass

    def pause_auto_queue(self, reason: str = "") -> bool:
        """Pause Auto-queue for the running session without overwriting saved settings."""
        if not self._auto_queue_enabled:
            return False
        self._auto_queue_enabled = False
        self._auto_queue_detail = reason
        self._render_auto_queue_status()
        self._session.set_auto_queue(False)
        return True

    def _toggle_auto_queue(self) -> None:
        """Master Auto-queue on/off toggle (uses the currently selected queue mode)."""
        mode = self._current_auto_queue_mode()
        self._auto_queue_enabled = not self._auto_queue_enabled
        if self._auto_queue_enabled:
            self._rearm_if_safeguard_tripped()
            if mode != "draft":
                self._log_queue_plan_on_start(mode)
        self._settings.set("auto_queue_enabled", self._auto_queue_enabled)
        if self._auto_queue_enabled:
            if mode == "winning":
                self._auto_queue_detail = "Evaluating winning decks — waiting for Autoplay and match status."
            elif mode == "draft":
                self._auto_queue_detail = "Event mode — waiting for Autoplay and selected event."
            else:
                self._auto_queue_detail = "Waiting for Autoplay and match status."
        else:
            self._auto_queue_detail = ""
        self._render_auto_queue_status()
        self._session.set_auto_queue(self._auto_queue_enabled)

    _AUTO_QUEUE_MODE_CYCLE = ("same", "winning", "draft")

    def _toggle_auto_queue_winning(self) -> None:
        """Cycle Queue mode: Same deck -> Winning decks -> Draft / Event -> Same deck."""
        current = self._current_auto_queue_mode()
        try:
            idx = self._AUTO_QUEUE_MODE_CYCLE.index(current)
            new_mode = self._AUTO_QUEUE_MODE_CYCLE[(idx + 1) % len(self._AUTO_QUEUE_MODE_CYCLE)]
        except ValueError:
            new_mode = "winning"
        self._settings.set("auto_queue_mode", new_mode)
        if hasattr(self._session, "set_auto_queue_mode"):
            self._session.set_auto_queue_mode(new_mode)
        if new_mode == "winning":
            if not self._auto_queue_enabled:
                self._auto_queue_enabled = True
                self._settings.set("auto_queue_enabled", True)
                self._rearm_if_safeguard_tripped()
            self._log_queue_plan_on_start(new_mode)
            self._auto_queue_detail = "Evaluating winning decks — waiting for Autoplay and match status."
            self._session.set_auto_queue(True)
        elif new_mode == "draft":
            self._auto_queue_detail = "Draft / Event mode — select an event to enter."
            self._open_event_mode_picker()
        else:
            if self._auto_queue_enabled:
                self._log_queue_plan_on_start(new_mode)
                self._auto_queue_detail = "Waiting for Autoplay and match status."
                self._session.set_auto_queue(True)
        self._render_auto_queue_status()

    def _open_event_mode_picker(self) -> None:
        if not hasattr(self._session, "request_available_events"):
            return
        from .event_mode_dialog import EventModeDialog

        if getattr(self, "_event_mode_dialog", None) is None:
            dlg = EventModeDialog(self if isinstance(self, QWidget) else None)
            dlg.eventConfigured.connect(self._session.configure_event_queue)
            dlg.refreshRequested.connect(self._session.request_available_events)
            build_req = getattr(self._session, "build_event_deck", None)
            if callable(build_req):
                dlg.buildDeckRequested.connect(build_req)
            self._event_mode_dialog = dlg
        self._event_mode_dialog.show()
        self._event_mode_dialog.raise_()
        self._session.request_available_events()
        req_decks = getattr(self._session, "request_deck_list", None)
        if callable(req_decks):
            req_decks()

    def _on_available_events(self, payload: dict[str, Any]) -> None:
        dlg = getattr(self, "_event_mode_dialog", None)
        if dlg is not None:
            dlg.update_events(payload)

    def _on_event_deck_built(self, payload: dict[str, Any]) -> None:
        dlg = getattr(self, "_event_mode_dialog", None)
        if dlg is not None:
            dlg.on_deck_built(payload)
        if payload.get("ok"):
            req_decks = getattr(self._session, "request_deck_list", None)
            if callable(req_decks):
                req_decks()

    def _on_event_queue_state(self, state: dict[str, Any]) -> None:
        if "enabled" in state:
            self._auto_queue_enabled = bool(state["enabled"])
            self._settings.set("auto_queue_enabled", self._auto_queue_enabled)
        mode = str(state.get("mode") or "")
        if mode in self._AUTO_QUEUE_MODE_CYCLE:
            self._settings.set("auto_queue_mode", mode)
        cfg = state.get("config") or {}
        if cfg and self._auto_queue_enabled:
            name = str(cfg.get("display_name") or cfg.get("event_name") or "Event")
            self._auto_queue_detail = f"Event mode: {name}"
        elif not self._auto_queue_enabled:
            self._auto_queue_detail = ""
        self._render_auto_queue_status()

    def _on_event_reentry_prompt(self, payload: dict[str, Any]) -> None:
        from .event_mode_dialog import EventReentryDialog

        dlg = EventReentryDialog(payload, self if isinstance(self, QWidget) else None)

        def _respond(request_id: str, action: str, currency: str, quantity: int) -> None:
            if action == "switch_event":
                self._open_event_mode_picker()
            resp = getattr(self._session, "respond_event_reentry", None)
            if callable(resp):
                resp(request_id, action, currency, quantity)

        dlg.responded.connect(_respond)
        dlg.show()
        dlg.raise_()
        self._event_reentry_dialog = dlg

    def _clear_loss_safeguard(self) -> None:
        """Reset the consecutive-loss safeguard and immediately resume Auto-queue."""
        self._dismiss_deck_intervention()
        self._auto_queue_enabled = True
        self._settings.set("auto_queue_enabled", True)
        self._auto_queue_detail = "Waiting for Autoplay and match status."
        self._session.clear_loss_safeguard(enable_auto_queue=True)
        self._render_auto_queue_status()

    def _on_deck_intervention(self, payload: dict) -> None:
        """Show a prominent action banner when Coach steps in after consecutive losses."""
        if not isinstance(payload, dict):
            return
        self._active_deck_intervention = dict(payload)
        headline = str(payload.get("headline") or "Coach paused to help with your deck")
        summary = str(payload.get("summary") or "").strip()
        is_paused = payload.get("mode") == "auto_queue_paused"
        html = block(span(headline, "warn", weight=700), gap=4)
        if summary:
            html += block(span(summary, "text"), size="caption", gap=4)
        self.deck_intervention_label.setText(html)
        self.intervention_resume_btn.setVisible(is_paused)
        self.intervention_dismiss_btn.setText("Keep paused" if is_paused else "Keep playing")
        self.deck_intervention_banner.show()

    def _dismiss_deck_intervention(self) -> None:
        self._active_deck_intervention = {}
        if hasattr(self, "deck_intervention_banner"):
            self.deck_intervention_banner.hide()

    def _clear_paused_without_resuming(self) -> None:
        """Dismiss the banner and clear safeguard pause state while keeping Auto-queue Off."""
        self._dismiss_deck_intervention()
        self._auto_queue_enabled = False
        self._auto_queue_detail = ""
        self._session.clear_loss_safeguard(enable_auto_queue=False)
        self._render_auto_queue_status()

    def _is_loss_safeguard_tripped(self) -> bool:
        return (
            not self._auto_queue_enabled
            and not getattr(self, "_grind_enabled", False)
            and "consecutive match losses" in str(getattr(self, "_auto_queue_detail", "") or "").lower()
        )

    def _on_intervention_modify_clicked(self) -> None:
        payload = dict(getattr(self, "_active_deck_intervention", None) or {})
        if payload.get("mode") == "auto_queue_paused" or self._is_loss_safeguard_tripped():
            self._clear_paused_without_resuming()
        else:
            self._dismiss_deck_intervention()
        self.modify_deck_requested.emit(payload)

    def _on_intervention_choose_clicked(self) -> None:
        payload = dict(getattr(self, "_active_deck_intervention", None) or {})
        if payload.get("mode") == "auto_queue_paused" or self._is_loss_safeguard_tripped():
            self._clear_paused_without_resuming()
        else:
            self._dismiss_deck_intervention()
        self.choose_deck_requested.emit(payload)

    def show_limited_pool_prompt(self, data: dict[str, Any] | None) -> None:
        """Show a non-intrusive card when a Draft/Sealed pool is detected."""
        if not isinstance(data, dict) or not data:
            self._dismiss_limited_pool_prompt()
            return
        preview_raw = data.get("preview")
        if isinstance(preview_raw, dict) and preview_raw:
            preview = dict(preview_raw)
            if data.get("event") and not preview.get("event"):
                preview["event"] = data["event"]
            if data.get("pool_size") and not preview.get("pool_size"):
                preview["pool_size"] = data["pool_size"]
        else:
            preview = dict(data)
        self._active_limited_preview = preview

        raw_pool_size = (
            data.get("pool_size") if data.get("pool_size") is not None else preview.get("pool_size")
        )
        try:
            pool_count = int(raw_pool_size or 0)
        except (TypeError, ValueError):
            pool_count = 0
        if pool_count <= 0:
            cards_list = preview.get("pool") or data.get("pool") or data.get("cards") or []
            if isinstance(cards_list, list):
                pool_count = sum(
                    int(item.get("count", 1) or 0) if isinstance(item, dict) else 1 for item in cards_list
                )
        if pool_count > 0:
            text = f"Limited pool detected ({pool_count} cards) — Open 40-Card Builder"
        else:
            event_name = str(preview.get("event") or data.get("event") or "").strip()
            if event_name:
                text = f"Limited pool detected ({event_name}) — Open 40-Card Builder"
            else:
                text = "Limited pool detected — Open 40-Card Builder"
        self.limited_pool_label.setText(text)
        self.limited_pool_banner.show()

    def _dismiss_limited_pool_prompt(self) -> None:
        self._active_limited_preview = {}
        if hasattr(self, "limited_pool_banner"):
            self.limited_pool_banner.hide()

    def _on_limited_pool_open_clicked(self) -> None:
        self.limited_builder_requested.emit(dict(self._active_limited_preview))

    def show_deck_screen_context(self, payload: dict[str, Any] | None) -> None:
        """Show a subtle companion chip for the deck currently focused in Arena."""
        if not isinstance(payload, dict) or not payload or payload.get("active") is False:
            self._dismiss_deck_screen_context()
            return
        deck_name = str(payload.get("deck_name") or payload.get("name") or "").strip()
        deck_id = str(payload.get("deck_id") or "").strip()
        fmt_label = str(
            payload.get("format_label")
            or payload.get("format_name")
            or payload.get("format")
            or payload.get("format_key")
            or ""
        ).strip()
        pill_label = str(payload.get("pill_label") or "").strip()
        summary = str(payload.get("summary") or "").strip()
        if not any((deck_name, deck_id, fmt_label, pill_label, summary)):
            self._dismiss_deck_screen_context()
            return

        self._active_deck_screen_context = dict(payload)
        legal = payload.get("legal")
        if legal is False:
            status_part = f"Illegal in {fmt_label}" if fmt_label else (pill_label or "Illegal")
            tone = "bad"
        elif legal is True:
            status_part = f"Legal in {fmt_label}" if fmt_label else (pill_label or "Legal")
            tone = "good"
        else:
            status_part = pill_label or (f"In {fmt_label}" if fmt_label else (summary or "Deck check"))
            tone = "muted"

        subject = deck_name or "Active deck"
        self.deck_screen_label.setText(f"Viewing {subject} · {status_part}")
        self.deck_screen_label.setProperty("tone", tone)
        theme.repolish(self.deck_screen_label)
        if summary:
            self.deck_screen_banner.setToolTip(summary)
        else:
            self.deck_screen_banner.setToolTip("")
        self.deck_screen_banner.show()

    def _dismiss_deck_screen_context(self) -> None:
        self._active_deck_screen_context = {}
        if hasattr(self, "deck_screen_banner"):
            self.deck_screen_banner.hide()

    def _on_deck_screen_modify_clicked(self) -> None:
        self.modify_deck_requested.emit(dict(self._active_deck_screen_context))

    def _open_safeguard_deck_suggestions(self) -> None:
        """Clear the safeguard pause and open deck suggestions using owned cards and wildcards."""
        self.after_match_popover.hide()
        self._auto_queue_enabled = False
        self._auto_queue_detail = ""
        self._session.clear_loss_safeguard(enable_auto_queue=False)
        self._render_auto_queue_status()
        self.deck_suggestions_requested.emit()

    def _render_auto_queue_status(self) -> None:
        enabled = self._auto_queue_enabled
        grind = getattr(self, "_grind_enabled", False)
        mode = self._current_auto_queue_mode()
        winning_on = enabled and mode == "winning"
        draft_on = enabled and mode == "draft"
        self.auto_queue_btn.setText(f"Auto-queue: {'On' if enabled else 'Off'}")
        self.auto_queue_btn.setProperty("state", "on" if enabled else "off")
        theme.repolish(self.auto_queue_btn)
        if hasattr(self, "auto_queue_winning_btn"):
            mode_label = (
                "Winning decks" if mode == "winning" else "Draft / Event" if mode == "draft" else "Same deck"
            )
            self.auto_queue_winning_btn.setText(f"Queue mode: {mode_label}")
            self.auto_queue_winning_btn.setProperty("state", "on" if (winning_on or draft_on) else "off")
            theme.repolish(self.auto_queue_winning_btn)
        if hasattr(self, "choose_event_btn"):
            self.choose_event_btn.setVisible(mode == "draft")
        raw_detail = self._auto_queue_detail.strip()
        detail = raw_detail
        if detail and not detail.lower().startswith("auto-queue"):
            detail = f"Auto-queue: {detail}"
        self.auto_queue_status_label.setText(block(span(detail, "muted"), size="caption"))
        self.auto_queue_status_label.setVisible(bool(detail))
        if hasattr(self, "after_match_btn"):
            if grind:
                btn_text = "Grind: On"
            elif winning_on:
                btn_text = "Queue: Winning"
            elif draft_on:
                btn_text = "Queue: Event"
            elif enabled:
                btn_text = "Queue: On"
            else:
                btn_text = "After match…"
            lower = raw_detail.lower()
            detail_is_stop = bool(raw_detail) and ("stopped" in lower or "paused" in lower)
            if (not enabled and not grind and detail_is_stop) or (enabled and "paused" in lower):
                btn_state = "paused"
            elif enabled or grind:
                btn_state = "on"
            else:
                btn_state = "off"
            self.after_match_btn.setText(btn_text)
            self.after_match_btn.setProperty("state", btn_state)
            theme.repolish(self.after_match_btn)
            self.after_match_btn.setToolTip(detail or "After this match — configure Auto-queue or Grind")
        safeguard_tripped = not enabled and not grind and "consecutive match losses" in raw_detail.lower()
        if hasattr(self, "clear_safeguard_btn"):
            self.clear_safeguard_btn.setVisible(safeguard_tripped)
        if hasattr(self, "safeguard_decks_btn"):
            self.safeguard_decks_btn.setVisible(safeguard_tripped)

    def _on_autopilot_bug_clicked(self) -> None:
        self.autopilot_bug_btn.setText("Capturing autopilot bug…")
        self.autopilot_bug_btn.setEnabled(False)
        self.autopilot_bug_requested.emit()

    def _on_autopilot_bug_status(self, status: dict[str, Any]) -> None:
        path = str(status.get("path") or "")
        if path:
            url = html.escape(QUrl.fromLocalFile(path).toString(), quote=True)
            self.autopilot_report_link.setText(
                f'Saved locally · <a href="{url}">Open autopilot bug report</a>'
            )
            self.autopilot_report_link.setToolTip(path)
            self.autopilot_report_link.show()
        state = str(status.get("phase") or status.get("state") or status.get("status") or "")
        if state in ("completed", "error"):
            self.autopilot_bug_btn.setText("Autopilot bug")
            self.autopilot_bug_btn.setEnabled(True)
        elif state == "recording":
            self.autopilot_bug_btn.setText("Recording bug · paused")
            self.autopilot_bug_btn.setEnabled(False)
        else:
            self.autopilot_bug_btn.setText("Capturing autopilot bug…")
            self.autopilot_bug_btn.setEnabled(False)
        message = str(status.get("message") or "")
        if message:
            self.autopilot_bug_btn.setToolTip(message)
            self.append_log(message, role="error" if state == "error" else "status")

    # ------------------------------------------------------------------
    # Session wiring
    # ------------------------------------------------------------------
    def _on_commentary_status(self, status: dict) -> None:
        from arenamcp.commentary.status import status_label

        self.commentary_label.setText(status_label(status))
        self.commentary_label.setVisible(status.get("state") not in {"disabled", "idle", "waiting"})
        self._refresh_companion()

    def _wire_session(self) -> None:
        self._session.gameStateChanged.connect(self._on_game_state_changed)
        self._session.turnPlanChanged.connect(self._on_turn_plan_changed)
        self._session.gamePlanChanged.connect(self._on_game_plan_changed)
        self._session.statusChanged.connect(self._on_status_changed)
        self._session.commentaryStatusChanged.connect(self._on_commentary_status)
        self._session.spokenLine.connect(self._on_spoken_line)
        subtitle_signal = getattr(self._session, "subtitleLine", None)
        if subtitle_signal is not None:
            subtitle_signal.connect(self._on_subtitle_line)
        self._session.adviceReceived.connect(self._on_advice_received)
        intervention_signal = getattr(self._session, "deckInterventionRequested", None)
        if intervention_signal is not None:
            intervention_signal.connect(self._on_deck_intervention)
        self._session.logEmitted.connect(self._on_log_emitted)
        self._session.errorOccurred.connect(self._on_error_occurred)
        self._session.mctsUpdated.connect(self._on_mcts_updated)
        self._session.bugReportSaved.connect(self._on_bug_report_saved)
        confirmation_signal = getattr(self._session, "bugReportConfirmationRequested", None)
        if confirmation_signal is not None:
            confirmation_signal.connect(self._on_bug_report_confirmation_requested)
        startup_signal = getattr(self._session, "startupStatusChanged", None)
        if startup_signal is not None:
            startup_signal.connect(self._on_startup_status)
        startup_status = getattr(self._session, "last_startup_status", None)
        if isinstance(startup_status, dict) and startup_status:
            self._on_startup_status(startup_status)
        health_signal = getattr(self._session, "backendHealthChanged", None)
        if health_signal is not None:
            health_signal.connect(self._on_backend_health)
        metrics_signal = getattr(self._session, "inferenceMetricsChanged", None)
        if metrics_signal is not None:
            metrics_signal.connect(self._on_inference_metrics)
        last_health = getattr(self._session, "last_backend_health", None)
        if isinstance(last_health, dict) and last_health:
            self._on_backend_health(last_health)
        concede_signal = getattr(self._session, "concedeCountdownChanged", None)
        if concede_signal is not None:
            concede_signal.connect(self._on_concede_countdown)
        bug_signal = getattr(self._session, "autopilotBugStatusChanged", None)
        if bug_signal is not None:
            bug_signal.connect(self._on_autopilot_bug_status)
        bug_status = getattr(self._session, "last_autopilot_bug_status", None)
        if isinstance(bug_status, dict) and bug_status:
            self._on_autopilot_bug_status(bug_status)
        volume_signal = getattr(self._session, "volumeChanged", None)
        if volume_signal is not None:
            volume_signal.connect(self._sync_volume_slider)
        events_signal = getattr(self._session, "availableEventsChanged", None)
        if events_signal is not None:
            events_signal.connect(self._on_available_events)
        deck_built_signal = getattr(self._session, "eventDeckBuilt", None)
        if deck_built_signal is not None:
            deck_built_signal.connect(self._on_event_deck_built)
        eq_state_signal = getattr(self._session, "eventQueueStateChanged", None)
        if eq_state_signal is not None:
            eq_state_signal.connect(self._on_event_queue_state)
        reentry_signal = getattr(self._session, "eventReentryPromptRequested", None)
        if reentry_signal is not None:
            reentry_signal.connect(self._on_event_reentry_prompt)
        deck_list_signal = getattr(self._session, "deckListChanged", None)
        if deck_list_signal is not None:
            deck_list_signal.connect(
                lambda decks, _err="": (
                    self._event_mode_dialog.set_decks(decks)
                    if getattr(self, "_event_mode_dialog", None) is not None
                    else None
                )
            )
        pool_signal = getattr(self._session, "limitedPoolDetected", None)
        if pool_signal is not None:
            pool_signal.connect(self.show_limited_pool_prompt)
        screen_ctx_signal = getattr(self._session, "deckScreenContextChanged", None)
        if screen_ctx_signal is not None:
            screen_ctx_signal.connect(self.show_deck_screen_context)

    def _on_volume_slider_changed(self, value: int) -> None:
        pct = max(0, min(100, int(value)))
        self.volume_value_label.setText(f"{pct}%")
        setter = getattr(self._session, "set_speech_volume", None)
        if callable(setter):
            setter(pct / 100.0, persist=not self.volume_slider.isSliderDown())

    def _on_volume_slider_released(self) -> None:
        pct = max(0, min(100, int(self.volume_slider.value())))
        setter = getattr(self._session, "set_speech_volume", None)
        if callable(setter):
            setter(pct / 100.0, persist=True)

    def _sync_volume_slider(self, volume: float) -> None:
        pct = max(0, min(100, int(round(settings.clamp_voice_volume(volume) * 100))))
        if hasattr(self, "volume_slider"):
            self.volume_slider.blockSignals(True)
            self.volume_slider.setValue(pct)
            self.volume_slider.blockSignals(False)
        if hasattr(self, "volume_value_label"):
            self.volume_value_label.setText(f"{pct}%")

    def _on_startup_status(self, status: dict[str, Any]) -> None:
        now = time.monotonic()
        phase = str(status.get("phase", "starting"))
        if (
            not self._startup_timer.isActive()
            or (phase == "starting" and "elapsed_s" not in status)
            or (phase == "reloading" and self._startup_status.get("phase") != "reloading")
        ):
            elapsed_s = 0.0
        else:
            elapsed_s = self._startup_elapsed_s + now - self._startup_updated_at
        try:
            # Child phases time their own startup work. Do not move the visible
            # clock backwards when those counters arrive after process launch.
            elapsed_s = max(elapsed_s, float(status.get("elapsed_s", elapsed_s)))
        except (TypeError, ValueError):
            pass
        self._startup_status = dict(status)
        self._startup_elapsed_s = elapsed_s
        self._startup_updated_at = now
        if status.get("ready") or phase in ("error", "stopped"):
            self._startup_timer.stop()
        else:
            self._startup_timer.start()
        self._render_startup_status()
        self._refresh_status_dots()
        self._settle_geometry()

    def _on_backend_health(self, snapshot: dict[str, Any]) -> None:
        if not isinstance(snapshot, dict):
            return
        self._backend_health = dict(snapshot)
        self._render_backend_status()
        self._refresh_status_dots()
        self._render_inference_health()

    def _is_backend_auth_expired(self) -> bool:
        status_code = self._backend_health.get("last_status_code")
        detail = str(
            self._backend_health.get("detail") or self._backend_health.get("last_error") or ""
        ).lower()
        return status_code in (401, 403, 402) or any(
            marker in detail
            for marker in (
                "key is expired",
                "trial_expired",
                "trial expired",
                "subscription expired",
                "error code: 401",
                "error code: 403",
                "http 401",
                "http 403",
            )
        )

    def _render_backend_status(self) -> None:
        """Transient backend trouble as a small status line (#215).

        Degraded (slow first token, a stalled stream that is retrying) and
        DOWN (circuit open; deterministic fallbacks are playing) are mid-match
        conditions that usually recover on their own — they must not reopen
        the red "Startup needs attention" card, which is reserved for real
        startup failures.
        """
        state = str(self._backend_health.get("state") or "")
        if not state or state == "ok" or not self.startup_banner.isHidden():
            self.backend_status_label.hide()
            return
        detail = str(self._backend_health.get("detail") or "").strip()
        if self._is_backend_auth_expired():
            text = "Trial or license key expired — subscribe at mtgacoach.com/subscribe (Setup & Repair)"
            tone = "bad"
        else:
            if state == "down":
                text, tone = "Model unavailable — playing from board math until it is back", "bad"
            else:
                text, tone = "Model slow, retrying…", "warn"
            if detail:
                text = f"{text} ({detail[:120]})"
        self.backend_status_label.setText(block(span(text, tone), size="caption"))
        self.backend_status_label.show()

    def _render_startup_status(self) -> None:
        status = self._startup_status
        if not status or status.get("ready"):
            self.startup_banner.hide()
            self._render_backend_status()
            return
        phase = str(status.get("phase", "starting"))
        failed = phase in ("error", "stopped")
        tone = "bad" if failed else "warn"
        if failed:
            heading = "Coach stopped" if phase == "stopped" else "Startup needs attention"
            explanation = (
                "Reload engine to resume coaching."
                if phase == "stopped"
                else "Check the connection details above or use Reload engine to retry."
            )
        else:
            elapsed_s = self._startup_elapsed_s + time.monotonic() - self._startup_updated_at
            heading = f"Preparing coach · {int(elapsed_s)}s"
            explanation = "Advice and autoplay are waiting for startup to finish."
        message = str(status.get("message") or "Starting coaching engine…")
        self.startup_label.setText(
            block(span(heading, tone, weight=700), gap=3)
            + block(span(message), size="caption", gap=3)
            + block(span(explanation, "muted"), size="caption")
        )
        tokens = theme.tokens()
        self.startup_banner.setStyleSheet(
            f"QFrame#startupBanner {{ background: {tokens.tint(tone, 0.10)}; "
            f"border: 1px solid {theme.color(tone)}; border-radius: {tokens.radius_card}px; }}"
        )
        self.startup_banner.show()
        self._refresh_companion()
        # The startup card owns the sidebar while it is up (#215).
        self.backend_status_label.hide()

    # -- auto-concede countdown -------------------------------------------------

    # A countdown's events: offering -> armed -> conceding -> sent -> conceded,
    # or it ends cancelled / aborted / failed / unconfirmed.
    _CONCEDE_ACTIVE = ("offering", "armed", "conceding", "sent")
    _CONCEDE_ENDED = ("cancelled", "aborted", "conceded", "failed", "unconfirmed")
    # No follow-up this long after an armed countdown's deadline (or after an
    # offer was shown): the engine went quiet, take the banner down.
    _CONCEDE_STALE_S = 15.0
    _CONCEDE_OFFER_STALE_S = 120.0

    def _on_concede_countdown(self, payload: dict[str, Any]) -> None:
        if not isinstance(payload, dict):
            return
        state = str(payload.get("state") or "")
        current = self._concede
        if (
            state != "offering"
            and current.get("state") in self._CONCEDE_ACTIVE
            and payload.get("id") is not None
            and payload.get("id") != current.get("id")
        ):
            return  # an event of an older countdown
        self._concede = dict(payload)
        self._concede_since = time.monotonic()
        if state in ("offering", "armed"):
            try:
                seconds = float(payload.get("seconds") or 10)
            except (TypeError, ValueError):
                seconds = 10.0
            self._concede_deadline = time.monotonic() + seconds
            if state == "offering" or current.get("id") != payload.get("id"):
                self.concede_cancel_btn.setEnabled(True)
                self.concede_cancel_btn.setText("Cancel")
                self.concede_cancel_btn.setToolTip("Cancel auto-concede and keep playing")
            self._concede_clear_timer.stop()
            self._concede_timer.start()
        else:
            self._concede_timer.stop()
            if state in self._CONCEDE_ENDED:
                self._concede_clear_timer.start(10000 if state in ("failed", "unconfirmed") else 5000)
        self._render_concede()

    def _clear_concede(self) -> None:
        if self._concede.get("state") not in self._CONCEDE_ACTIVE:
            self._concede = {}
            self._render_concede()

    def _concede_stale(self) -> bool:
        """An offer or countdown the engine never followed up (lost or out-of-order events)."""
        state = self._concede.get("state")
        now = time.monotonic()
        if state == "armed":
            return now > self._concede_deadline + self._CONCEDE_STALE_S
        if state == "offering":
            return now > getattr(self, "_concede_since", now) + self._CONCEDE_OFFER_STALE_S
        return False

    def _on_concede_cancel_clicked(self) -> None:
        cancel = getattr(self._session, "cancel_concede", None)
        if callable(cancel):
            cancel()
        self.concede_cancel_btn.setEnabled(False)
        self.concede_cancel_btn.setText("Cancelling…")

    def _render_concede(self) -> None:
        if self._concede_stale():
            logger.info("Auto-concede banner dropped: no word from the engine")
            self._concede = {}
        payload = self._concede
        state = str(payload.get("state") or "")
        if not state:
            self._concede_timer.stop()
            self.concede_banner.hide()
            self.concede_cancel_btn.hide()
            self._refresh_companion()
            return
        reason = str(payload.get("reason") or "")
        if state == "offering":
            tone = "bad"
            heading = "Auto-concede offered"
            detail = (
                f"The {payload.get('seconds') or 10}-second countdown starts when the coach finishes "
                "speaking. Cancel to keep playing."
            )
        elif state == "armed":
            left = max(0, math.ceil(self._concede_deadline - time.monotonic()))
            tone = "bad"
            heading = (
                f"Auto-concede in {left}s" if left else "Auto-concede: checking the board one last time…"
            )
            detail = "Autoplay concedes this game when the countdown ends."
        elif state == "conceding":
            tone, heading, detail = "bad", "Conceding this game…", ""
        elif state == "sent":
            tone, heading, detail = "bad", "Concede sent — waiting for Arena to end the game…", ""
        elif state == "conceded":
            tone, heading, detail = "muted", "Conceded this game", ""
        elif state == "unconfirmed":
            tone, heading = "bad", "Auto-concede not confirmed"
            detail = str(payload.get("message") or "Check Arena, and concede from its menu if you want to.")
            reason = ""
        elif state == "cancelled":
            tone, heading, detail = (
                "warn",
                "Auto-concede cancelled",
                "Keep playing — it won't ask again this game.",
            )
            reason = ""
        elif state == "aborted":
            tone, heading, detail = "warn", "Auto-concede stopped", ""
        else:
            tone, heading = "bad", "Auto-concede failed"
            detail = str(payload.get("message") or "Concede from Arena's menu if you want to.")
            reason = str(payload.get("error") or "")
        html = block(span(heading, tone, weight=700), gap=3)
        if reason:
            html += block(span(reason), size="caption", gap=3)
        if detail:
            html += block(span(detail, "muted"), size="caption")
        self.concede_label.setText(html)
        self.concede_cancel_btn.setVisible(state in ("offering", "armed"))
        tokens = theme.tokens()
        style = (
            f"QFrame#concedeBanner {{ background: {tokens.tint(tone, 0.10)}; "
            f"border: 1px solid {theme.color(tone)}; border-radius: {tokens.radius_card}px; }}"
        )
        if style != self._concede_style:  # the 250 ms tick only changes the text
            self._concede_style = style
            self.concede_banner.setStyleSheet(style)
        self.concede_banner.show()
        self._refresh_companion()

    def _on_game_state_changed(self, state: dict[str, Any]) -> None:
        previous_key = forecast_key(self._last_state)
        self._last_state = state if isinstance(state, dict) else {}
        self.strategy_view.show()
        if forecast_key(self._last_state) != previous_key:
            self._now = None
            self._latest_advice = None
            self._last_plan = None
            self._last_mcts = None
            self._render_turn_plan()
            self._render_tactical_line()
        self.strategy_view.set_data(self._game_plan, self._last_state)
        self._render_game_plan()
        self._render_now()
        self.update_turn_strip(self._last_state)
        self._render_board(self._last_state)
        if not self._last_state.get("turn"):
            self._last_mcts = None
            self.mcts_pill_label.hide()
            self._strategy_thinking_timer.stop()
            if self._strategy_telemetry.get("state") == "thinking":
                self._strategy_telemetry["in_flight_since"] = 0.0
                self._strategy_telemetry["state"] = "ok" if self._strategy_telemetry.get("landed") else "idle"
                self._render_inference_health()
            self._sync_now_divider()
        self._settle_geometry()

    def _render_board(self, state: dict[str, Any]) -> None:
        self.game_state_view.setText(self._format_game_state_html(state))
        self._render_inline_board()
        local = state.get("local_seat_id")
        players = [p for p in state.get("players") or [] if isinstance(p, dict)]
        you = next((p for p in players if p.get("seat_id") == local), {})
        opp = next((p for p in players if p.get("seat_id") != local), {})
        parts = []
        if players:
            parts.append(f"You {you.get('life_total', '?')} · Opponent {opp.get('life_total', '?')}")
        pool = you.get("mana_pool")
        if isinstance(pool, dict) and pool:
            mana = " ".join(f"{key}:{value}" for key, value in pool.items() if number(value))
            if mana:
                parts.append("Floating mana " + mana)
        self.position_summary.setText(" · ".join(parts))
        self.position_summary.show()
        self._refresh_companion()

    def _on_mcts_updated(self, payload: Any) -> None:
        self._last_mcts = payload
        self._render_tactical_line()

    def _render_tactical_line(self) -> None:
        payload = self._last_mcts
        if hasattr(payload, "to_dict"):
            payload = payload.to_dict()
        if not payload or not isinstance(payload, dict):
            self.mcts_pill_label.hide()
            self._sync_now_divider()
            return

        branches = payload.get("branches") or []
        blunders = payload.get("blunder_traps") or []
        best_action = payload.get("best_action") or ""
        if not branches and not best_action:
            self.mcts_pill_label.hide()
            self._sync_now_divider()
            return

        best_branch = branches[0] if branches else None
        # The line search's lines replace the heuristic branches (WP11).
        searched = isinstance(best_branch, dict) and best_branch.get("score_provenance") == "line_search"
        if best_branch:
            steps = best_branch.get("sequence_steps") or []
            if steps:
                action_text = plan_steps_text(steps, 3)
            else:
                action_text = str(best_branch.get("action") or best_action)
        else:
            action_text = str(best_action)

        # The score is a weighted life/power/hand difference, not a win
        # chance — show a word, not a percentage.
        root = float(payload.get("root_win_probability", 0.5))
        position, score_tone = (
            ("favorable", "good")
            if root >= 0.6
            else (("unfavorable", "bad") if root <= 0.4 else ("even", "warn"))
        )
        lines = [
            block(
                span("Best line" if searched else "Heuristic hint", "muted", weight=700)
                + "&nbsp;&nbsp;"
                + span(f"board {position}", score_tone, weight=700),
                size="caption",
                gap=2,
            ),
            block(span(action_text, "text"), size="caption"),
        ]
        if blunders:
            trap_txt = str(blunders[0].get("action") or "")
            if trap_txt:
                lines.append(block(span(f"Avoid: {trap_txt[:60]}", "warn"), size="caption"))

        self.mcts_pill_label.setText("".join(lines))
        self.mcts_pill_label.show()
        self._sync_now_divider()

    def _on_turn_plan_changed(self, plan: Any) -> None:
        self._last_plan = plan
        self._render_turn_plan()

    def _render_turn_plan(self) -> None:
        plan = self._last_plan
        label = span("Plan", "muted", weight=700) + "&nbsp;&nbsp;"
        text = ""
        if isinstance(plan, dict):
            steps = plan.get("steps") or plan.get("actions") or []
            goal = plan.get("goal") or plan.get("overall_strategy") or ""
            items = []
            if goal:
                items.append(label + span(goal))
            if steps:
                items.append(span(plan_steps_text(steps), "muted"))
            text = block("<br>".join(items), size="caption") if items else ""
        elif isinstance(plan, str) and plan.strip():
            text = block(label + span(plan), size="caption")

        if text:
            self.turn_plan_label.setText(text)
            self.turn_plan_label.show()
        else:
            self.turn_plan_label.hide()
        self._sync_now_divider()

    def _sync_now_divider(self) -> None:
        self.now_divider.hide()

    def _on_game_plan_changed(self, plan: Any) -> None:
        if isinstance(plan, dict):
            if is_current(self._game_plan, self._last_state) and not is_current(plan, self._last_state):
                return  # A late result must not replace the already-current assessment.
            self._game_plan = plan
            self.strategy_view.set_data(plan, self._last_state)
            self._render_game_plan()
            self._render_now()
            self._render_inference_health()
            self._record_plan_in_stream(plan)
            self._settle_geometry()

    def _record_plan_in_stream(self, plan: dict[str, Any]) -> None:
        """Log a concise strategic plan entry into the unified Match Stream when a new plan forms."""
        if not is_current(plan, self._last_state):
            return
        facts = plan.get("facts") or {}
        role = str(facts.get("role") or "").strip().upper()
        steps = [s for s in (plan.get("turn_plan") or []) if isinstance(s, dict)]
        win_conds = [str(w).strip() for w in (plan.get("win_conditions") or []) if str(w).strip()]
        plan_status = plan.get("plan_status") if isinstance(plan.get("plan_status"), dict) else {}
        turn_formed = plan_status.get("turn_formed")
        sig = f"{turn_formed}|{role}|{len(steps)}|{win_conds[0] if win_conds else ''}"
        if not (role or steps or win_conds) or sig == self._last_streamed_plan_sig:
            return
        self._last_streamed_plan_sig = sig
        parts: list[str] = []
        if role:
            parts.append(role)
        if win_conds:
            parts.append(win_conds[0])
        if steps:
            step_bits = [f"T{s.get('turn', '?')} {_plan_step_text(s)}" for s in steps[:2]]
            parts.append(" → ".join(step_bits))
        st = self._strategy_telemetry
        meta_bits: list[str] = []
        if st.get("last_ms") is not None:
            meta_bits.append(f"{st['last_ms'] / 1000.0:.1f}s")
        if st.get("last_rtok"):
            meta_bits.append(f"{st['last_rtok']}t")
        badge = f"PLAN · T{turn_formed}" if turn_formed is not None else "PLAN"
        self._append_stream_entry(
            kind="plan",
            badge=badge,
            text=" — ".join(parts),
            meta=" · ".join(meta_bits),
            tone="text",
            badge_tone="good",
        )

    def _render_game_plan(self) -> None:
        """One assessment UI: details contain reasons, never a second outlook meter."""
        if not is_current(self._game_plan, self._last_state):
            self.game_plan_label.setText(
                "No current assessment. Previous winning claims have been withdrawn."
            )
            return
        facts = self._game_plan.get("facts") or {}
        parts = []
        status = self._game_plan.get("plan_status")
        if isinstance(status, dict):
            parts.append(block(span("Game plan: ") + _plan_status_html(status)))
        role = str(facts.get("role") or "")
        if role:
            parts.append(block(span(role.upper(), _ROLE_TONES.get(role, "muted"), weight=600)))
        parts.append(block(span(str(facts.get("role_reason") or ""))))
        for flag in facts.get("flags") or []:
            parts.append(block(span(str(flag), "warn")))
        steps = [step for step in self._game_plan.get("turn_plan") or [] if isinstance(step, dict)]
        if steps:
            parts.append(block(span("Game-plan steps · conditional", weight=600)))
            for step in steps:
                parts.append(block(span(f"T{step.get('turn', '?')}: {_plan_step_text(step)}")))
        elif not facts.get("lines"):
            lookahead = [step for step in facts.get("lookahead") or [] if isinstance(step, dict)]
            if lookahead:
                parts.append(block(span("Unsearched board-math projection", weight=600)))
                for step in lookahead[:3]:
                    casts = ", ".join(map(str, step.get("casts") or [])) or "No cast projected"
                    parts.append(block(span(f"T{step.get('turn', '?')}: {casts}")))
        for objective in self._game_plan.get("win_conditions") or []:
            parts.append(block(span("Plan objective: " + str(objective), "muted")))
        ledger = self._game_plan.get("ledger") or {}
        for lesson in ledger.get("lessons") or []:
            parts.append(block(span("So far: " + str(lesson), "warn")))
        self.game_plan_label.setText("".join(parts))

    def _on_status_changed(self, key: str, val: str) -> None:
        self._dot_values[key] = val
        self._refresh_status_dots()

        if key == "AUTOPILOT":
            paused = "PAUSED" in val
            ap_on = "ON" in val or paused
            state = "paused" if paused else "on" if ap_on else "off"
            self.ap_btn.setText(
                "Pause autoplay"
                if ap_on and not paused
                else "Autoplay paused"
                if paused
                else "Enable autoplay"
            )
            self._render_now()
            self.ap_btn.setToolTip(
                "Paused: see the latest autoplay notice. Toggle off/on to retry."
                if paused
                else "Toggle autoplay — automatically plays the current match"
            )
            self.ap_btn.setProperty("state", state)
            theme.repolish(self.ap_btn)
        elif key == "GRIND":
            self._grind_enabled = val.strip().upper() == "ON"
            self.auto_quest_btn.setText("Grind: On" if self._grind_enabled else "Grind: Off")
            self.auto_quest_status_label.setVisible(self._grind_enabled)
            self._render_auto_queue_status()
        elif key == "AUTO_QUEST":
            self.auto_quest_status_label.setText("Grind: " + val)
            self.auto_quest_status_label.setVisible(self._grind_enabled)
        elif key == "AUTO_QUEUE":
            state = val.strip().upper()
            if state in {"ON", "OFF"}:
                self._auto_queue_enabled = state == "ON"
                if not self._auto_queue_enabled:
                    self._auto_queue_detail = ""
                self._render_auto_queue_status()
        elif key == "AUTO_QUEUE_DETAIL":
            prev_detail = self._auto_queue_detail.strip()
            self._auto_queue_detail = val
            self._render_auto_queue_status()
            notice = val.strip()
            if notice != prev_detail and notice.lower().startswith(
                (
                    "auto-queue stopped",
                    "paused:",
                    "waiting for arena's home",
                    "arena is on ",
                    "waiting for autoplay",
                    "cannot start ",
                    "draft autoplay paused",
                )
            ):
                self.append_log(notice, role="status")
                if not (self._last_state.get("match_id") and self._last_state.get("turn")):
                    self._now = (datetime.datetime.now().strftime("%H:%M"), notice)
                    self._render_now()
        elif key == "ARENA":
            self._render_arena_status()
        elif key == "STYLE":
            self.style_btn.setText(f"Advice: {val}")
        elif key == "MUTE":
            self.mute_btn.setText(f"Mute: {val}")
            self.mute_btn.setProperty("state", "on" if val.strip().lower() == "on" else "off")
            theme.repolish(self.mute_btn)
        elif key in ("VOICE", "VOICE_ID"):
            voice_name = val
            if voice_name.lower().startswith("changed to:"):
                voice_name = voice_name.split(":", 1)[1].strip()
            if "(saved)" in voice_name.lower():
                voice_name = voice_name.replace("(saved)", "").strip()
            if voice_name.lower().startswith("tts voice:"):
                voice_name = voice_name.split(":", 1)[1].strip()
            self.voice_btn.setText(f"Voice: {voice_name}")
        elif key in ("SPEED", "VOICE_SPEED"):
            speed_val = val
            if speed_val.lower().startswith("changed to:"):
                speed_val = speed_val.split(":", 1)[1].strip()
            if "(saved)" in speed_val.lower():
                speed_val = speed_val.replace("(saved)", "").strip()
            if not speed_val.endswith("x") and not speed_val.endswith("X"):
                speed_val = f"{speed_val}x"
            self.speed_btn.setText(f"Speed: {speed_val}")

    def _render_arena_status(self) -> None:
        message = self._dot_values.get("ARENA", "").strip()
        self.arena_status_label.setText(block(span(message, "warn"), size="caption"))
        self.arena_status_label.setVisible(bool(message))

    # ------------------------------------------------------------------
    # Device selection
    # ------------------------------------------------------------------
    def _game_device(self) -> str:
        device = str(self._settings.get("game_device", "desktop") or "desktop")
        return device if device in GAME_DEVICES else "desktop"

    def _cycle_game_device(self) -> None:
        current = self._game_device()
        next_device = GAME_DEVICES[(GAME_DEVICES.index(current) + 1) % len(GAME_DEVICES)]
        self._settings.set("game_device", next_device)
        self.device_btn.setText(f"Play on: {_device_label(next_device)}")
        # The coach links the phone (or stops mirroring it) only at start.
        self._dot_values.pop("DEVICE", None)
        self._refresh_status_dots()
        self.voice_style_popover.hide()
        self.restart_requested.emit()

    # ------------------------------------------------------------------
    # Feed, Now card, bug reports
    # ------------------------------------------------------------------
    def _on_bug_report_saved(self, path: str, error: str) -> None:
        open_discord = self._pending_discord_bug_dialog
        copy_report_text = self._pending_clipboard_debug_report
        self._pending_discord_bug_dialog = False
        self._pending_clipboard_debug_report = False
        if error or not path:
            self.append_log(f"Failed to save bug report: {error or 'no path'}", role="error")
            if open_discord:
                self.open_discord_bug_dialog(report_path="")
            return

        from pathlib import Path

        from PySide6.QtWidgets import QApplication

        p = Path(path).resolve()
        self._last_bug_report_path = str(p)
        file_url = p.as_uri()

        try:
            clipboard = QApplication.clipboard()
            if copy_report_text:
                from arenamcp.bug_report_upload import format_clipboard_debug_report

                report_text = format_clipboard_debug_report(p)
                if clipboard is not None:
                    clipboard.setText(report_text)
                self.append_log(
                    f"Redacted debug report copied to clipboard (saved to {p.name}).",
                    role="status",
                )
            else:
                if clipboard is not None:
                    clipboard.setText(file_url)
                self.append_log(f"Bug report saved — link copied to clipboard:\n{file_url}", role="status")
        except Exception as exc:
            self.append_log(f"Bug report saved to: {path} (clipboard copy failed: {exc})", role="status")

        # Keep transient confirmation within the recovery row's compact label budget.
        # The full saved path and clipboard result remain in Activity.
        self.bug_report_btn.setText("Copied" if copy_report_text else "Saved")
        QTimer.singleShot(3000, lambda: self.bug_report_btn.setText(_BUG_REPORT_LABEL))

        if open_discord:
            self.open_discord_bug_dialog(report_path=str(p))

    def open_discord_bug_dialog(self, report_path: str | None = None) -> None:
        """Open the user-reviewed Discord #bug-reports dialog with latest local report."""
        from pathlib import Path

        from arenamcp.desktop.discord_bug_dialog import DiscordBugReportDialog
        from arenamcp.logging_config import LOG_DIR

        if report_path is None:
            report_path = self._last_bug_report_path
            if not report_path:
                bug_dir = Path(LOG_DIR) / "bug_reports"
                if bug_dir.is_dir():
                    candidates = sorted(
                        bug_dir.glob("bug_*.json"), key=lambda p: p.stat().st_mtime, reverse=True
                    )
                    if candidates:
                        report_path = str(candidates[0])

        dialog = DiscordBugReportDialog(report_path=report_path or None, parent=self)
        dialog.exec()
        if dialog.result_thread_url:
            self.append_log(f"Bug report posted to Discord: {dialog.result_thread_url}", role="status")

    def _on_bug_report_confirmation_requested(self, request: dict[str, Any]) -> None:
        """Show the exact destination and contents before any public filing."""
        request_id = str(request.get("request_id") or "")
        if not request_id:
            return
        if self._bug_report_dialog_open:
            # Never stack dialogs; the newer request is cancelled, not published.
            self._session.cancel_bug_report(request_id)
            self.append_log(
                "Another bug report confirmation is already open; this request was cancelled.",
                role="status",
            )
            return

        destination = str(request.get("destination") or "")
        title = str(request.get("title") or "")
        body = str(request.get("body") or "")
        report_path = str(request.get("report_path") or "")

        dialog = QDialog(self)
        dialog.setWindowTitle("File a public bug report?")
        layout = QVBoxLayout(dialog)

        intro = QLabel(
            "Nothing has been sent yet. Confirming publishes the report below to GitHub "
            "under this project's issue tracker."
        )
        intro.setWordWrap(True)
        layout.addWidget(intro)

        destination_label = QLabel(f"Destination: {destination}")
        destination_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        destination_label.setWordWrap(True)
        layout.addWidget(destination_label)

        title_label = QLabel(f"Title: {title}")
        title_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        title_label.setWordWrap(True)
        layout.addWidget(title_label)

        body_view = QTextEdit()
        body_view.setReadOnly(True)
        body_view.setPlainText(body)
        body_view.setMinimumHeight(220)
        layout.addWidget(body_view)

        if report_path:
            path_label = QLabel(f"Local copy kept at: {report_path}")
            path_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            path_label.setWordWrap(True)
            layout.addWidget(path_label)

        buttons = QDialogButtonBox()
        publish_button = buttons.addButton("Publish to GitHub", QDialogButtonBox.ButtonRole.AcceptRole)
        cancel_button = buttons.addButton("Cancel", QDialogButtonBox.ButtonRole.RejectRole)
        cancel_button.setDefault(True)
        publish_button.setAutoDefault(False)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)

        self._bug_report_dialog_open = True
        try:
            accepted = dialog.exec() == QDialog.DialogCode.Accepted
        finally:
            self._bug_report_dialog_open = False

        if accepted:
            self._session.confirm_bug_report(request_id)
            self.append_log(f"Publishing confirmed bug report to {destination}…", role="status")
        else:
            self._session.cancel_bug_report(request_id)
            self.append_log(
                f"Public filing cancelled. Local report kept at {report_path}.",
                role="status",
            )

    def _on_spoken_line(self, text: str) -> None:
        if self._execution_trace(text):
            self._on_log_emitted(text, "debug")
            return
        self._append_subtitle(text, "Coach")
        display_text = text
        if self._latest_advice:
            detailed, label = self._latest_advice
            if label in {"DRAFT", "DECK"} and detailed.startswith(text):
                display_text = detailed
        self._now = (datetime.datetime.now().strftime("%H:%M"), display_text)
        self._render_now()
        if self._activity_history:
            _, previous, role = self._activity_history[-1]
            if role in {"advice", "spoken"} and _same_feed_line(previous, text):
                return
        self.append_log(text, role="spoken")

    def _on_subtitle_line(self, text: str, speaker: str = "Coach") -> None:
        if self._execution_trace(text):
            return
        self._append_subtitle(text, speaker or "Coach")

    @staticmethod
    def _subtitle_line_html(stamp: str, speaker: str, text: str) -> str:
        speaker_tone = "accent" if speaker in ("Play-by-play", "Analyst") else "good"
        return block(
            span(stamp, "muted", size="caption")
            + "&nbsp;&nbsp;"
            + span(speaker, speaker_tone, size="caption", weight=700)
            + "<br>"
            + span(text, "text", size="body", weight=400),
            gap=6,
        )

    def _append_subtitle(self, text: str, speaker: str = "Coach") -> None:
        clean = (text or "").strip()
        if not clean or not hasattr(self, "subtitles_view"):
            return
        if self._subtitle_history and _same_feed_line(self._subtitle_history[-1][2], clean):
            prev_stamp, prev_speaker, _ = self._subtitle_history[-1]
            if prev_speaker == "Coach" and speaker != "Coach":
                self._subtitle_history[-1] = (prev_stamp, speaker, clean)
                self._render_subtitles()
            return
        stamp = datetime.datetime.now().strftime("%H:%M:%S")
        self._subtitle_history.append((stamp, speaker, clean))
        if len(self._subtitle_history) > MAX_FEED_LINES:
            del self._subtitle_history[: len(self._subtitle_history) - MAX_FEED_LINES]
        self._render_subtitles()
        speaker_tone = "accent" if speaker in ("Play-by-play", "Analyst") else "good"
        self._append_stream_entry(
            kind="subtitle",
            badge=speaker.upper(),
            text=clean,
            tone="text",
            badge_tone=speaker_tone,
        )

    def _render_subtitles(self) -> None:
        if not hasattr(self, "subtitles_view"):
            return
        sb = self.subtitles_view.verticalScrollBar()
        old_pos = sb.value()
        was_at_bottom = self._subtitles_follow_latest
        self._subtitles_updating = True
        self.subtitles_view.document().setDefaultStyleSheet(theme.rich_text_css())
        if self._subtitle_history:
            body = "".join(self._subtitle_line_html(*entry) for entry in self._subtitle_history)
        else:
            body = block(
                span("Spoken coaching and commentary will appear here. Scroll back anytime.", "muted"),
                size="caption",
            )
        self.subtitles_view.setHtml(body)
        if was_at_bottom:
            sb.setValue(sb.maximum())
        else:
            sb.setValue(min(old_pos, sb.maximum()))
        self._subtitles_updating = False
        if was_at_bottom:
            self._scroll_subtitles_to_latest()
            QTimer.singleShot(0, self._scroll_subtitles_to_latest)

    def _on_subtitles_scrolled(self, value: int) -> None:
        if self._subtitles_updating:
            return
        sb = self.subtitles_view.verticalScrollBar()
        self._subtitles_follow_latest = value >= sb.maximum() - 10
        self.subtitles_live_btn.setVisible(not self._subtitles_follow_latest)

    def _on_subtitles_range_changed(self, _minimum: int, _maximum: int) -> None:
        if not self._subtitles_updating:
            self._scroll_subtitles_to_latest()

    def _scroll_subtitles_to_latest(self) -> None:
        if not self._subtitles_follow_latest or not hasattr(self, "subtitles_view"):
            return
        self._subtitles_updating = True
        sb = self.subtitles_view.verticalScrollBar()
        sb.setValue(sb.maximum())
        self._subtitles_updating = False
        self.subtitles_live_btn.hide()

    def _follow_subtitles_latest(self) -> None:
        self._subtitles_follow_latest = True
        self._scroll_subtitles_to_latest()
        QTimer.singleShot(0, self._scroll_subtitles_to_latest)

    def _render_now(self) -> None:
        facts = self._game_plan.get("facts") or {}
        reason = str(facts.get("role_reason") or "") if is_current(self._game_plan, self._last_state) else ""
        self.now_reason.setText(reason[:177] + "…" if len(reason) > 180 else reason)
        self.now_reason.setToolTip(reason)
        self.now_reason.hide()
        threats = facts.get("threats") or []
        watch = str((facts.get("flags") or [""])[0])
        if not watch and threats and isinstance(threats[0], dict):
            watch = ": ".join(str(threats[0].get(k) or "") for k in ("name", "why"))
        self.watch_label.setText(
            "Watch for: " + watch if watch and is_current(self._game_plan, self._last_state) else ""
        )
        self.watch_label.hide()
        if self._last_state.get("match_id") and self._last_state.get("turn"):
            heading, ownership = decision_heading(
                self._last_state, self._game_plan, self._dot_values.get("AUTOPILOT", "")
            )
            self.now_text.setText(heading)
            self.now_text.setProperty("empty", False)
            self.priority_label.setText(ownership)
            self.now_time.setText("")
        elif self._now is not None:
            stamp, text = self._now
            self.now_text.setText(text)
            self.now_text.setProperty("empty", False)
            self.now_time.setText(stamp)
            self.priority_label.clear()
        else:
            self.now_text.setText(_NOW_EMPTY)
            self.now_text.setProperty("empty", False)
            self.now_time.setText("")
            self.priority_label.clear()
        self.advice_detail.setText(self._now[1] if self._now else "")
        theme.repolish(self.now_text)
        self._refresh_companion()

    @staticmethod
    def _execution_trace(text: str) -> bool:
        return bool(
            re.match(
                r"^(?:Plan complete\b|Planning:|PLAN:|\[\d+/\d+\]\s|\d+\.\s+declare_)",
                text.strip(),
                re.IGNORECASE,
            )
        )

    def _on_advice_received(self, text: str, label: str) -> None:
        if not text.strip():
            return
        from arenamcp.deck_recommendation import ADVICE_LABEL as DECK_ADVICE_LABEL
        from arenamcp.standalone_auto_queue import LOSS_SAFEGUARD_LABEL

        if label in (LOSS_SAFEGUARD_LABEL, DECK_ADVICE_LABEL):
            return
        if self._execution_trace(text):
            self._on_log_emitted(text, "debug")
            return
        self._latest_advice = (text, label)
        # Advice is useful even when narration is muted, suppressed, or has not
        # arrived yet. The passive desktop never requires a chat interaction.
        self._now = (datetime.datetime.now().strftime("%H:%M"), text)
        self._render_now()
        tac = self._tactical_telemetry
        meta_bits: list[str] = []
        if tac.get("last_at") and (time.monotonic() - float(tac["last_at"])) <= 8.0:
            if tac.get("last_ms") is not None:
                meta_bits.append(f"{tac['last_ms'] / 1000.0:.1f}s")
            if tac.get("last_rtok"):
                meta_bits.append(f"{tac['last_rtok']}t")
        badge = str(label or "PLAY").strip().upper()[:12]
        self._append_stream_entry(
            kind="play",
            badge=badge,
            text=text,
            meta=" · ".join(meta_bits),
            tone="text",
            badge_tone="accent",
        )
        self.append_log(text, role="advice")

    def _on_log_emitted(self, msg: str, role: str) -> None:
        if self._execution_trace(msg) and role != "error" and not self._debug_logging:
            return
        if role in self._PERTINENT_LOG_ROLES or self._debug_logging:
            self.append_log(msg, role=role)

    def _on_error_occurred(self, err: str) -> None:
        self.append_log(err, role="error")

    @staticmethod
    def _feed_line_html(stamp: str, text: str, role: str) -> str:
        tone, size, weight = _FEED_STYLE.get(role, _FEED_STYLE["status"])
        return block(
            span(stamp, "muted", size="caption")
            + "&nbsp;&nbsp;"
            + span(text, tone, size=size, weight=weight),
            gap=4,
        )

    def append_log(self, text: str, role: str = "status") -> None:
        """Append a line to the activity feed (oldest first, newest at the bottom)."""
        if not text.strip():
            return
        if (
            self._activity_history
            and role != "error"
            and _same_feed_line(self._activity_history[-1][1], text)
        ):
            return
        stamp = datetime.datetime.now().strftime("%H:%M")
        first_line = text.splitlines()[0]
        self.latest_event.setText(
            "Latest · " + (first_line[:177] + "…" if len(first_line) > 180 else first_line)
        )
        self.latest_event.setToolTip(text)
        self._activity_history.append((stamp, text, role))
        if len(self._activity_history) > MAX_FEED_LINES:
            del self._activity_history[: len(self._activity_history) - MAX_FEED_LINES]

        doc = self.log_view.document()
        self._feed_updating = True

        cursor = QTextCursor(doc)
        cursor.movePosition(QTextCursor.MoveOperation.End)
        if not doc.isEmpty():
            cursor.insertBlock()
        cursor.insertHtml(self._feed_line_html(stamp, text, role))

        while doc.blockCount() > MAX_FEED_LINES:
            first = doc.firstBlock()
            del_cursor = QTextCursor(first)
            del_cursor.setPosition(first.next().position(), QTextCursor.MoveMode.KeepAnchor)
            del_cursor.removeSelectedText()

        self._feed_updating = False
        self._scroll_feed_to_latest()
        # Qt can finish wrapping/layout after insertHtml returns. Follow the
        # resulting range as well as the immediate document size.
        QTimer.singleShot(0, self._scroll_feed_to_latest)
        if role not in ("advice", "spoken"):
            self._append_stream_entry(
                kind="error" if role == "error" else "status",
                badge="ERROR" if role == "error" else "STATUS",
                text=text,
                tone="bad" if role == "error" else "muted",
                badge_tone="bad" if role == "error" else "muted",
            )
        self._refresh_companion()

    def _on_feed_scrolled(self, value: int) -> None:
        if self._feed_updating:
            return
        sb = self.log_view.verticalScrollBar()
        self._feed_follow_latest = value >= sb.maximum() - 10
        self.latest_feed_btn.setVisible(not self._feed_follow_latest)

    def _on_feed_range_changed(self, _minimum: int, _maximum: int) -> None:
        if not self._feed_updating:
            self._scroll_feed_to_latest()

    def _scroll_feed_to_latest(self) -> None:
        if not self._feed_follow_latest:
            return
        self._feed_updating = True
        sb = self.log_view.verticalScrollBar()
        sb.setValue(sb.maximum())
        self._feed_updating = False
        self.latest_feed_btn.hide()

    def _follow_feed_latest(self) -> None:
        self._feed_follow_latest = True
        self._scroll_feed_to_latest()
        QTimer.singleShot(0, self._scroll_feed_to_latest)

    def _render_feed(self) -> None:
        sb = self.log_view.verticalScrollBar()
        old_position = sb.value()
        self._feed_updating = True
        self.log_view.setHtml(
            "".join(self._feed_line_html(stamp, text, role) for stamp, text, role in self._activity_history)
        )
        sb.setValue(old_position)
        self._feed_updating = False
        self._scroll_feed_to_latest()
        QTimer.singleShot(0, self._scroll_feed_to_latest)

    # ------------------------------------------------------------------
    # Turn strip and status chips
    # ------------------------------------------------------------------
    def update_turn_strip(self, game_state: dict[str, Any]) -> None:
        turn = game_state.get("turn") or {}
        turn_num = turn.get("turn_number") or game_state.get("turn_number", 0)
        phase = turn.get("phase") or game_state.get("phase", "") or ""
        phase_short = _pretty_phase(phase)

        local_seat = game_state.get("local_seat_id")
        active_player = turn.get("active_player")
        match_id = game_state.get("match_id")
        pending = str(game_state.get("pending_decision") or "")

        if game_state.get("game_over") or game_state.get("result"):
            self.turn_strip.setText("Match complete")
            self.turn_strip.setProperty("who", "none")
        elif "mulligan" in pending.lower() or (match_id and not turn_num and not phase):
            self.turn_strip.setText("Game starting · Mulligan")
            self.turn_strip.setProperty("who", "you")
        elif not turn_num and not phase:
            self.turn_strip.setText("Waiting for MTGA…")
            self.turn_strip.setProperty("who", "none")
        else:
            if active_player is not None and local_seat is not None:
                is_your_turn = int(active_player) == int(local_seat)
                who = "you" if is_your_turn else "opp"
                who_label = "Your turn" if is_your_turn else "Opponent's turn"
            else:
                who = "none"
                who_label = "Turn"
            phase_display = f" · {phase_short}" if phase_short else ""
            self.turn_strip.setText(f"{who_label} · T{turn_num}{phase_display}")
            self.turn_strip.setProperty("who", who)

        theme.repolish(self.turn_strip)

    def _refresh_status_dots(self) -> None:
        model = self._dot_values.get("MODEL") or "Model pending"
        bridge_val = self._dot_values.get("BRIDGE") or ""
        # "Connected (<runtime>)" | "Disconnected" | "Log mode"; "ON" from older builds.
        bridge_on = bridge_val.startswith("Connected") or bridge_val == "ON"
        bridge_runtime = (
            bridge_val[bridge_val.find("(") + 1 : bridge_val.rfind(")")] if "(" in bridge_val else ""
        )
        seat = self._dot_values.get("SEAT") or "?"
        in_game = seat != "?" or self._dot_values.get("GAME") == "IN_MATCH"

        startup_phase = self._startup_status.get("phase")
        preparing = bool(self._startup_status) and not self._startup_status.get("ready")
        auth_expired = (
            self._backend_health.get("state") in ("degraded", "down") and self._is_backend_auth_expired()
        )
        model_tone = (
            "bad"
            if startup_phase in ("error", "stopped") or auth_expired
            else "warn"
            if preparing
            else "good"
            if self._dot_values.get("MODEL")
            else "muted"
        )
        model_label = (
            "Coach ready"
            if self._startup_status.get("ready")
            else "Coach configured"
            if self._dot_values.get("MODEL")
            else "Coach starting"
        )
        if model_tone == "bad":
            model_label = "Coach needs attention"
        self.model_chip.setText(span("●", model_tone) + "&nbsp;" + span(model_label, "text", weight=600))
        self.model_chip.setToolTip(
            "Trial or license key expired — subscribe at mtgacoach.com/subscribe and enter your key in Setup & Repair."
            if auth_expired
            else "Coaching is not ready yet; see the startup status below."
            if preparing
            else "Coach ready. Model used for advice."
            if self._startup_status.get("ready")
            else f"Model configured for advice: {model}"
        )

        device = self._dot_values.get("DEVICE") or ""
        if device.startswith("ANDROID"):
            phone = device.split(":", 1)[1] if ":" in device else ""
            if not phone:
                self.source_chip.setText(span("●", "bad") + "&nbsp;Android · no phone")
                self.source_chip.setToolTip(
                    "No phone with MTGA found over adb. Plug it in with USB debugging on, then restart the "
                    "coach; Setup & Repair checks the phone."
                )
            else:
                phone_bridge = bridge_on and bridge_runtime in ("", "il2cpp-android")
                self.source_chip.setText(
                    span("●", "good" if phone_bridge else "warn") + "&nbsp;" + span(f"Android · {phone}")
                )
                if phone_bridge:
                    tip = ", actions through the bridge in MTGA."
                elif bridge_on:
                    tip = (
                        ". The bridge is held by MTGA on this computer, not the phone; close MTGA here so "
                        "autoplay can act on the phone."
                    )
                else:
                    tip = (
                        ". The bridge isn't connected, so autoplay can't act: start MTGA on the phone. After an "
                        "MTGA update, re-run spikes/android-il2cpp/install.sh."
                    )
                self.source_chip.setToolTip(f"MTGA on {phone}: game log mirrored over adb{tip}")
        elif bridge_on:
            self.source_chip.setText(span("●", "good") + "&nbsp;Arena connected")
            self.source_chip.setToolTip("Game state from Player.log, enriched by the GRE bridge")
        else:
            self.source_chip.setText(span("●", "good" if in_game else "muted") + "&nbsp;Log watcher")
            tip = "Game state from Player.log"
            if sys.platform != "darwin":
                tip += " — the GRE bridge isn't connected, so autoplay can't submit actions"
            self.source_chip.setToolTip(tip)

    def set_debug_logging(self, enabled: bool) -> None:
        self._debug_logging = bool(enabled)
        self._settings.set("desktop_debug_logging", self._debug_logging)

    def _restyle(self) -> None:
        """Re-render every rich-text view with the new theme's colours."""
        self._refresh_status_dots()
        self._render_startup_status()
        self._render_concede()
        self._render_arena_status()
        self._render_auto_queue_status()
        self._render_board(self._last_state)
        self._render_tactical_line()
        self._render_turn_plan()
        self._render_game_plan()
        self.strategy_view.refresh()
        self._render_now()
        self._render_feed()
        self._render_subtitles()
        self._render_stream()
        self._render_inference_health()

    # -- HTML Game State Formatter --------------------------------------------

    def _format_game_state_html(self, state: dict[str, Any]) -> str:
        players = state.get("players", []) or []
        hand = state.get("hand", []) or []
        battlefield = state.get("battlefield", []) or []
        if not players and not hand and not battlefield:
            return span("The board shows up here once a match starts.", "muted")

        local_seat = state.get("local_seat_id")
        you = next((p for p in players if p.get("is_local") or p.get("seat_id") == local_seat), {})
        opp = next((p for p in players if p.get("seat_id") != you.get("seat_id")), {})
        you_life = you.get("life_total", 20)
        opp_life = opp.get("life_total", 20)

        your_bf = [
            c
            for c in battlefield
            if c.get("controller_seat_id") == local_seat or c.get("owner_seat_id") == local_seat
        ]
        opp_bf = [
            c
            for c in battlefield
            if c.get("controller_seat_id") != local_seat and c.get("owner_seat_id") != local_seat
        ]

        def is_type(card: dict[str, Any], word: str) -> bool:
            return word in str(card.get("type_line", "")).lower()

        def creature_list(cards: list[dict[str, Any]]) -> str:
            creatures = [c for c in cards if is_type(c, "creature")]
            if not creatures:
                return span("none", "muted")
            parts = []
            for c in creatures[:6]:
                part = span(f"{c.get('name', '?')} {c.get('power', 0)}/{c.get('toughness', 0)}")
                if c.get("is_tapped"):
                    part += span(" tapped", "muted")
                parts.append(part)
            if len(creatures) > 6:
                parts.append(span(f"+{len(creatures) - 6} more", "muted"))
            return " · ".join(parts)

        def label(text: str) -> str:
            return span(text, "muted", weight=700) + "&nbsp;&nbsp;"

        life_rows = block(
            span("Opponent", "opp", weight=700)
            + "&nbsp;&nbsp;"
            + span(f"♥ {opp_life}", "opp", size="emphasis", weight=700)
            + "&nbsp;&nbsp; "
            + span(f"board {len(opp_bf)}", "muted", size="caption")
        ) + block(
            span("You", "you", weight=700)
            + "&nbsp;&nbsp;"
            + span(f"♥ {you_life}", "you", size="emphasis", weight=700)
            + "&nbsp;&nbsp; "
            + span(
                (
                    f"{_plural(len(hand), 'known card')} · hand incomplete"
                    if state.get("hand_complete") is False
                    else f"{_plural(len(hand), 'card')} in hand"
                )
                + f" · board {len(your_bf)}",
                "muted",
                size="caption",
            ),
            gap=3,
        )

        hand_items = []
        for c in hand:
            if isinstance(c, dict):
                cost = str(c.get("mana_cost") or "").replace("{", "").replace("}", "")
                item = span(c.get("name") or "?")
                if cost:
                    item += " " + span(cost, "muted")
                hand_items.append(item)
        hand_line = " · ".join(hand_items) if hand_items else span("empty", "muted")

        land_counts = Counter(str(c.get("name", "?")) for c in your_bf if is_type(c, "land"))
        lands = ", ".join(f"{name} ×{n}" if n > 1 else name for name, n in land_counts.items())
        lands_line = span(lands) if lands else span("none", "muted")

        details = "<br>".join(
            [
                label("Hand") + hand_line,
                label("Your creatures") + creature_list(your_bf),
                label("Lands") + lands_line,
                label("Their creatures") + creature_list(opp_bf),
            ]
        )
        return life_rows + block(details, size="caption")
