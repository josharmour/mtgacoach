"""Native glanceable forecasts: an animated balance and inspectable searched paths."""

from __future__ import annotations

import html
import math

from PySide6.QtCore import QEasingCurve, QPointF, QSize, Qt, QVariantAnimation, Signal
from PySide6.QtGui import QPainter, QPainterPath, QPen
from PySide6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QLayout,
    QPushButton,
    QSizePolicy,
    QStyle,
    QVBoxLayout,
    QWidget,
)

from . import theme
from .companion_widgets import SummaryButton, SummaryLabel
from .strategy_model import is_current, line_outcome, number, step_text, visible_lines


def text_label(text: str = "", role: str = "small") -> QLabel:
    label = QLabel(text)
    label.setTextFormat(Qt.PlainText)
    label.setWordWrap(True)
    label.setProperty("role", role)
    label.setMinimumWidth(0)
    label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
    policy = label.sizePolicy()
    policy.setHeightForWidth(True)
    label.setSizePolicy(policy)
    return label


class Disclosure(QWidget):
    """Keeps secondary information available without competing with play."""

    def __init__(self, title: str, parent: QWidget | None = None):
        super().__init__(parent)
        self.title = title
        layout = QVBoxLayout(self)
        layout.setSizeConstraint(QLayout.SetMinimumSize)
        layout.setAlignment(Qt.AlignTop)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(3)
        self.toggle = QPushButton("▸ " + title.replace("&", "&&"))
        self.toggle.setProperty("variant", "flat")
        self.toggle.setCheckable(True)
        self.toggle.setAccessibleName(title)
        layout.addWidget(self.toggle, alignment=Qt.AlignLeft)
        self.body = QWidget()
        self.content = QVBoxLayout(self.body)
        self.content.setContentsMargins(0, 0, 0, 0)
        self.content.setSpacing(5)
        self.body.hide()
        layout.addWidget(self.body)
        self.toggle.toggled.connect(self.set_expanded)

    def set_expanded(self, expanded: bool) -> None:
        self.toggle.setChecked(expanded)
        self.toggle.setText(("▾ " if expanded else "▸ ") + self.title.replace("&", "&&"))
        self.body.setVisible(expanded)


