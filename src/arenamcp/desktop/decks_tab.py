"""Decks hub page: My Decks (with embedded 3-tab DeckDetailWorkspace) & Build a Deck Studio."""

from __future__ import annotations

import os
import re
import threading
from typing import Any

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QScrollArea,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from arenamcp.deck_legality import (
    banlist_alerts_for_decks,
    refresh_banlists_async,
    summarize_deck_health,
)
from arenamcp.deck_lineage import revision_win_rate_progression
from arenamcp.deck_strategy import clean_deck_prose

from . import deck_editor, theme
from .build_deck_studio import BuildDeckStudio, ensure_named_arena_export
from .deck_detail_workspace import DeckDetailWorkspace, _load_match_records
from .deck_editor import NewDeckDialog

_COLUMNS = ["Deck", "Format", "Cards", "Strategy", "Last played", "Win rate", "Legality & Health"]


def _fmt_win_rate(deck: dict[str, Any], *, recent_form: list[str] | None = None) -> tuple[str, str]:
    """(label, tone) for the Win rate column and macOS deck row."""
    wins = int(deck.get("wins") or 0)
    losses = int(deck.get("losses") or 0)
    total = wins + losses
    is_pick = bool(deck.get("is_winning_pick"))
    form_str = "".join(str(c or "").strip().upper() for c in (recent_form or [])[-5:])
    form_suffix = f" · {form_str}" if form_str else ""
    if total > 0:
        pct = round(100 * wins / total)
        text = f"{pct}% ({wins}W-{losses}L){form_suffix}"
        if is_pick:
            return (f"★ {text}", "good")
        return (text, "good" if wins >= losses else "warn")
    if is_pick:
        return (f"★ Best pick{form_suffix}", "accent")
    if form_str:
        return (form_str, "muted")
    return ("—", "muted")


_STAGE_TEXT = {
    "cache": "Loaded",
    "discovery": "Thinking: engines and game-changers…",
    "compile": "Writing the playbook…",
    "done": "Ready",
}


_NO_COMMANDER_RE = re.compile(
    r"\s*\([^)]*\bno designated commander\b[^)]*\)",
    re.IGNORECASE,
)


def _clean_archetype(text: str) -> str:
    """Strip '(no designated commander)' and Arena grp_id boilerplate from deck archetypes."""
    cleaned = _NO_COMMANDER_RE.sub("", str(text or "")).strip()
    cleaned = clean_deck_prose(cleaned)
    return cleaned or str(text or "").strip()


def _is_starter_precon(deck: dict[str, Any]) -> bool:
    """True for Arena's built-in '?=?Loc/...' starter/precon localization keys with no play history."""
    name = str(deck.get("name") or "").strip()
    if not name.startswith("?=?Loc/"):
        return False
    if deck.get("is_winning_pick"):
        return False
    return int(deck.get("wins") or 0) + int(deck.get("losses") or 0) == 0


def _status_text(strategy: dict[str, Any]) -> tuple[str, str]:
    """(label, tone) for the Strategy column."""
    status = str(strategy.get("status") or "unknown")
    if status == "ready":
        arch = _clean_archetype(str(strategy.get("archetype") or "Ready"))
        return ((arch or "Ready")[:48], "good")
    if status == "building":
        return (_STAGE_TEXT.get(str(strategy.get("stage") or ""), "Building…"), "accent")
    if status == "incomplete":
        return ("Card list unknown", "muted")
    if status == "error":
        return (f"Failed: {strategy.get('error', '')}"[:60], "bad")
    if status == "none":
        return ("No strategy yet", "warn")
    return ("", "muted")


def _fmt_when(value: str) -> str:
    text = str(value or "").strip('"')
    if not text or text.startswith("0001-01-01"):
        return ""
    return text[:16].replace("T", " ")


def _section(title: str, body: str) -> str:
    return theme.block(theme.span(title, "muted", size="caption", weight=700), gap=2) + theme.block(
        body, gap=8
    )


