"""Embedded 3-tab Deck Detail Workspace (Overview & Modifications, Cards & Legality, How to Pilot)."""

from __future__ import annotations

import inspect
import logging
from typing import Any

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from arenamcp.deck_legality import canonical_format, check_deck_legality, normalize_card_name
from arenamcp.deck_lineage import revision_win_rate_progression
from arenamcp.deck_tuner import apply_tune_changes

from . import deck_editor, theme

logger = logging.getLogger(__name__)

_TABLE_COLUMNS = ["Card", "Pile", "In deck", "Owned", "Legality"]


def _load_match_records() -> list[Any]:
    """Load recent match records when a local history database is present."""
    try:
        from arenamcp.match_history import HISTORY_FILE, MatchHistory

        if not HISTORY_FILE.is_file():
            return []
        return MatchHistory().get_recent(200)
    except Exception:
        return []


def _format_form_pills_html(recent_form: list[str]) -> str:
    """Render last-5 W/L pills as RichText using theme tokens."""
    if not recent_form:
        return theme.span("Last 5: —", "muted", size="caption")
    pills: list[str] = [theme.span("Last 5: ", "muted", size="caption")]
    for code in recent_form[-5:]:
        up = str(code or "").strip().upper()
        if up == "W":
            pills.append(theme.span(" W ", "good", size="caption", weight=700))
        elif up == "L":
            pills.append(theme.span(" L ", "bad", size="caption", weight=700))
    return " ".join(pills)


def _format_winrate_text(deck: dict[str, Any]) -> tuple[str, str]:
    wins = int(deck.get("wins") or 0)
    losses = int(deck.get("losses") or 0)
    total = wins + losses
    if total <= 0:
        return "Record: —", "muted"
    pct = round(100 * wins / total)
    tone = "good" if wins >= losses else "warn"
    prefix = "★ " if deck.get("is_winning_pick") else ""
    return f"{prefix}{pct}% ({wins}W-{losses}L)", tone


def _describe_tune_change(change: dict[str, Any]) -> str:
    kind = str(change.get("kind") or "")
    cut_card = str(change.get("cut_card") or "")
    add_card = str(change.get("add_card") or "")
    count = int(change.get("count") or 1)
    if kind == "swap_commander":
        return f"Swap Commander: {cut_card} → {add_card}"
    if kind == "swap":
        return f"Swap {count}× {cut_card} → {count}× {add_card}"
    if kind == "cut":
        return f"Cut {count}× {cut_card}"
    return f"Add {count}× {add_card}"


def _change_cost_tag(change: dict[str, Any]) -> str:
    wc = int(change.get("wildcard_cost") or 0)
    rarity = str(change.get("rarity") or "").strip()
    is_required = str(change.get("source") or "").strip().lower() == "legality"
    suffix = f"{rarity} WC" if rarity else "WC"
    if is_required:
        if wc > 0:
            return f"[Required · +{wc} {suffix}]"
        return "[Required]"
    if change.get("owned", True) and wc == 0:
        return "[Owned · 0 WC]"
    return f"[Optional +{wc} {suffix}]"


def _issue_tag_for_card(issue_code: str) -> str:
    return {
        "banned_as_commander": "Banned (Commander)",
        "banned": "Banned",
        "not_legal": "Not legal",
        "color_identity": "Color ID",
        "copy_limit": "Copy limit",
    }.get(issue_code, "Illegal")