class OutlookScale(QWidget):
    """A bounded, one-shot transition between heuristic assessments, never odds."""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setMinimumHeight(36)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.setFixedSize(84, 36)
        self.value: float | None = None
        self.angle = 0.0
        self.motion_enabled = True
        self.animation = QVariantAnimation(self)
        self.animation.setDuration(650)
        self.animation.setEasingCurve(QEasingCurve.OutCubic)
        self.animation.valueChanged.connect(self._animate)
        theme.on_theme_changed(self._theme_changed)

    def sizeHint(self) -> QSize:  # noqa: N802
        return QSize(84, 36)

    def minimumSizeHint(self) -> QSize:  # noqa: N802
        return self.sizeHint()

    def _animate(self, value) -> None:
        self.angle = float(value)
        self.update()

    def _theme_changed(self) -> None:
        self.set_value(self.value, animate=False)

    def set_motion(self, enabled: bool) -> None:
        self.motion_enabled = enabled
        self.set_value(self.value, animate=False)

    def set_value(self, value: int | float | None, *, animate: bool = True) -> None:
        previous = self.value
        self.value = max(0, min(100, value)) if value is not None else None
        target = (self.value - 50) * 0.38 if self.value is not None else 0.0
        if (
            animate
            and self.motion_enabled
            and self.value is not None
            and self.animation.state() == QVariantAnimation.Running
            and self.animation.endValue() == target
        ):
            return
        self.animation.stop()
        system_motion = self.style().styleHint(QStyle.SH_Widget_Animate, None, self)
        if (
            animate
            and self.motion_enabled
            and system_motion
            and self.isVisible()
            and previous is not None
            and self.value is not None
            and theme.tokens().name != theme.THEME_HIGH_CONTRAST
            and self.angle != target
        ):
            self.animation.setStartValue(self.angle)
            self.animation.setEndValue(target)
            self.animation.start()
        else:
            self.angle = target
            self.update()
        self.setAccessibleName(
            "Outlook unavailable"
            if self.value is None
            else "Board outlook: "
            + ("you ahead" if self.value >= 55 else "opponent ahead" if self.value < 45 else "even")
        )

    def hideEvent(self, event) -> None:  # noqa: N802
        self.set_value(self.value, animate=False)
        super().hideEvent(event)

    def paintEvent(self, event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        cx, cy, arm = self.width() / 2, 9.0, 28.0
        radians = math.radians(self.angle)
        tone = (
            "muted" if self.value is None or 45 <= self.value < 55 else "good" if self.value >= 55 else "warn"
        )
        painter.setPen(QPen(theme.qcolor("border"), 1))
        painter.setBrush(theme.qcolor("surface_2"))
        support = QPainterPath(QPointF(cx, cy))
        support.lineTo(cx - 6, 33)
        support.lineTo(cx + 6, 33)
        support.closeSubpath()
        painter.drawPath(support)
        ends = [
            QPointF(cx + side * arm * math.cos(radians), cy + side * arm * math.sin(radians))
            for side in (-1, 1)
        ]
        painter.setPen(QPen(theme.qcolor(tone), 2, Qt.SolidLine, Qt.RoundCap))
        painter.drawLine(*ends)
        for point in ends:
            x, y = point.x(), point.y()
            pan = QPainterPath(QPointF(x, y))
            pan.lineTo(x - 6, y + 9)
            pan.quadTo(x, y + 16, x + 6, y + 9)
            pan.closeSubpath()
            painter.setPen(QPen(theme.qcolor("muted"), 1))
            painter.drawPath(pan)
        painter.setBrush(theme.qcolor("surface"))
        painter.drawEllipse(QPointF(cx, cy), 2, 2)


def _format_turn_plan_step(step: dict) -> str:
    """Format one strategic GamePlan turn_plan entry into a crisp single-line summary."""
    parts: list[str] = []
    if step.get("land"):
        parts.append(f"Land {step['land']}")
    for cast in step.get("cast") or step.get("casts") or []:
        parts.append(f"Cast {cast}")
    attack = step.get("attack")
    if isinstance(attack, list) and attack:
        parts.append("Attack " + ", ".join(map(str, attack)))
    elif isinstance(attack, str) and attack.strip() and attack.strip().lower() not in ("none", "no"):
        parts.append(f"Attack: {attack.strip()}")
    hold = step.get("hold") or step.get("held")
    if isinstance(hold, list) and hold:
        parts.append("Hold " + ", ".join(map(str, hold)))
    elif isinstance(hold, str) and hold.strip() and hold.strip().lower() not in ("none", "no"):
        parts.append(f"Hold {hold.strip()}")
    return " · ".join(parts) if parts else str(step.get("summary") or step.get("action") or "Hold / develop")


class StrategyView(QWidget):
    """Command Deck strategy header: Win % readout + always-visible 2-3 turn plan."""

    detailRequested = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.plan, self.state, self.lines = {}, {}, []
        self.current = self.leading = False
        self.selected = 0
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(1)

        # Header row: Verdict + Role badge on left, clean Win % readout on right.
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(6)
        text = QVBoxLayout()
        text.setContentsMargins(0, 0, 0, 0)
        text.setSpacing(0)
        self.verdict = SummaryLabel("Outlook · Waiting", role="body")
        self.reason = SummaryLabel("Strategic plan · waiting for match")
        text.addWidget(self.verdict)
        text.addWidget(self.reason)

        self.outlook_pct_label = QLabel("—")
        self.outlook_pct_label.setObjectName("outlookPctLabel")
        self.outlook_pct_label.setTextFormat(Qt.PlainText)
        self.outlook_pct_label.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.outlook_pct_label.setProperty("role", "emphasis")
        self.outlook_pct_label.setProperty("tone", "muted")
        self.outlook_pct_label.setFixedHeight(24)

        # Keep OutlookScale instantiated & synced (hidden) for motion/value test compatibility.
        self.scale = OutlookScale(self)
        self.scale.hide()

        row.addLayout(text, 1)
        row.addWidget(self.outlook_pct_label)
        layout.addLayout(row)

        # Always-visible 3-turn strategic plan strip (fixed 3-row line budget, zero jitter).
        self.plan_step_labels: list[SummaryLabel] = []
        plan_box = QVBoxLayout()
        plan_box.setContentsMargins(2, 0, 2, 0)
        plan_box.setSpacing(0)
        for idx in range(3):
            step_lbl = SummaryLabel(
                "Plan · Waiting for strategic turns…" if idx == 0 else "",
                role="small",
            )
            step_lbl.setObjectName(f"strategicTurnStep{idx}")
            self.plan_step_labels.append(step_lbl)
            plan_box.addWidget(step_lbl)
        layout.addLayout(plan_box)

        self.path_button = SummaryButton("Paths · Waiting for a position  ›")
        self.path_button.setFixedHeight(28)
        self.path_button.clicked.connect(lambda: self.inspect(0))
        layout.addWidget(self.path_button)
        theme.on_theme_changed(self.refresh)

    def inspect(self, index):
        self.selected = max(0, min(index, len(self.lines) - 1))
        self.detailRequested.emit()

    def set_data(self, plan, state):
        self.plan, self.state = plan, state
        self.lines = visible_lines(plan, state)
        self.selected = max(0, min(self.selected, len(self.lines) - 1))
        self.refresh()

    def _plan_rows(self) -> list[str]:
        """Build up to 3 always-visible turn-plan lines from GamePlan or searched lines."""
        rows: list[str] = []
        cur_turn = number((self.state.get("turn") or {}).get("turn_number")) or number(
            self.state.get("turn_number")
        )
        raw_steps = [s for s in (self.plan.get("turn_plan") or []) if isinstance(s, dict)]
        if cur_turn is not None and raw_steps:
            future_steps = [
                s for s in raw_steps if number(s.get("turn")) is None or number(s.get("turn")) >= cur_turn
            ]
            if future_steps:
                raw_steps = future_steps
        for step in raw_steps[:3]:
            t_num = step.get("turn")
            prefix = f"T{t_num}" if t_num is not None else "Next"
            rows.append(f"{prefix}: {_format_turn_plan_step(step)}")

        if not rows and self.current and self.lines:
            for step in (self.lines[0].get("steps") or [])[:3]:
                t_num = step.get("turn")
                prefix = f"T{t_num}" if t_num is not None else "Next"
                rows.append(f"{prefix}: {step_text(step)}")

        if not rows and self.current:
            facts = self.plan.get("facts") or {}
            lookahead = [s for s in (facts.get("lookahead") or []) if isinstance(s, dict)]
            for step in lookahead[:3]:
                casts = ", ".join(map(str, step.get("casts") or [])) or "Develop board"
                rows.append(f"T{step.get('turn', '?')}: {casts}")

        return rows[:3]

    def refresh(self):
        facts = self.plan.get("facts") or {}
        search = facts.get("search") or {}
        self.current = is_current(self.plan, self.state)
        self.leading = bool(
            self.current
            and self.lines
            and not search.get("truncated")
            and not self.lines[0].get("unsupported")
            and self.lines[0].get("outcome") in {"win", "alive", "dead"}
        )
        finished = bool(self.state.get("game_over") or self.state.get("result"))
        in_game = bool(self.state.get("match_id") and self.state.get("turn"))
        outlook = self.plan.get("outlook") or {}
        pct_val = number(outlook.get("pct")) if self.current else None
        self.scale.set_value(pct_val)
        verdict = (
            str(outlook.get("label") or "Unavailable").capitalize()
            if self.current
            else "Match complete"
            if finished
            else "Reassessing"
            if in_game
            else "Waiting for a game"
        )
        self.verdict.setText("Outlook · " + verdict)

        # Subtitle line: Role + primary win condition (or calm fallback).
        role = str(facts.get("role") or "").strip().upper()
        win_conds = [str(w).strip() for w in (self.plan.get("win_conditions") or []) if str(w).strip()]
        if self.current and (role or win_conds):
            pieces = [p for p in (role, win_conds[0] if win_conds else "") if p]
            self.reason.setText(" · ".join(pieces))
        elif finished:
            self.reason.setText("Match complete")
        elif in_game:
            self.reason.setText("Updating 2–3 turn strategic plan…")
        else:
            self.reason.setText("Strategic plan · waiting for match")

        why = " · ".join(map(str, outlook.get("why") or [])) if self.current else "No current assessment."
        delta_str = ""
        trend = outlook.get("trend") or []
        if self.current and len(trend) >= 2 and isinstance(trend[-2], (list, tuple)) and len(trend[-2]) == 2:
            previous = number(trend[-2][1])
            if previous is not None and pct_val is not None:
                delta = int(round(pct_val - previous))
                if abs(delta) >= 2:
                    delta_str = f" {'↑+' if delta > 0 else '↓'}{delta}"
                if abs(pct_val - previous) >= 5:
                    why += f" · {'improving' if pct_val > previous else 'declining'} since T{trend[-2][0]}"

        tone = str(outlook.get("tone") or "muted") if self.current else "muted"
        safe_tone = tone if tone in theme.TONES else "muted"

        if pct_val is not None:
            self.outlook_pct_label.setText(f"{int(round(pct_val))}%{delta_str}")
        else:
            self.outlook_pct_label.setText("—")
        if self.outlook_pct_label.property("tone") != safe_tone:
            self.outlook_pct_label.setProperty("tone", safe_tone)
            theme.repolish(self.outlook_pct_label)
        self.outlook_pct_label.setToolTip(f"Board outlook estimate. {why}")

        self.verdict.setToolTip(why)
        self.scale.setToolTip("Opponent ahead ← balance → You ahead. " + why)
        if self.verdict.property("tone") != safe_tone:
            self.verdict.setProperty("tone", safe_tone)
            theme.repolish(self.verdict)

        # Populate the 3 always-visible turn-plan rows.
        plan_rows = self._plan_rows()
        if not plan_rows:
            fallback = (
                "Match complete — waiting for next game"
                if finished
                else "Reassessing 2–3 turn plan…"
                if in_game
                else "2–3 turn strategic plan appears here during play"
            )
            plan_rows = [fallback]
        for idx, lbl in enumerate(self.plan_step_labels):
            text_val = plan_rows[idx] if idx < len(plan_rows) else ""
            lbl.setText(text_val)
            lbl.setToolTip(text_val)
            lbl_tone = "text" if idx == 0 and self.current else "muted"
            if lbl.property("tone") != lbl_tone:
                lbl.setProperty("tone", lbl_tone)
                theme.repolish(lbl)

        if self.current and self.lines:
            first = self.lines[0]
            steps = first.get("steps") or []
            action = step_text(steps[0]).split(" · ")[0] if steps else "Resolve the current attack"
            prefix = "Leading path" if self.leading else "Limited forecast"
            title = f"{prefix} · {action}  ›"
            tip = (
                "Outcome uncertain" if search.get("truncated") else line_outcome(first)
            ) + ". Click to explore paths and assumptions."
        else:
            title = "Paths · No active plan  ›" if finished or not in_game else "Paths · Rechecking  ›"
            tip = "No current recommendation. Previous winning claims have been withdrawn."
        self.path_button.setText(title)
        self.path_button.setToolTip(tip)
        self.path_button.leading = self.leading
        self.path_button.update()

    def detail_html(self):
        if not self.current:
            return "No current recommendation. " + (
                "This match is complete."
                if self.state.get("game_over") or self.state.get("result")
                else "Waiting for an assessment of the current board."
            )
        facts = self.plan.get("facts") or {}
        search = facts.get("search") or {}
        why = " · ".join(map(str, (self.plan.get("outlook") or {}).get("why") or []))
        parts = [theme.block(theme.span(why, "muted"))] if why else []
        if self.lines:
            line = self.lines[self.selected]
            heading = "Leading path" if self.selected == 0 and self.leading else f"Path {self.selected + 1}"
            parts.append(theme.block(theme.span(heading, weight=600)))
            outcome = "Outcome uncertain" if search.get("truncated") else line_outcome(line)
            parts.append(
                theme.block(theme.span(outcome, "bad" if outcome.startswith("Projected loss") else None))
            )
            posture = facts.get("posture")
            if self.selected == 0 and posture in ("attack", "hold"):
                parts.append(theme.block(theme.span("Posture: " + posture)))
            now = number(line.get("now_life"))
            if now is not None:
                parts.append(
                    theme.block(
                        theme.span(f"After current combat: your projected life {max(0, now)}", "muted")
                    )
                )
            if search.get("truncated"):
                parts.append(
                    theme.block(theme.span("Search truncated · survival and wins uncertain", "warn"))
                )
            for step in line.get("steps") or []:
                text = f"T{step.get('turn', '?')}: {step_text(step)}"
                parts.append(theme.block(theme.span(text)))
                life, opp = number(step.get("life_after")), number(step.get("opp_life_after"))
                turn = number(step.get("turn"))
                if opp is not None:
                    parts.append(
                        theme.block(
                            theme.span(
                                f"T{turn if turn is not None else '?'} · Opponent life after your attack: {max(0, opp)}",
                                "muted",
                            )
                        )
                    )
                if life is not None:
                    parts.append(
                        theme.block(
                            theme.span(
                                f"T{turn + 1 if turn is not None else '?'} · Your life after their attack: {max(0, life)}",
                                "muted",
                            )
                        )
                    )
            if line.get("unsupported"):
                parts.append(
                    theme.block(
                        theme.span("Not modeled: " + "; ".join(map(str, line["unsupported"])), "warn")
                    )
                )
            links = [
                f'<a href="path:{i}">{html.escape("Leading path" if i == 0 and self.leading else f"Path {i + 1}")}</a>'
                for i in range(len(self.lines))
            ]
            parts.append(theme.block(" · ".join(links)))
        else:
            parts.append("No supported searched paths are available.")
        interaction = self.plan.get("opp_interaction")
        if isinstance(interaction, dict) and interaction.get("known") and interaction.get("ui_line"):
            parts.append(theme.block(theme.span("Opponent interaction estimate", weight=600)))
            parts.append(theme.block(theme.span(str(interaction["ui_line"]), "muted")))
        parts.append(
            theme.block(
                theme.span(
                    "Forecast assumptions: green means the leading supported candidate found, not a promise of winning. "
                    "Future draws and unknown opponent spells are not modeled. The third turn is approximate. "
                    "Inspecting paths never changes autoplay.",
                    "muted",
                )
            )
        )
        return "".join(parts)