def report_html(report: dict[str, Any], name: str = "") -> str:
    """The playbook as rich text: how the deck pops off, then the engines and rules."""
    parts = []
    if name:
        parts.append(theme.block(theme.span(name, None, size="title", weight=700), gap=2))
    if report.get("archetype"):
        parts.append(
            theme.block(theme.span(_clean_archetype(report["archetype"]), "accent", weight=600), gap=8)
        )
    if report.get("summary"):
        parts.append(_section("IN SHORT", theme.span(clean_deck_prose(report["summary"]))))
    if report.get("primary_plan"):
        parts.append(_section("HOW IT POPS OFF", theme.span(clean_deck_prose(report["primary_plan"]))))
    if report.get("backup_plan"):
        parts.append(_section("WHEN THAT IS DISRUPTED", theme.span(clean_deck_prose(report["backup_plan"]))))
    mechanisms = report.get("mechanisms") or []
    if mechanisms:
        items = []
        for m in mechanisms:
            cards = ", ".join(m.get("cards") or [])
            line = theme.span(clean_deck_prose(m.get("effect", "")))
            if cards:
                line += "<br>" + theme.span("Cards: " + cards, "muted", size="caption")
            if m.get("requires"):
                reqs = [clean_deck_prose(r) for r in m["requires"]]
                line += "<br>" + theme.span("Needs: " + "; ".join(reqs), "muted", size="caption")
            if m.get("avoid"):
                avoids = [clean_deck_prose(a) for a in m["avoid"]]
                line += "<br>" + theme.span("Avoid: " + "; ".join(avoids), "warn", size="caption")
            items.append(f"<li>{line}</li>")
        parts.append(_section("ENGINES AND COMBOS", "<ul>" + "".join(items) + "</ul>"))
    key_cards = report.get("key_cards") or []
    if key_cards:
        rows = "".join(
            f"<li>{theme.span(c.get('name', ''), None, weight=600)}: {theme.span(clean_deck_prose(c.get('role', '')))}</li>"
            for c in key_cards
        )
        parts.append(_section("KEY CARDS", "<ul>" + rows + "</ul>"))
    if coverage := report.get("study_coverage"):
        counts = (
            f"{coverage['legacy_nonland_roles']} of {coverage['nonland_cards']} known nonland prints have playbook roles. "
            f"{coverage['structured_cards']} have structured play, hold and avoid rules. "
            f"{coverage['synergies']} structured synergies and {coverage['combos']} combos. "
            f"{coverage['reviewed_prints']} of {coverage['catalog_prints']} prints have reviewed relationship records."
        )
        if coverage["reviewed_links"]:
            counts += (
                f" Of {coverage['reviewed_links']} reviewed in-deck links, "
                f"{coverage['links_in_entries']} appear in interactions and {coverage['minor_links']} are marked minor."
            )
        if coverage["unresolved_types"]:
            counts += f" {coverage['unresolved_types']} prints have unresolved types."
        if coverage.get("withheld"):
            counts += " The saved study could not be verified against the current Arena prints."
        parts.append(_section("STUDY COVERAGE", theme.span(counts)))
    phases = report.get("phases") or {}
    if phases:
        rows = "".join(
            f"<li>{theme.span(label, None, weight=600)}: {theme.span(clean_deck_prose(phases.get(key, '')))}</li>"
            for key, label in (("early", "Early"), ("mid", "Mid"), ("late", "Late"), ("recovery", "Recovery"))
            if phases.get(key)
        )
        parts.append(_section("GAME PLAN BY PHASE", "<ul>" + rows + "</ul>"))
    commanders = report.get("commanders") or []
    if commanders:
        rows = "".join(
            f"<li>{theme.span(c.get('name', ''), None, weight=600)}: {theme.span(clean_deck_prose(c.get('deployment', '')))}"
            + (
                f"<br>{theme.span('Keep or recast: ' + clean_deck_prose(c.get('preserve_or_reuse', '')), 'muted', size='caption')}"
                if c.get("preserve_or_reuse")
                else ""
            )
            + "</li>"
            for c in commanders
        )
        parts.append(_section("COMMANDER", "<ul>" + rows + "</ul>"))
    rules = report.get("decision_rules") or []
    if rules:
        rows = "".join(
            f"<li>{theme.span(', '.join(r.get('decisions') or []) + ': ', 'muted', size='caption')}"
            f"{theme.span(clean_deck_prose(r.get('prefer', '')))}"
            + (
                f"<br>{theme.span('When: ' + clean_deck_prose(r.get('when', '')), 'muted', size='caption')}"
                if r.get("when")
                else ""
            )
            + (
                f"<br>{theme.span('Unless: ' + clean_deck_prose(r.get('unless', '')), 'muted', size='caption')}"
                if r.get("unless")
                else ""
            )
            + "</li>"
            for r in rules
        )
        parts.append(_section("WHEN TO BREAK THE USUAL RULES", "<ul>" + rows + "</ul>"))
    return "".join(parts) or theme.span("No strategy yet.", "muted")