class DeckDetailWorkspace(QWidget):
    """Embedded 3-tab detail & editing workspace for the selected deck."""

    strategyRequested = Signal()
    rebuildRequested = Signal()
    cardStudyRequested = Signal()

    def __init__(self, session: Any = None, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._session = session
        self._deck: dict[str, Any] = {}
        self._collection: dict[int, int] = {}
        self._wildcards: dict[str, int] = {}
        self._target_format: str = ""
        self._tune_changes: list[dict[str, Any]] = []
        self._pending_changes_summary: list[str] = []
        self._counts: dict[str, dict[int, int]] = {pile: {} for pile in deck_editor.EDITABLE_PILES}
        self._tune_connected = False
        self._has_deck = False

        self._build_ui()
        self._connect_signals()
        self.clear()

    def _connect_signals(self) -> None:
        if self._session is None or self._tune_connected:
            return
        tune_sig = getattr(self._session, "deckTuneChanged", None)
        if tune_sig is not None and hasattr(tune_sig, "connect"):
            tune_sig.connect(self.on_deck_tune)
            self._tune_connected = True

    def _disconnect_signals(self) -> None:
        if getattr(self, "_tune_connected", False) and self._session is not None:
            tune_sig = getattr(self._session, "deckTuneChanged", None)
            if tune_sig is not None and hasattr(tune_sig, "disconnect"):
                try:
                    tune_sig.disconnect(self.on_deck_tune)
                except (RuntimeError, TypeError):
                    pass
            self._tune_connected = False

    def closeEvent(self, event: Any) -> None:
        self._disconnect_signals()
        super().closeEvent(event)

    def isVisible(self) -> bool:
        if super().isVisible():
            return True
        win = self.window()
        if win is not None and win is not self and not win.isVisible():
            return not self.isHidden() and self.isVisibleTo(win)
        return False

    # ------------------------------------------------------------------
    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(6)

        self.tabs = QTabWidget()
        root.addWidget(self.tabs, 1)

        # ---- Tab 0: Overview & Modifications --------------------------------
        overview = QWidget()
        ov_lay = QVBoxLayout(overview)
        ov_lay.setContentsMargins(8, 8, 8, 8)
        ov_lay.setSpacing(6)

        header_card = QFrame()
        header_card.setProperty("card", True)
        hdr_lay = QVBoxLayout(header_card)
        hdr_lay.setContentsMargins(10, 8, 10, 8)
        hdr_lay.setSpacing(4)

        top_hdr = QHBoxLayout()
        self._summary = QLabel("")
        self._summary.setWordWrap(True)
        self._summary.setTextFormat(Qt.RichText)
        top_hdr.addWidget(self._summary, 1)

        self._winrate_label = QLabel("")
        self._winrate_label.setTextFormat(Qt.RichText)
        top_hdr.addWidget(self._winrate_label)

        self._form_label = QLabel("")
        self._form_label.setTextFormat(Qt.RichText)
        top_hdr.addWidget(self._form_label)
        hdr_lay.addLayout(top_hdr)

        fmt_row = QHBoxLayout()
        self._progression_label = QLabel("")
        self._progression_label.setWordWrap(True)
        self._progression_label.setTextFormat(Qt.RichText)
        fmt_row.addWidget(self._progression_label, 1)

        self._format_picker = QComboBox()
        self._format_picker.setAccessibleName("Target format for legality check")
        self._format_picker.addItem("Auto format", "")
        for label, key in deck_editor._FORMAT_CHOICES:
            self._format_picker.addItem(label, key)
        self._format_picker.currentIndexChanged.connect(self._on_format_changed)
        fmt_row.addWidget(self._format_picker)
        hdr_lay.addLayout(fmt_row)

        self._legality_label = QLabel("")
        self._legality_label.setWordWrap(True)
        self._legality_label.setTextFormat(Qt.RichText)
        hdr_lay.addWidget(self._legality_label)
        ov_lay.addWidget(header_card)

        tune_bar = QHBoxLayout()
        self._tune_goal_input = QLineEdit()
        self._tune_goal_input.setPlaceholderText(
            "Ask Coach how to improve this deck (e.g. beat aggro, fix mana, legalize for Competitive Brawl)"
        )
        self._tune_owned_only = QCheckBox("Owned cards only")
        self._tune_owned_only.setChecked(True)
        self._tune_btn = QPushButton("Show Modifications")
        self._tune_btn.setProperty("variant", "primary")
        self._tune_btn.setToolTip(
            "Review this deck's legality, curve, and recent losses and propose concrete in-place swaps"
        )
        self._tune_btn.clicked.connect(self.request_coach_tune)
        tune_bar.addWidget(self._tune_goal_input, 1)
        tune_bar.addWidget(self._tune_owned_only)
        tune_bar.addWidget(self._tune_btn)
        ov_lay.addLayout(tune_bar)

        self._tune_diagnosis = QLabel("")
        self._tune_diagnosis.setWordWrap(True)
        self._tune_diagnosis.setTextFormat(Qt.RichText)
        self._tune_diagnosis.hide()
        ov_lay.addWidget(self._tune_diagnosis)

        self._tune_list = QListWidget()
        self._tune_list.setMinimumHeight(110)
        self._tune_list.itemChanged.connect(self._on_tune_item_changed)
        self._tune_list.hide()
        ov_lay.addWidget(self._tune_list, 1)

        ov_actions = QHBoxLayout()
        self._apply_tune_btn = QPushButton("Apply Checked Changes Locally")
        self._apply_tune_btn.setToolTip(
            "Stage the checked Coach suggestions into this deck in place before saving to Arena"
        )
        self._apply_tune_btn.clicked.connect(self._apply_checked_tune_changes)
        self._apply_tune_btn.hide()
        ov_actions.addWidget(self._apply_tune_btn)

        ov_actions.addStretch(1)

        self._craft_btn = QPushButton("Craft Missing…")
        self._craft_btn.setToolTip("Review wildcard breakdown and confirm before spending wildcards")
        self._craft_btn.clicked.connect(self._confirm_craft)
        ov_actions.addWidget(self._craft_btn)

        self.save_btn = QPushButton("Apply Changes to Arena (In Place)")
        self.save_btn.setProperty("variant", "primary")
        self.save_btn.setToolTip("Update this deck in place in Arena through the bridge (zero clone debris)")
        self.save_btn.clicked.connect(self._save)
        ov_actions.addWidget(self.save_btn)
        ov_lay.addLayout(ov_actions)

        self._status = QLabel("")
        self._status.setWordWrap(True)
        self._status.setTextFormat(Qt.RichText)
        ov_lay.addWidget(self._status)
        ov_lay.addStretch(0)

        self.tabs.addTab(overview, "Overview && Modifications")

        # ---- Tab 1: Cards & Legality ---------------------------------------
        cards_tab = QWidget()
        cards_lay = QVBoxLayout(cards_tab)
        cards_lay.setContentsMargins(8, 8, 8, 8)
        cards_lay.setSpacing(6)

        self._table = QTableWidget(0, len(_TABLE_COLUMNS))
        self._table.setHorizontalHeaderLabels(_TABLE_COLUMNS)
        self._table.verticalHeader().setVisible(False)
        self._table.setEditTriggers(QTableWidget.NoEditTriggers)
        self._table.setSelectionBehavior(QTableWidget.SelectRows)
        self._table.setSelectionMode(QTableWidget.SingleSelection)
        self._table.setShowGrid(False)
        self._table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        for col in (1, 2, 3, 4):
            self._table.horizontalHeader().setSectionResizeMode(col, QHeaderView.ResizeToContents)
        cards_lay.addWidget(self._table, 1)

        add_row = QHBoxLayout()
        self._pile_picker = QComboBox()
        for pile in deck_editor.EDITABLE_PILES:
            self._pile_picker.addItem(deck_editor._PILE_LABELS[pile], pile)
        self._card_input = QLineEdit()
        self._card_input.setPlaceholderText("Card name or Arena grpId")
        self._add_card_btn = QPushButton("Add")
        self._add_card_btn.clicked.connect(self._add_card)
        add_row.addWidget(self._pile_picker)
        add_row.addWidget(self._card_input, 1)
        add_row.addWidget(self._add_card_btn)
        cards_lay.addLayout(add_row)

        edit_row = QHBoxLayout()
        self._minus_btn = QPushButton("-1")
        self._minus_btn.clicked.connect(lambda: self._adjust_selected(-1))
        self._plus_btn = QPushButton("+1")
        self._plus_btn.clicked.connect(lambda: self._adjust_selected(1))
        self._remove_btn = QPushButton("Remove row")
        self._remove_btn.clicked.connect(self._remove_selected)
        edit_row.addWidget(self._minus_btn)
        edit_row.addWidget(self._plus_btn)
        edit_row.addWidget(self._remove_btn)
        edit_row.addStretch(1)
        cards_lay.addLayout(edit_row)

        self.tabs.addTab(cards_tab, "Cards && Legality")

        # ---- Tab 2: How to Pilot -------------------------------------------
        pilot_tab = QWidget()
        pilot_lay = QVBoxLayout(pilot_tab)
        pilot_lay.setContentsMargins(8, 8, 8, 8)
        pilot_lay.setSpacing(6)

        pilot_actions = QHBoxLayout()
        self.strategy_btn = QPushButton("Build Strategy")
        self.strategy_btn.clicked.connect(self.strategyRequested.emit)
        self.rebuild_btn = QPushButton("Rebuild Strategy")
        self.rebuild_btn.clicked.connect(self.rebuildRequested.emit)
        self.card_study_btn = QPushButton("Open Card Study")
        self.card_study_btn.clicked.connect(self.cardStudyRequested.emit)
        for btn in (self.strategy_btn, self.rebuild_btn, self.card_study_btn):
            btn.setEnabled(False)
            pilot_actions.addWidget(btn)
        pilot_actions.addStretch(1)
        pilot_lay.addLayout(pilot_actions)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        self.playbook_detail = QLabel(theme.span("Select a deck.", "muted"))
        self.playbook_detail.setWordWrap(True)
        self.playbook_detail.setTextFormat(Qt.RichText)
        self.playbook_detail.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.playbook_detail.setProperty("card", True)
        self.playbook_detail.setContentsMargins(8, 6, 8, 6)
        self.playbook_detail.setAlignment(Qt.AlignTop | Qt.AlignLeft)
        scroll.setWidget(self.playbook_detail)
        pilot_lay.addWidget(scroll, 1)

        self.tabs.addTab(pilot_tab, "How to Pilot")

    # ------------------------------------------------------------------
    def clear(self) -> None:
        self._has_deck = False
        self._deck = {}
        self._counts = {pile: {} for pile in deck_editor.EDITABLE_PILES}
        self._tune_changes = []
        self._pending_changes_summary = []
        self._summary.setText(theme.span("Select a deck to inspect and modify.", "muted"))
        self._winrate_label.setText("")
        self._form_label.setText("")
        self._progression_label.setText("")
        self._legality_label.hide()
        self._tune_diagnosis.hide()
        self._tune_list.clear()
        self._tune_list.hide()
        self._apply_tune_btn.hide()
        self._status.setText("")
        self._table.setRowCount(0)
        for btn in (
            self._tune_btn,
            self.save_btn,
            self._craft_btn,
            self._add_card_btn,
            self._minus_btn,
            self._plus_btn,
            self._remove_btn,
            self.strategy_btn,
            self.rebuild_btn,
            self.card_study_btn,
        ):
            btn.setEnabled(False)

    def set_collection(
        self,
        collection: dict[int, int] | None,
        wildcards: dict[str, int] | None,
    ) -> None:
        self._collection = {int(k): int(v) for k, v in (collection or {}).items()}
        self._wildcards = {str(k): int(v) for k, v in (wildcards or {}).items()}
        if self._has_deck:
            self._reload()

    def set_playbook_html(self, html_text: str) -> None:
        self.playbook_detail.setText(html_text or theme.span("Select a deck.", "muted"))

    def set_strategy_actions(
        self,
        *,
        can_build: bool,
        can_rebuild: bool,
        can_study: bool,
    ) -> None:
        self.strategy_btn.setEnabled(bool(can_build))
        self.rebuild_btn.setEnabled(bool(can_rebuild))
        self.card_study_btn.setEnabled(bool(can_study))

    def load_deck(
        self,
        deck: dict[str, Any] | None,
        *,
        collection: dict[int, int] | None = None,
        wildcards: dict[str, int] | None = None,
        format_name: str = "",
        auto_tune: bool = False,
        match_records: list[Any] | None = None,
    ) -> None:
        if deck is None:
            self.clear()
            return

        if collection is not None:
            self._collection = {int(k): int(v) for k, v in collection.items()}
        if wildcards is not None:
            self._wildcards = {str(k): int(v) for k, v in wildcards.items()}

        prev_id = str(self._deck.get("deck_id") or "")
        next_id = str(deck.get("deck_id") or "")
        same_deck = bool(prev_id and next_id and prev_id == next_id and self._has_deck)

        self._deck = dict(deck)
        self._has_deck = True
        self._target_format = str(format_name or self._deck.get("format") or "")
        base = deck_editor.pile_counts(self._deck)
        self._counts = {pile: dict(base.get(pile) or {}) for pile in deck_editor.EDITABLE_PILES}

        if not same_deck or format_name:
            self._select_initial_format(self._target_format)
        if not same_deck:
            self._tune_changes = []
            self._pending_changes_summary = []
            self._tune_list.blockSignals(True)
            self._tune_list.clear()
            self._tune_list.blockSignals(False)
            self._tune_list.hide()
            self._apply_tune_btn.hide()
            self._tune_diagnosis.hide()
            self._status.setText("")

        self._connect_signals()
        if self.isHidden():
            self.show()

        has_cards = bool(self._counts.get("main"))
        for btn in (
            self._tune_btn,
            self.save_btn,
            self._add_card_btn,
            self._minus_btn,
            self._plus_btn,
            self._remove_btn,
        ):
            btn.setEnabled(has_cards)

        self._update_lineage_header(match_records=match_records)
        self._reload()

        if auto_tune and has_cards:
            self.tabs.setCurrentIndex(0)
            self.request_coach_tune()

    def _update_lineage_header(self, *, match_records: list[Any] | None = None) -> None:
        wr_text, wr_tone = _format_winrate_text(self._deck)
        self._winrate_label.setText(theme.span(wr_text, wr_tone, weight=600))

        did = str(self._deck.get("deck_id") or "")
        cur_ident = str(self._deck.get("identity") or "")
        records = (
            list(match_records) if match_records is not None else list(self._deck.get("match_records") or [])
        )
        prog = revision_win_rate_progression(
            did,
            cur_ident,
            records,
            path=self._deck.get("lineage_path"),
            deck_name=str(self._deck.get("name") or ""),
        )
        self._form_label.setText(_format_form_pills_html(prog.get("recent_form") or []))
        summary_text = str(prog.get("summary_text") or "").strip()
        if summary_text:
            self._progression_label.setText(theme.span(summary_text, "accent", size="caption", weight=600))
            self._progression_label.show()
        else:
            self._progression_label.setText(
                theme.span("No tuning revisions recorded yet.", "muted", size="caption")
            )

    def _select_initial_format(self, format_name: str) -> None:
        key = canonical_format(format_name)
        idx = self._format_picker.findData(key) if key else 0
        if idx < 0:
            idx = 0
        self._format_picker.blockSignals(True)
        self._format_picker.setCurrentIndex(idx)
        self._format_picker.blockSignals(False)

    def _active_format_name(self) -> str:
        chosen = str(self._format_picker.currentData() or "")
        return chosen or str(self._target_format or self._deck.get("format") or "")

    def _on_format_changed(self) -> None:
        self._target_format = self._active_format_name()
        if self._has_deck:
            self._reload()

    # -- Coach tuning --------------------------------------------------------
    def request_coach_tune(self) -> None:
        """Ask the backend Coach to review this deck and propose concrete edits."""
        if not self._has_deck:
            return
        requester = getattr(self._session, "request_deck_tune", None)
        deck_snapshot = {
            "deck_id": str(self._deck.get("deck_id") or ""),
            "name": str(self._deck.get("name") or ""),
            "format": self._active_format_name(),
            "strategy": self._deck.get("strategy"),
            **self.current_piles(),
        }
        if not callable(requester):
            from arenamcp.deck_tuner import tune_deck

            db = deck_editor._database()
            res = tune_deck(
                deck_snapshot,
                format_name=self._active_format_name(),
                goal=self._tune_goal_input.text().strip(),
                owned_only=self._tune_owned_only.isChecked(),
                card_db=db if db else None,
                collection=self._collection or None,
                wildcards=self._wildcards or None,
                llm_backend=None,
            )
            self.on_deck_tune(res)
            return

        self._tune_btn.setEnabled(False)
        self._tune_diagnosis.setText(
            theme.span("Coach is reviewing legality, curve, and recent losses…", "accent")
        )
        self._tune_diagnosis.show()
        requester(
            str(self._deck.get("deck_id") or ""),
            deck=deck_snapshot,
            format_name=self._active_format_name(),
            goal=self._tune_goal_input.text().strip(),
            owned_only=self._tune_owned_only.isChecked(),
            collection=self._collection or None,
            wildcards=self._wildcards or None,
        )

    def on_deck_tune(self, payload: dict[str, Any]) -> None:
        """Render Coach's diagnosis and checkable modification proposals."""
        target_id = str(payload.get("deck_id") or "")
        my_id = str(self._deck.get("deck_id") or "")
        if target_id and my_id and target_id != my_id:
            return
        self._tune_btn.setEnabled(True)
        if payload.get("ok") is not True:
            err = str(payload.get("error") or "Deck tune unavailable.")
            self._tune_diagnosis.setText(theme.span(err, "warn"))
            self._tune_diagnosis.show()
            return

        diagnosis = str(payload.get("diagnosis") or "").strip()
        warning = str(payload.get("warning") or "").strip()
        text_html = theme.span(diagnosis)
        if warning:
            text_html += "<br>" + theme.span(warning, "muted", size="caption")
        self._tune_diagnosis.setText(text_html)
        self._tune_diagnosis.show()

        changes = [c for c in (payload.get("changes") or []) if isinstance(c, dict)]
        self._tune_changes = changes
        self._tune_list.blockSignals(True)
        self._tune_list.clear()
        cmd_swap_checked = False
        for idx, change in enumerate(changes):
            kind = str(change.get("kind") or "")
            headline = _describe_tune_change(change)
            tag = _change_cost_tag(change)
            reason = str(change.get("reason") or "").strip()
            text = f"{tag} {headline} — {reason}" if reason else f"{tag} {headline}"

            item = QListWidgetItem(text)
            item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
            want_checked = bool(change.get("default_checked", True))
            if kind == "swap_commander":
                if cmd_swap_checked:
                    want_checked = False
                elif want_checked:
                    cmd_swap_checked = True
            item.setCheckState(Qt.Checked if want_checked else Qt.Unchecked)
            item.setData(Qt.UserRole, idx)
            self._tune_list.addItem(item)
        self._tune_list.blockSignals(False)

        has_changes = bool(changes)
        self._tune_list.setVisible(has_changes)
        self._apply_tune_btn.setEnabled(has_changes)
        self._apply_tune_btn.setVisible(has_changes)

    def _on_tune_item_changed(self, changed_item: QListWidgetItem) -> None:
        """Keep mutually exclusive swap_commander options from being checked together."""
        if changed_item.checkState() != Qt.Checked:
            return
        idx = changed_item.data(Qt.UserRole)
        if not isinstance(idx, int) or not (0 <= idx < len(self._tune_changes)):
            return
        if str(self._tune_changes[idx].get("kind") or "") != "swap_commander":
            return
        self._tune_list.blockSignals(True)
        for row in range(self._tune_list.count()):
            other = self._tune_list.item(row)
            if other is None or other is changed_item:
                continue
            oidx = other.data(Qt.UserRole)
            if (
                isinstance(oidx, int)
                and 0 <= oidx < len(self._tune_changes)
                and str(self._tune_changes[oidx].get("kind") or "") == "swap_commander"
            ):
                other.setCheckState(Qt.Unchecked)
        self._tune_list.blockSignals(False)

    def _apply_checked_tune_changes(self) -> None:
        """Apply checked Coach proposals directly onto this deck's piles in place."""
        if not self._counts.get("main"):
            self._status.setText(
                theme.span(
                    "Cannot apply changes because this deck's main list is empty; refresh decks at Arena's home screen first.",
                    "warn",
                )
            )
            return
        selected: list[dict[str, Any]] = []
        applied_items: list[QListWidgetItem] = []
        for row in range(self._tune_list.count()):
            item = self._tune_list.item(row)
            if item is not None and item.checkState() == Qt.Checked and bool(item.flags() & Qt.ItemIsEnabled):
                idx = int(item.data(Qt.UserRole))
                if 0 <= idx < len(self._tune_changes):
                    selected.append(self._tune_changes[idx])
                    applied_items.append(item)
        if not selected:
            self._status.setText(theme.span("Check at least one Coach suggestion to apply.", "warn"))
            return
        self._counts = apply_tune_changes(self._counts, selected)
        for ch in selected:
            self._pending_changes_summary.append(_describe_tune_change(ch))
        self._tune_list.blockSignals(True)
        for item in applied_items:
            item.setCheckState(Qt.Unchecked)
            item.setFlags(item.flags() & ~Qt.ItemIsEnabled)
            if not item.text().startswith("[Applied] "):
                item.setText("[Applied] " + item.text())
        self._tune_list.blockSignals(False)
        any_remaining = any(
            bool(self._tune_list.item(r).flags() & Qt.ItemIsEnabled) for r in range(self._tune_list.count())
        )
        self._apply_tune_btn.setEnabled(any_remaining)
        self._reload()
        self._status.setText(
            theme.span(
                f"Applied {len(selected)} change(s) locally — click Apply Changes to Arena (In Place) to update Arena.",
                "good",
            )
        )

    # -- state ---------------------------------------------------------------
    def current_piles(self) -> dict[str, list[dict[str, int]]]:
        """The edited deck as a bridge-shaped piles payload."""
        piles: dict[str, list[dict[str, int]]] = {}
        for pile in deck_editor.PILES:
            counts = (
                self._counts[pile]
                if pile in deck_editor.EDITABLE_PILES
                else {int(c["grp_id"]): int(c["count"]) for c in (self._deck.get(pile) or [])}
            )
            piles[pile] = [
                {"grp_id": grp_id, "count": count} for grp_id, count in sorted(counts.items()) if count > 0
            ]
        return piles

    def _shortfall(self) -> dict[int, int]:
        return deck_editor.deficit(self.current_piles(), self._collection)

    def _reload(self) -> None:
        if not self._has_deck:
            return
        piles_now = self.current_piles()
        db = deck_editor._database()
        fmt = self._active_format_name()
        legality_report = None
        issue_by_card_pile: dict[tuple[str, str], str] = {}
        issue_by_gid: dict[int, str] = {}
        if fmt or piles_now.get("command_zone"):
            legality_report = check_deck_legality(
                {"format": fmt, **piles_now},
                format_name=fmt,
                card_db=db if db else None,
            )
            for issue in legality_report.issues:
                tag = _issue_tag_for_card(issue.code)
                if issue.card_name:
                    issue_by_card_pile[(issue.pile or "", normalize_card_name(issue.card_name))] = tag
                    issue_by_card_pile[("", normalize_card_name(issue.card_name))] = tag
                if issue.grp_id:
                    issue_by_gid[int(issue.grp_id)] = tag

        has_collection = bool(self._collection)
        rows: list[tuple[str, int]] = []
        for pile in deck_editor._DISPLAY_PILE_ORDER:
            rows.extend((pile, grp_id) for grp_id in sorted(self._counts[pile]))
        shortfall = self._shortfall() if has_collection else {}
        self._table.setRowCount(len(rows))
        for row_index, (pile, grp_id) in enumerate(rows):
            count = self._counts[pile].get(grp_id, 0)
            owned = int(self._collection.get(grp_id, 0)) if has_collection else 0
            cname = deck_editor.card_name(grp_id)
            norm = normalize_card_name(cname)
            card_issue = (
                issue_by_card_pile.get((pile, norm))
                or issue_by_gid.get(grp_id)
                or issue_by_card_pile.get(("", norm))
            )
            if card_issue:
                leg_text, leg_tone = card_issue, "bad"
            elif legality_report is not None:
                leg_text, leg_tone = "OK", "good"
            else:
                leg_text, leg_tone = "—", "muted"

            owned_text = str(owned) if has_collection else "—"
            cells = [cname, deck_editor._PILE_LABELS[pile], str(count), owned_text, leg_text]
            for column, text in enumerate(cells):
                item = QTableWidgetItem(text)
                item.setFlags(item.flags() & ~Qt.ItemIsEditable)
                if has_collection and column == 2 and count > owned:
                    item.setForeground(theme.qcolor("warn"))
                elif column == 3 and (not has_collection or owned == 0):
                    item.setForeground(theme.qcolor("muted"))
                elif column == 4:
                    item.setForeground(theme.qcolor(leg_tone))
                if column == 0:
                    item.setToolTip(f"grpId {grp_id}")
                self._table.setItem(row_index, column, item)
            self._table.item(row_index, 0).setData(Qt.UserRole, (pile, grp_id))

        total = sum(card["count"] for pile in piles_now.values() for card in pile)
        missing_total = sum(shortfall.values()) if has_collection else 0
        header = f"{self._deck.get('name', '')} · {fmt or self._deck.get('format', '')} · {total} cards"
        if not has_collection:
            header += " · collection not loaded (read at Arena home screen)"
            self._craft_btn.setEnabled(False)
            self._craft_btn.setText("Craft Missing…")
        elif missing_total:
            cost = deck_editor.wildcard_cost(deck_editor.craft_plan(shortfall), self._wildcards)
            header += f" · {missing_total} missing from collection"
            if cost["affordable"]:
                header += " · affordable with current wildcards"
                self._craft_btn.setEnabled(True)
            else:
                header += " · not enough wildcards"
                self._craft_btn.setEnabled(False)
            self._craft_btn.setText(f"Craft Missing ({missing_total})…")
        else:
            self._craft_btn.setEnabled(False)
            self._craft_btn.setText("Craft Missing…")
        self._summary.setText(theme.span(header, None, weight=600))

        if legality_report is not None:
            if legality_report.legal:
                self._legality_label.setText(
                    theme.span(f"Legal in {legality_report.format_label}", "good", weight=600)
                )
            else:
                self._legality_label.setText(
                    theme.span(
                        f"Illegal in {legality_report.format_label}: "
                        + " · ".join(legality_report.summary_lines()[:3]),
                        "bad",
                        weight=600,
                    )
                )
            self._legality_label.show()
        else:
            self._legality_label.hide()

    # -- edits ---------------------------------------------------------------
    def _selected_row(self) -> tuple[str, int] | None:
        row = self._table.currentRow()
        if row < 0:
            return None
        item = self._table.item(row, 0)
        data = item.data(Qt.UserRole) if item else None
        return (str(data[0]), int(data[1])) if data else None

    def _add_card(self) -> None:
        text = self._card_input.text().strip()
        if not text:
            return
        grp_id = self._resolve_card(text)
        if grp_id is None:
            self._status.setText(theme.span(f"Could not resolve a card from “{text}”.", "warn"))
            return
        pile = str(self._pile_picker.currentData() or "main")
        counts = self._counts[pile]
        counts[grp_id] = counts.get(grp_id, 0) + 1
        self._pending_changes_summary.append(f"+1 {deck_editor.card_name(grp_id)}")
        self._card_input.clear()
        self._reload()

    def _resolve_card(self, text: str) -> int | None:
        if text.isdigit():
            return int(text)
        db = deck_editor._database()
        if not db:
            return None
        finder = getattr(db, "get_card_by_name", None)
        info = finder(text) if callable(finder) else None
        grp_id = int(getattr(info, "arena_id", 0) or 0)
        return grp_id or None

    def _adjust_selected(self, delta: int) -> None:
        selected = self._selected_row()
        if selected is None:
            return
        pile, grp_id = selected
        counts = self._counts[pile]
        counts[grp_id] = max(0, counts.get(grp_id, 0) + delta)
        if counts[grp_id] == 0:
            del counts[grp_id]
        sign = "+" if delta > 0 else ""
        self._pending_changes_summary.append(f"{sign}{delta} {deck_editor.card_name(grp_id)}")
        self._reload()

    def _remove_selected(self) -> None:
        selected = self._selected_row()
        if selected is None:
            return
        removed = self._counts[selected[0]].pop(selected[1], 0)
        if removed:
            self._pending_changes_summary.append(f"-{removed} {deck_editor.card_name(selected[1])}")
        self._reload()

    # -- save and craft ------------------------------------------------------
    def _save(self) -> None:
        piles = self.current_piles()
        if not piles["main"]:
            self._status.setText(theme.span("The main pile is empty; Arena would reject the deck.", "warn"))
            return
        deck_id = str(self._deck.get("deck_id") or "")
        if not deck_id:
            self._status.setText(
                theme.span("This deck has no bridge identity; open it in Arena once first.", "warn")
            )
            return
        if self._session is None:
            return
        self.save_btn.setEnabled(False)
        self._status.setText(theme.span("Saving in place through the bridge…", "muted"))
        summary = "; ".join(self._pending_changes_summary[:8])
        fn = self._session.request_update_deck
        try:
            params = inspect.signature(fn).parameters
        except (TypeError, ValueError):
            params = {}
        if "changes_summary" in params:
            fn(deck_id, piles, changes_summary=summary)
        else:
            fn(deck_id, piles)

    def on_deck_op(self, payload: dict[str, Any]) -> None:
        """Feedback from the bridge for the last save/craft (session.deckOpResult)."""
        submitted = str(payload.get("submitted_type") or "")
        if submitted in ("DeckCreate", "SyncedDeckImport"):
            return
        target_id = str(payload.get("deck_id") or "")
        my_id = str(self._deck.get("deck_id") or "")
        if submitted == "DeckUpdate" and target_id and my_id and target_id != my_id:
            return
        ok = payload.get("ok") is True
        verb = "Craft" if submitted == "WildcardRedeem" else "Save"
        text = (
            f"{verb} accepted by Arena."
            if ok
            else f"{verb} failed: {payload.get('error') or 'unknown error'}"
        )
        self._status.setText(theme.span(text, "good" if ok else "bad"))
        self.save_btn.setEnabled(True)
        if submitted == "WildcardRedeem":
            if not ok:
                self._reload()
            return
        if ok:
            self._pending_changes_summary.clear()
            for pile in deck_editor.EDITABLE_PILES:
                self._deck[pile] = list(self.current_piles()[pile])

    def _confirm_craft(self) -> None:
        """Ask before spending a single wildcard; never craft without this confirmation."""
        shortfall = self._shortfall()
        plan = deck_editor.craft_plan(shortfall)
        if not plan or self._session is None:
            return
        cost = deck_editor.wildcard_cost(plan, self._wildcards)
        lines = [
            f"{row['count']}× {deck_editor.card_name(row['grp_id'])} ({row['rarity'] or 'rarity?'})"
            for row in plan
        ]
        spend = ", ".join(f"{count} {rarity}" for rarity, count in sorted(cost["spend"].items()))
        balance = ", ".join(
            f"{cost['balance'][rarity]} {rarity}" for rarity in ("common", "uncommon", "rare", "mythic")
        )
        detail = "\n".join(lines) + f"\n\nSpends: {spend}\nBalance now: {balance}"
        answer = QMessageBox.question(
            self,
            "Spend wildcards?",
            theme.span(f"Craft {sum(int(r['count']) for r in plan)} card(s) with wildcards?", weight=600),
            detailedText=detail,
            defaultButton=QMessageBox.No,
        )
        if answer != QMessageBox.Yes:
            self._status.setText(theme.span("Craft cancelled — no wildcards spent.", "muted"))
            return
        cards = [{"grp_id": row["grp_id"], "count": row["count"]} for row in plan]
        self._craft_btn.setEnabled(False)
        self._status.setText(theme.span("Redeeming wildcards…", "muted"))
        self._session.request_craft(cards)


__all__ = ["DeckDetailWorkspace"]