class DecksTab(QWidget):
    """2-tab Decks hub: My Decks (list + embedded 3-tab DeckDetailWorkspace) & Build a Deck."""

    _pendingWebDecksLoaded = Signal(list)
    _matchHistoryLoaded = Signal(list)

    def __init__(self, session: Any = None, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._session = session
        self._all_decks: list[dict[str, Any]] = []
        self._last_note: str = ""
        self._show_starter_decks: bool = False
        self._decks: list[dict[str, Any]] = []
        self._reports: dict[str, dict[str, Any]] = {}
        self._names: dict[str, str] = {}
        self._collection: dict[int, int] = {}
        self._wildcards: dict[str, int] = {}
        self._editor: DeckDetailWorkspace | None = None
        self._pending_editor_request: dict[str, Any] | None = None
        self._card_study = None
        self._banlist_alerts: list[dict[str, Any]] = []
        self._pending_web_decks: list[dict[str, Any]] = []
        self._match_records_cache: list[Any] = []
        self._session_connected = False
        self._pendingWebDecksLoaded.connect(self.set_pending_web_decks)
        self._matchHistoryLoaded.connect(self._on_match_history_loaded)
        self._build_ui()
        if session is not None:
            session.deckListChanged.connect(self.set_decks)
            session.deckAnalysisChanged.connect(self.on_analysis)
            session.collectionChanged.connect(self.on_collection)
            session.deckOpResult.connect(self.on_deck_op)
            self._session_connected = True
        if not os.environ.get("PYTEST_CURRENT_TEST"):
            try:
                refresh_banlists_async()
            except Exception:
                pass

    def _disconnect_signals(self) -> None:
        if hasattr(self, "_detail_workspace") and hasattr(self._detail_workspace, "_disconnect_signals"):
            self._detail_workspace._disconnect_signals()
        if hasattr(self, "build_studio") and hasattr(self.build_studio, "_disconnect_signals"):
            self.build_studio._disconnect_signals()
        if self._session is not None and getattr(self, "_session_connected", False):
            for sig_name, slot in (
                ("deckListChanged", self.set_decks),
                ("deckAnalysisChanged", self.on_analysis),
                ("collectionChanged", self.on_collection),
                ("deckOpResult", self.on_deck_op),
            ):
                sig = getattr(self._session, sig_name, None)
                if sig is not None and hasattr(sig, "disconnect"):
                    try:
                        sig.disconnect(slot)
                    except (RuntimeError, TypeError):
                        pass
            self._session_connected = False

    def closeEvent(self, event: Any) -> None:
        self._disconnect_signals()
        super().closeEvent(event)

    # ------------------------------------------------------------------
    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(2, 0, 2, 8)
        root.setSpacing(6)

        self.hub_tabs = QTabWidget()
        root.addWidget(self.hub_tabs, 1)

        # ==== Tab 0: My Decks ===============================================
        my_decks_page = QWidget()
        lay = QVBoxLayout(my_decks_page)
        lay.setContentsMargins(4, 6, 4, 4)
        lay.setSpacing(6)

        header = QHBoxLayout()
        self._summary = QLabel(
            "Refresh to list your decks. Arena must be running; the bridge reads every deck, "
            "Player.log only the ones you have opened or played."
        )
        self._summary.setWordWrap(True)
        self._summary.setProperty("role", "muted")
        header.addWidget(self._summary, 1)
        self.refresh_btn = QPushButton("Refresh decks")
        self.refresh_btn.setToolTip("Read the deck list from Arena (bridge) and Player.log")
        self.refresh_btn.clicked.connect(self.refresh)
        header.addWidget(self.refresh_btn, 0, Qt.AlignTop)
        self.collection_btn = QPushButton("Collection")
        self.collection_btn.setToolTip(
            "Read the owned cards and wildcard balances from Arena (home screen only)"
        )
        self.collection_btn.clicked.connect(self.refresh_collection)
        header.addWidget(self.collection_btn, 0, Qt.AlignTop)
        self.starter_toggle_btn = QPushButton("Show starter decks")
        self.starter_toggle_btn.setCheckable(True)
        self.starter_toggle_btn.setChecked(False)
        self.starter_toggle_btn.setVisible(False)
        self.starter_toggle_btn.setToolTip("Show or hide Arena's built-in starter/precon decks")
        self.starter_toggle_btn.clicked.connect(self._toggle_starter_decks)
        header.addWidget(self.starter_toggle_btn, 0, Qt.AlignTop)
        lay.addLayout(header)

        builder_row = QHBoxLayout()
        self.builder_btn = QPushButton("Build a stronger deck")
        self.builder_btn.setToolTip("Open the Build a Deck studio using owned cards or your wildcard balance")
        self.builder_btn.clicked.connect(self.open_builder)
        builder_row.addWidget(self.builder_btn, 1)
        self.web_builder_btn = QPushButton("Web Deck Builder ↗")
        self.web_builder_btn.setToolTip(
            "Plan decks against your wildcards on mtgacoach.com and sync back to Arena"
        )
        self.web_builder_btn.clicked.connect(self.open_web_builder)
        builder_row.addWidget(self.web_builder_btn)
        lay.addLayout(builder_row)

        # Banlist alert banner (hidden when 0 affected decks)
        self.banlist_alert_banner = QFrame()
        self.banlist_alert_banner.setProperty("card", True)
        ban_lay = QHBoxLayout(self.banlist_alert_banner)
        ban_lay.setContentsMargins(10, 6, 10, 6)
        ban_lay.setSpacing(8)
        self.banlist_alert_label = QLabel("")
        self.banlist_alert_label.setWordWrap(True)
        self.banlist_alert_label.setTextFormat(Qt.RichText)
        ban_lay.addWidget(self.banlist_alert_label, 1)
        self.banlist_fix_btn = QPushButton("Show Modifications")
        self.banlist_fix_btn.setProperty("variant", "primary")
        self.banlist_fix_btn.clicked.connect(self._jump_to_banlist_fix)
        ban_lay.addWidget(self.banlist_fix_btn)
        self.banlist_alert_banner.hide()
        lay.addWidget(self.banlist_alert_banner)

        # Pending Web Decks strip (hidden when 0 pending decks)
        self.pending_web_frame = QFrame()
        self.pending_web_frame.setProperty("card", True)
        pend_lay = QHBoxLayout(self.pending_web_frame)
        pend_lay.setContentsMargins(10, 6, 10, 6)
        pend_lay.setSpacing(8)
        self.pending_web_label = QLabel("")
        self.pending_web_label.setWordWrap(True)
        self.pending_web_label.setTextFormat(Qt.RichText)
        pend_lay.addWidget(self.pending_web_label, 1)
        self.pending_send_btn = QPushButton("Send to Arena")
        self.pending_send_btn.setProperty("variant", "primary")
        self.pending_send_btn.clicked.connect(self._send_first_pending_web_deck)
        self.pending_copy_btn = QPushButton("Copy Export")
        self.pending_copy_btn.clicked.connect(self._copy_first_pending_web_deck)
        pend_lay.addWidget(self.pending_send_btn)
        pend_lay.addWidget(self.pending_copy_btn)
        self.pending_web_frame.hide()
        lay.addWidget(self.pending_web_frame)

        splitter = QSplitter(Qt.Vertical)
        lay.addWidget(splitter, 1)

        top_section = QWidget()
        top_lay = QVBoxLayout(top_section)
        top_lay.setContentsMargins(0, 0, 0, 0)
        top_lay.setSpacing(6)

        self._deck_buttons: dict[str, QPushButton] = {}
        self._selected_id = None
        self._table = None
        if QApplication.platformName() == "cocoa":
            # Native buttons avoid Cocoa's synthesized accessible table cells.
            self._deck_group = QButtonGroup(self)
            self._deck_group.setExclusive(True)
            scroll = QScrollArea()
            scroll.setWidgetResizable(True)
            body = QWidget()
            self._deck_rows = QVBoxLayout(body)
            self._deck_rows.setAlignment(Qt.AlignTop)
            scroll.setWidget(body)
            top_lay.addWidget(scroll, 1)
        else:
            self._table = QTableWidget(0, len(_COLUMNS))
            self._table.setHorizontalHeaderLabels(_COLUMNS)
            self._table.verticalHeader().setVisible(False)
            self._table.setEditTriggers(QTableWidget.NoEditTriggers)
            self._table.setSelectionBehavior(QTableWidget.SelectRows)
            self._table.setSelectionMode(QTableWidget.SingleSelection)
            self._table.setShowGrid(False)
            self._table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
            for column in (1, 2, 4, 5, 6):
                self._table.horizontalHeader().setSectionResizeMode(column, QHeaderView.ResizeToContents)
            self._table.itemSelectionChanged.connect(self._on_selection_changed)
            top_lay.addWidget(self._table, 1)

        actions = QHBoxLayout()
        self.edit_btn = QPushButton("Edit / modify deck")
        self.edit_btn.setToolTip(
            "Modify this deck in place (including commander), check legality, or ask Coach for swaps"
        )
        self.edit_btn.clicked.connect(self._edit_selected)
        self.tune_btn = QPushButton("Show Modifications")
        self.tune_btn.setToolTip(
            "Ask Coach to review this deck's legality, curve, and losses and propose concrete swaps"
        )
        self.tune_btn.clicked.connect(lambda: self._edit_selected(auto_tune=True))
        self.duplicate_btn = QPushButton("Duplicate…")
        self.duplicate_btn.setToolTip("Clone an existing deck under a new name, then edit the copy")
        self.duplicate_btn.clicked.connect(self._duplicate_deck)
        self.strategy_btn = QPushButton("Deck strategy")
        self.strategy_btn.setToolTip(
            "Analyze and save a playbook for future matches with this exact list and commander"
        )
        self.strategy_btn.clicked.connect(lambda: self._analyze_selected(refresh=False))
        self.card_study_btn = QPushButton("Card study")
        self.card_study_btn.clicked.connect(self._open_card_study)
        self.rebuild_btn = QPushButton("Rebuild")
        self.rebuild_btn.setToolTip(
            "Analyze again and replace the saved strategy after the new analysis succeeds"
        )
        self.rebuild_btn.clicked.connect(lambda: self._analyze_selected(refresh=True))
        self.all_btn = QPushButton("Build all missing")
        self.all_btn.setToolTip("Build a strategy for every deck that has none, one at a time")
        self.all_btn.clicked.connect(self._analyze_all)
        for button in (
            self.edit_btn,
            self.tune_btn,
            self.duplicate_btn,
            self.strategy_btn,
            self.card_study_btn,
            self.rebuild_btn,
            self.all_btn,
        ):
            button.setEnabled(False)
            actions.addWidget(button)
        actions.addStretch(1)
        top_lay.addLayout(actions)
        splitter.addWidget(top_section)

        self._detail_workspace = DeckDetailWorkspace(session=self._session, parent=self)
        self._detail_workspace.strategyRequested.connect(lambda: self._analyze_selected(refresh=False))
        self._detail_workspace.rebuildRequested.connect(lambda: self._analyze_selected(refresh=True))
        self._detail_workspace.cardStudyRequested.connect(self._open_card_study)
        self._detail = self._detail_workspace.playbook_detail
        splitter.addWidget(self._detail_workspace)
        splitter.setStretchFactor(0, 1)
        splitter.setStretchFactor(1, 1)

        self.hub_tabs.addTab(my_decks_page, "My Decks")

        # ==== Tab 1: Build a Deck Studio ====================================
        self.build_studio = BuildDeckStudio(session=self._session, parent=self)
        self.hub_tabs.addTab(self.build_studio, "Build a Deck")

    # ------------------------------------------------------------------
    def refresh(self) -> None:
        if self._session is not None:
            self._summary.setText("Reading decks…")
            self._session.request_deck_list()
        self.refresh_pending_web_decks()
        self.refresh_match_history()
        if not os.environ.get("PYTEST_CURRENT_TEST"):
            try:
                refresh_banlists_async()
            except Exception:
                pass

    def refresh_match_history(self) -> None:
        """Load MatchHistory records asynchronously off the Qt UI thread."""

        def _work() -> None:
            records = _load_match_records()
            try:
                self._matchHistoryLoaded.emit(list(records or []))
            except RuntimeError:
                pass

        threading.Thread(target=_work, name="load-deck-match-history", daemon=True).start()

    def _on_match_history_loaded(self, records: list[Any]) -> None:
        self._match_records_cache = list(records or [])
        if self._decks:
            self._render_deck_list()

    def refresh_pending_web_decks(self) -> None:
        """Fetch pending web-synced decks asynchronously without blocking the UI."""

        def _work() -> None:
            try:
                from arenamcp import cloud_sync

                pending = cloud_sync.fetch_pending_arena_decks()
            except Exception:
                pending = []
            try:
                self._pendingWebDecksLoaded.emit(list(pending or []))
            except RuntimeError:
                pass

        threading.Thread(target=_work, name="fetch-pending-web-decks", daemon=True).start()

    def set_pending_web_decks(self, decks: list[dict[str, Any]]) -> None:
        self._pending_web_decks = [d for d in (decks or []) if isinstance(d, dict)]
        if not self._pending_web_decks:
            self.pending_web_frame.hide()
            return
        first = self._pending_web_decks[0]
        name = str(first.get("name") or "Synced Web Deck")
        fmt = str(first.get("format") or "").strip()
        extra = f" (+{len(self._pending_web_decks) - 1} more)" if len(self._pending_web_decks) > 1 else ""
        fmt_part = f" ({fmt})" if fmt else ""
        self.pending_web_label.setText(
            theme.span(f"Web Deck Ready: {name}{fmt_part}{extra}", "accent", weight=600)
        )
        self.pending_web_frame.show()

    def _send_first_pending_web_deck(self) -> None:
        if not self._pending_web_decks:
            return
        deck = self._pending_web_decks[0]
        if self._session is not None and hasattr(self._session, "request_import_synced_deck"):
            self._session.request_import_synced_deck(deck)
            self._summary.setText(f"Sending '{deck.get('name', 'Deck')}' from Web Builder to Arena…")
        else:
            self._copy_first_pending_web_deck()

    def _copy_first_pending_web_deck(self) -> None:
        if not self._pending_web_decks:
            return
        from arenamcp import cloud_sync

        deck = self._pending_web_decks[0]
        raw_text = cloud_sync.build_arena_export_text(deck)
        text = ensure_named_arena_export(str(deck.get("name") or "Web Deck"), raw_text)
        if text and QApplication.instance() is not None:
            QApplication.clipboard().setText(text)
            self._summary.setText(
                f"Copied '{deck.get('name', 'Deck')}' with About / Name header to clipboard."
            )

    def open_builder(self, *, prefer_wildcard_filter: bool = False, target_format: str = "") -> None:
        self.hub_tabs.setCurrentIndex(1)
        self.build_studio.set_mode(0)
        builder = self.build_studio.collection_view
        self._builder = builder
        if prefer_wildcard_filter:
            builder.mode.setCurrentIndex(1)
        if target_format and hasattr(builder, "set_target_format"):
            builder.set_target_format(target_format)
        if self._session is not None and hasattr(self._session, "set_auto_queue"):
            self._session.set_auto_queue(False)
        if builder._collection is None and self._collection:
            builder.set_collection_cache(self._collection, self._wildcards)
            builder.browse_without_collection()
        elif builder._collection is None:
            builder.refresh()

    def open_limited_builder(self, preview_data: dict[str, Any] | None = None) -> None:
        self.hub_tabs.setCurrentIndex(1)
        self.build_studio.set_mode(2)
        if preview_data is not None:
            self.build_studio.load_limited_preview(preview_data)

    def load_limited_preview(self, preview_data: dict[str, Any]) -> None:
        self.build_studio.load_limited_preview(preview_data)

    def open_web_builder(self) -> None:
        from arenamcp import cloud_sync

        from .runtime import open_url

        def _work() -> None:
            res = cloud_sync.create_profile_login_url(section="builder")
            url = str(res.get("login_url") or "").strip()
            if not url.startswith(("https://", "http://")):
                url = cloud_sync._website_base() + "/profile#builder"
            open_url(url)

        threading.Thread(target=_work, name="open-web-builder", daemon=True).start()

    # -- collection, editing and crafting (feature #204) -----------------------
    def refresh_collection(self) -> None:
        if self._session is not None:
            self._summary.setText("Reading the collection…")
            self._session.request_collection()

    def on_collection(self, payload: dict[str, Any]) -> None:
        if payload.get("ok") is not True:
            self._summary.setText(f"Collection failed: {payload.get('error') or 'unknown error'}")
            return
        cards = payload.get("cards") or {}
        self._collection = {int(grp_id): int(count) for grp_id, count in cards.items()}
        wildcards = payload.get("wildcards") or {}
        self._wildcards = {str(k): int(v) for k, v in wildcards.items()}
        balance = ", ".join(
            f"{self._wildcards.get(r, 0)} {r[:3]}" for r in ("common", "uncommon", "rare", "mythic")
        )
        self._summary.setText(
            f"{len(self._collection)} printings owned · wildcards: {balance}"
            f" · gold {payload.get('gold', 0)} · gems {payload.get('gems', 0)}"
        )
        self._detail_workspace.set_collection(self._collection, self._wildcards)
        self.build_studio.set_collection(self._collection, self._wildcards)
        if self._editor is not None and self._editor is not self._detail_workspace:
            self._editor._collection = dict(self._collection)
            self._editor._wildcards = dict(self._wildcards)
            self._editor._reload()
        if self._decks:
            self._render_deck_list()

    def on_deck_op(self, payload: dict[str, Any]) -> None:
        """Result of an update_deck / create_deck / craft bridge command."""
        self._detail_workspace.on_deck_op(payload)
        if self._editor is not None and self._editor is not self._detail_workspace:
            self._editor.on_deck_op(payload)
        if payload.get("submitted_type") == "SyncedDeckImport":
            name = str(payload.get("name") or "Deck")
            if payload.get("ok") is True:
                mode = payload.get("mode")
                if mode in ("bridge", "bridge_in_place"):
                    missing = int(payload.get("missing_count") or 0)
                    msg = (
                        f"Updated '{name}' in place in Arena!"
                        if mode == "bridge_in_place"
                        else f"Created '{name}' in Arena!"
                    )
                    if missing > 0:
                        msg += f" ({missing} missing copies — no wildcards spent automatically.)"
                    self._summary.setText(msg)
                    self.refresh()
                else:
                    export_text = str(payload.get("export_text") or "")
                    if export_text and QApplication.instance() is not None:
                        QApplication.clipboard().setText(export_text)
                    self._summary.setText(f"Copied '{name}' to clipboard — in Arena, open Decks → Import.")
                    self.refresh_pending_web_decks()
            else:
                self._summary.setText(
                    f"Could not sync '{name}' to Arena: {payload.get('error') or 'unknown error'}"
                )
            return
        if payload.get("ok") is True and payload.get("submitted_type") in ("DeckCreate", "DeckUpdate"):
            self.refresh()
        elif payload.get("ok") is True and payload.get("submitted_type") == "WildcardRedeem":
            self.refresh_collection()

    def _open_editor_dialog(
        self,
        deck: dict[str, Any],
        *,
        format_name: str = "",
        auto_tune: bool = False,
    ) -> None:
        if self._session is None:
            return
        if not deck.get("complete") or not deck.get("main"):
            self._summary.setText("This deck's card list is unknown; open it in Arena once, then refresh.")
            return
        self.hub_tabs.setCurrentIndex(0)
        self._detail_workspace.load_deck(
            deck,
            collection=self._collection,
            wildcards=self._wildcards,
            format_name=format_name or str(deck.get("format") or ""),
            auto_tune=auto_tune,
            match_records=self._match_records_cache or None,
        )
        self._detail_workspace.tabs.setCurrentIndex(0)
        self._editor = self._detail_workspace

    def _edit_selected(self, *, auto_tune: bool = False) -> None:
        deck_id = self.selected_deck_id()
        found = self._deck_at(deck_id) if deck_id else None
        if found is None or self._session is None:
            return
        _row, deck = found
        self._open_editor_dialog(deck, auto_tune=auto_tune)

    def _find_deck_record(self, deck_id: str = "", deck_name: str = "") -> dict[str, Any] | None:
        if deck_id:
            for d in self._all_decks:
                if str(d.get("deck_id") or "") == deck_id:
                    return d
        if deck_name:
            want = deck_name.strip().casefold()
            for d in self._all_decks:
                if str(d.get("name") or "").strip().casefold() == want:
                    return d
        return None

    def open_editor_for_deck(
        self,
        *,
        deck_id: str = "",
        deck_name: str = "",
        format_name: str = "",
        auto_tune: bool = True,
    ) -> bool:
        """Load the deck into the embedded DeckDetailWorkspace (refreshing first if not loaded yet)."""
        if not self._collection and self._session is not None:
            self.refresh_collection()
        deck = self._find_deck_record(deck_id=deck_id, deck_name=deck_name)
        if deck is not None and deck.get("complete") and deck.get("main"):
            self._select_deck(str(deck["deck_id"]))
            self._open_editor_dialog(deck, format_name=format_name, auto_tune=auto_tune)
            return True
        if deck_id or deck_name:
            self._pending_editor_request = {
                "deck_id": deck_id,
                "deck_name": deck_name,
                "format_name": format_name,
                "auto_tune": auto_tune,
            }
        else:
            self._summary.setText("Select a deck below and click Show Modifications or Edit / modify deck.")
        if self._session is not None:
            self.refresh()
        return False

    def _jump_to_banlist_fix(self) -> None:
        if not self._banlist_alerts:
            return
        first = self._banlist_alerts[0]
        self.open_editor_for_deck(
            deck_id=str(first.get("deck_id") or ""),
            deck_name=str(first.get("deck_name") or ""),
            format_name=str(first.get("format_key") or ""),
            auto_tune=True,
        )

    def _duplicate_deck(self) -> None:
        if self._session is None or not self._decks:
            return
        NewDeckDialog(self._session, self._decks, parent=self.window()).show()

    def selected_deck_id(self) -> str | None:
        if self._table is None:
            return self._selected_id
        rows = self._table.selectionModel().selectedRows() if self._table.selectionModel() else []
        if not rows:
            return None
        row = rows[0].row()
        return self._decks[row]["deck_id"] if 0 <= row < len(self._decks) else None

    def _toggle_starter_decks(self) -> None:
        self._show_starter_decks = bool(self.starter_toggle_btn.isChecked())
        self._render_deck_list()

    def set_decks(self, decks: list[dict[str, Any]], note: str = "") -> None:
        self._all_decks = [dict(d) for d in decks if isinstance(d, dict)]
        self._last_note = note
        self._render_deck_list()
        pending = self._pending_editor_request
        if pending is not None:
            self._pending_editor_request = None
            deck = self._find_deck_record(
                deck_id=str(pending.get("deck_id") or ""),
                deck_name=str(pending.get("deck_name") or ""),
            )
            if deck is not None and deck.get("complete"):
                self._select_deck(str(deck["deck_id"]))
                self._open_editor_dialog(
                    deck,
                    format_name=str(pending.get("format_name") or ""),
                    auto_tune=bool(pending.get("auto_tune", True)),
                )
            elif deck is not None:
                self._summary.setText(
                    "This deck's card list is unknown; open it in Arena once, then refresh."
                )

    def _update_banlist_banner(self, db: Any) -> None:
        alerts = banlist_alerts_for_decks(self._decks, card_db=db)
        self._banlist_alerts = alerts
        if not alerts:
            self.banlist_alert_banner.hide()
            return
        noun = "deck" if len(alerts) == 1 else "decks"
        first_msg = str(alerts[0].get("message") or alerts[0].get("deck_name") or "")
        extra = f" (+{len(alerts) - 1} more)" if len(alerts) > 1 else ""
        self.banlist_alert_label.setText(
            theme.span(f"Banlist alert ({len(alerts)} {noun}): ", "bad", weight=700)
            + theme.span(f"{first_msg}{extra}", "bad")
        )
        self.banlist_alert_banner.show()

    def _render_deck_list(self) -> None:
        selected = self.selected_deck_id()
        hidden_starters = sum(1 for d in self._all_decks if _is_starter_precon(d))
        if self._show_starter_decks:
            self._decks = list(self._all_decks)
        else:
            self._decks = [d for d in self._all_decks if not _is_starter_precon(d)]
        if hasattr(self, "starter_toggle_btn"):
            self.starter_toggle_btn.setVisible(hidden_starters > 0)
            self.starter_toggle_btn.setText(
                f"Hide starter decks ({hidden_starters})"
                if self._show_starter_decks
                else f"Show starter decks ({hidden_starters})"
            )
        note = self._last_note
        if self._card_study is not None:
            current = self._deck_at(self._card_study.deck_id)
            if not current or current[1].get("identity") != self._card_study.identity:
                self._card_study.close()
        self._reports.clear()
        for deck in self._decks:
            self._names[deck["deck_id"]] = deck.get("name", "")
            report = (deck.get("strategy") or {}).get("report")
            if report:
                self._reports[deck["deck_id"]] = report

        raw_db = deck_editor._database()
        db = raw_db if raw_db else None
        self._update_banlist_banner(db)

        if self._table is None:
            ids = {deck["deck_id"] for deck in self._decks}
            if selected not in ids:
                self._selected_id = None
            for key in self._deck_buttons.keys() - ids:
                button = self._deck_buttons.pop(key)
                self._deck_rows.removeWidget(button)
                button.hide()
                button.deleteLater()
        else:
            self._table.setRowCount(len(self._decks))
        for row, deck in enumerate(self._decks):
            self._set_row(row, deck, card_db=db)
        complete = sum(1 for d in self._decks if d.get("complete"))
        ready = sum(1 for d in self._decks if (d.get("strategy") or {}).get("status") == "ready")
        summary = f"{len(self._decks)} decks, {complete} with card lists, {ready} with a strategy."
        pick = next((d for d in self._decks if d.get("is_winning_pick")), None)
        if pick is not None:
            wr_label, _wr_tone = _fmt_win_rate(pick)
            ev = str(pick.get("winning_event") or "").strip()
            ev_part = f" in {ev}" if ev else ""
            summary += f" Winning decks pick: {pick.get('name', '')} ({wr_label}{ev_part})."
        if note:
            summary += f" {note}"
        if not self._decks:
            summary = "No decks found. " + (note or "Is Arena running?")
        self._summary.setText(summary)
        self.duplicate_btn.setEnabled(bool(self._decks))
        self.all_btn.setEnabled(
            any(
                d.get("complete") and (d.get("strategy") or {}).get("status") in ("none", "error")
                for d in self._decks
            )
        )
        if self._table is not None and selected is not None:
            for row, deck in enumerate(self._decks):
                if deck["deck_id"] == selected:
                    self._table.selectRow(row)
                    break
        self._on_selection_changed()

    def _recent_form_for_deck(self, deck: dict[str, Any]) -> list[str]:
        explicit = deck.get("recent_form")
        if isinstance(explicit, list) and explicit:
            return [str(x) for x in explicit[-5:]]
        if not self._match_records_cache and not deck.get("match_records"):
            return []
        recs = list(deck.get("match_records") or self._match_records_cache)
        prog = revision_win_rate_progression(
            str(deck.get("deck_id") or ""),
            str(deck.get("identity") or ""),
            recs,
            path=deck.get("lineage_path"),
            deck_name=str(deck.get("name") or ""),
        )
        return list(prog.get("recent_form") or [])

    def _set_row(self, row: int, deck: dict[str, Any], *, card_db: Any = None) -> None:
        if card_db is None:
            raw_db = deck_editor._database()
            card_db = raw_db if raw_db else None
        label, tone = _status_text(deck.get("strategy") or {})
        recent_form = self._recent_form_for_deck(deck)
        wr_label, wr_tone = _fmt_win_rate(deck, recent_form=recent_form)
        health = summarize_deck_health(
            deck,
            card_db=card_db,
            collection=self._collection if self._collection else None,
        )
        health_label = str(health.get("pill_label") or "Unknown")
        health_tone = str(health.get("tone") or "muted")
        cells = [
            deck.get("name", ""),
            deck.get("format", ""),
            str(deck.get("cards") or "") if deck.get("complete") else "?",
            label,
            _fmt_when(deck.get("last_played", "")),
            wr_label,
            health_label,
        ]
        if self._table is None:
            key = deck["deck_id"]
            button = self._deck_buttons.get(key)
            if button is None:
                button = QPushButton()
                button.setCheckable(True)
                self._deck_group.addButton(button)
                button.setFocusPolicy(Qt.StrongFocus)
                button.toggled.connect(lambda checked, deck_id=key: checked and self._select_deck(deck_id))
                self._deck_buttons[key] = button
            if self._deck_rows.indexOf(button) != row:
                self._deck_rows.removeWidget(button)
                self._deck_rows.insertWidget(row, button)
            wr_part = f" · {wr_label}" if wr_label != "—" else ""
            when_part = f" · {cells[4]}" if cells[4] else ""
            health_part = f" · [{health_label}]" if health_label != "Unknown" else ""
            text = f"{cells[0]} · {cells[1]} · {cells[2]} cards{wr_part}{health_part}\n{label}{when_part}"
            button.setText(text.replace("&", "&&"))
            button.setAccessibleName(text)
            button.setChecked(key == self._selected_id)
            return
        for column, text in enumerate(cells):
            item = QTableWidgetItem(text)
            item.setFlags(item.flags() & ~Qt.ItemIsEditable)
            if column == 3:
                item.setForeground(theme.qcolor(tone))
            elif column == 5:
                item.setForeground(theme.qcolor(wr_tone))
            elif column == 6:
                item.setForeground(theme.qcolor(health_tone))
                issues = health.get("issues") or []
                if issues:
                    item.setToolTip("\n".join(str(i.get("message") or "") for i in issues))
            if column == 0:
                item.setToolTip(f"{deck.get('source', '')} · {deck.get('deck_id', '')}")
            self._table.setItem(row, column, item)

    def _select_deck(self, deck_id: str) -> None:
        found = self._deck_at(deck_id)
        if found is None:
            return
        row, _deck = found
        self._selected_id = deck_id
        if self._table is not None:
            self._table.blockSignals(True)
            self._table.selectRow(row)
            self._table.blockSignals(False)
        self._on_selection_changed()

    def _deck_at(self, deck_id: str) -> tuple[int, dict[str, Any]] | None:
        for row, deck in enumerate(self._decks):
            if deck["deck_id"] == deck_id:
                return row, deck
        return None

    def on_analysis(self, payload: dict[str, Any]) -> None:
        deck_id = str(payload.get("deck_id") or "")
        found = self._deck_at(deck_id)
        status = {k: v for k, v in payload.items() if k not in ("deck_id", "name", "type")}
        if found is None:
            if payload.get("status") == "error":
                self._summary.setText(f"Deck strategy failed: {payload.get('error', '')}")
            return
        row, deck = found
        if deck.get("identity") and payload.get("identity") != deck["identity"]:
            return
        if payload.get("report"):
            self._reports[deck_id] = payload["report"]
        deck["strategy"] = status
        self._set_row(row, deck)
        if self.selected_deck_id() == deck_id:
            self._on_selection_changed()

    def _on_selection_changed(self) -> None:
        deck_id = self.selected_deck_id()
        found = self._deck_at(deck_id) if deck_id else None
        if found is None:
            self._detail_workspace.clear()
            self._detail_workspace.set_playbook_html(theme.span("Select a deck.", "muted"))
            self._detail_workspace.set_strategy_actions(
                can_build=False,
                can_rebuild=False,
                can_study=False,
            )
            self.edit_btn.setEnabled(False)
            self.tune_btn.setEnabled(False)
            self.strategy_btn.setEnabled(False)
            self.rebuild_btn.setEnabled(False)
            self.card_study_btn.setEnabled(False)
            return
        _row, deck = found
        strategy = deck.get("strategy") or {}
        building = strategy.get("status") == "building"
        can_build = bool(deck.get("complete")) and not building
        can_rebuild = strategy.get("status") == "ready"
        can_study = bool(deck.get("identity") and deck.get("complete"))
        self.edit_btn.setEnabled(bool(deck.get("complete")))
        self.tune_btn.setEnabled(bool(deck.get("complete")))
        self.strategy_btn.setEnabled(can_build)
        self.rebuild_btn.setEnabled(can_rebuild)
        self.card_study_btn.setEnabled(can_study)
        self._detail_workspace.set_strategy_actions(
            can_build=can_build,
            can_rebuild=can_rebuild,
            can_study=can_study,
        )
        self._detail_workspace.load_deck(
            deck,
            collection=self._collection,
            wildcards=self._wildcards,
            match_records=self._match_records_cache or None,
        )
        if deck.get("complete") and deck.get("main"):
            self._editor = self._detail_workspace
        self._show_deck(deck)

    def _show_deck(self, deck: dict[str, Any]) -> None:
        strategy = deck.get("strategy") or {}
        report = self._reports.get(deck["deck_id"])
        if report:
            self._detail.setText(report_html(report, deck.get("name", "")))
            return
        label, tone = _status_text(strategy)
        detail = str(strategy.get("detail") or "")
        if strategy.get("status") == "none":
            detail = "Press Deck strategy to analyse how this deck wins. It takes a minute or two and is kept on disk."
        text = theme.block(
            theme.span(deck.get("name", ""), None, size="title", weight=700), gap=4
        ) + theme.block(theme.span(label, tone) + (f"<br>{theme.span(detail, 'muted')}" if detail else ""))
        self._detail.setText(text)

    def _open_card_study(self):
        from .deck_card_study import DeckCardStudyDialog

        found = self._deck_at(self.selected_deck_id())
        if found and self._session is not None:
            if self._card_study is not None:
                self._card_study.close()
            dialog = DeckCardStudyDialog(self._session, found[1], self.window())
            self._card_study = dialog
            dialog.finished.connect(lambda _: setattr(self, "_card_study", None))
            dialog.show()

    def _analyze_selected(self, *, refresh: bool) -> None:
        deck_id = self.selected_deck_id()
        if deck_id is None or self._session is None:
            return
        found = self._deck_at(deck_id)
        if found is not None:
            row, deck = found
            deck["strategy"] = {"status": "building", "stage": ""}
            if refresh:
                self._reports.pop(deck_id, None)
            self._set_row(row, deck)
            self._show_deck(deck)
            self.strategy_btn.setEnabled(False)
            self.rebuild_btn.setEnabled(False)
            self._detail_workspace.set_strategy_actions(
                can_build=False,
                can_rebuild=False,
                can_study=bool(deck.get("identity") and deck.get("complete")),
            )
        self._session.analyze_deck(deck_id, refresh=refresh)

    def _analyze_all(self) -> None:
        if self._session is None:
            return
        for row, deck in enumerate(self._decks):
            if deck.get("complete") and (deck.get("strategy") or {}).get("status") in ("none", "error"):
                deck["strategy"] = {"status": "building", "stage": ""}
                self._set_row(row, deck)
        self.all_btn.setEnabled(False)
        self._session.analyze_all_decks()


__all__ = ["DecksTab", "report_html"]
