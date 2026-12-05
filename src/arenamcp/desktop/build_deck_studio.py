"""Unified 3-mode Build a Deck Studio (Collection & Meta, Build Around, Sealed & Draft)."""

from __future__ import annotations

import logging
from typing import Any

from PySide6.QtCore import QObject, QRunnable, Qt, QThreadPool, Signal
from PySide6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QStackedWidget,
    QTableWidget,
    QTableWidgetItem,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from arenamcp.deck_brewery import ALL_ROLES, brew_deck
from arenamcp.deck_candidates import (
    RARITIES,
    arena_export,
    cost_order_key,
    split_export,
)
from arenamcp.limited_builder_view import LimitedBuilderWidget

from . import deck_editor, theme
from .deck_builder import _AdaptDeck, _LoadDecks
from .runtime import open_url

logger = logging.getLogger(__name__)

_STUDIO_FORMAT_CHOICES = (
    ("Standard", "standard"),
    ("Competitive Brawl", "competitive_brawl"),
    ("Brawl", "brawl"),
    ("Standard Brawl", "standardbrawl"),
    ("Historic", "historic"),
    ("Alchemy", "alchemy"),
    ("Pioneer / Explorer", "pioneer"),
    ("Timeless", "timeless"),
)


def ensure_named_arena_export(deck_name: str, export_text: str) -> str:
    """Guarantee an Arena clipboard export starts with ``About\\nName <Deck Name>\\n\\n``."""
    clean_name = " ".join(str(deck_name or "Brewed Deck").split())[:80] or "Brewed Deck"
    raw = str(export_text or "").strip()
    if not raw:
        return ""
    if raw.casefold().startswith("about\n"):
        return raw
    return f"About\nName {clean_name}\n\n{raw}"


def piles_to_import_payload(
    name: str,
    format_key: str,
    piles: dict[str, Any],
) -> dict[str, Any]:
    """Convert deck_brewery ``piles`` (or string lines) into ``request_import_synced_deck`` shape."""

    def _convert(entries: Any) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for entry in entries or ():
            if isinstance(entry, dict) and entry.get("name"):
                out.append({"count": int(entry.get("count") or 1), "name": str(entry["name"]).strip()})
        return out

    return {
        "id": "",
        "name": str(name or "Brewed Deck"),
        "format": str(format_key or "standard").lower(),
        "main": _convert(piles.get("main")),
        "sideboard": _convert(piles.get("sideboard")),
        "commander": _convert(piles.get("command_zone") or piles.get("commander")),
        "companion": _convert(piles.get("companions") or piles.get("companion")),
    }


def _session_engine_connected(session: Any) -> bool:
    if session is None:
        return False
    if hasattr(session, "is_running"):
        return bool(session.is_running)
    return True


class _BrewResult(QObject):
    ready = Signal(dict)


class _BrewDeckWorker(QRunnable):
    def __init__(
        self,
        seed_cards: list[str],
        *,
        format_name: str,
        wildcard_budget: str,
        archetype_hint: str,
        collection: dict[int, int] | None,
        wildcards: dict[str, int] | None,
        card_db: Any = None,
    ) -> None:
        super().__init__()
        self.result = _BrewResult()
        self.seed_cards = list(seed_cards)
        self.format_name = format_name
        self.wildcard_budget = wildcard_budget
        self.archetype_hint = archetype_hint
        self.collection = dict(collection) if collection is not None else None
        self.wildcards = dict(wildcards) if wildcards is not None else None
        self.card_db = card_db

    def run(self) -> None:
        try:
            res = brew_deck(
                self.seed_cards,
                format_name=self.format_name,
                wildcard_budget=self.wildcard_budget,
                archetype_hint=self.archetype_hint,
                collection=self.collection,
                wildcards=self.wildcards,
                card_db=self.card_db,
            )
            self.result.ready.emit(dict(res or {}))
        except Exception as exc:
            self.result.ready.emit({"ok": False, "error": str(exc)})


class FinishDeckBar(QFrame):
    """Shared Finish Bar showing deck name, curve, role breakdown, legality, wildcard delta, and export/import."""

    def __init__(self, session: Any = None, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._session = session
        self._result: dict[str, Any] = {}
        self.setProperty("card", True)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(10, 8, 10, 8)
        lay.setSpacing(5)

        top = QHBoxLayout()
        self.name_label = QLabel("")
        self.name_label.setTextFormat(Qt.RichText)
        self.name_label.setWordWrap(True)
        top.addWidget(self.name_label, 1)

        self.legality_label = QLabel("")
        self.legality_label.setTextFormat(Qt.RichText)
        top.addWidget(self.legality_label)
        lay.addLayout(top)

        self.plan_label = QLabel("")
        self.plan_label.setWordWrap(True)
        self.plan_label.setTextFormat(Qt.RichText)
        lay.addWidget(self.plan_label)

        self.curve_label = QLabel("")
        self.curve_label.setWordWrap(True)
        self.curve_label.setTextFormat(Qt.RichText)
        lay.addWidget(self.curve_label)

        self.roles_label = QLabel("")
        self.roles_label.setWordWrap(True)
        self.roles_label.setTextFormat(Qt.RichText)
        lay.addWidget(self.roles_label)

        self.wildcard_label = QLabel("")
        self.wildcard_label.setWordWrap(True)
        self.wildcard_label.setTextFormat(Qt.RichText)
        lay.addWidget(self.wildcard_label)

        actions = QHBoxLayout()
        self.create_arena_btn = QPushButton("Create Deck in Arena")
        self.create_arena_btn.setProperty("variant", "primary")
        self.create_arena_btn.setToolTip(
            "Send this deck directly to Arena via the bridge (never spends wildcards automatically)"
        )
        self.create_arena_btn.clicked.connect(self._on_create_in_arena)
        self.copy_export_btn = QPushButton("Copy Named Import (About / Name)")
        self.copy_export_btn.setToolTip("Copy MTG Arena import text with About / Name header")
        self.copy_export_btn.clicked.connect(self._on_copy_export)
        actions.addWidget(self.create_arena_btn)
        actions.addWidget(self.copy_export_btn)
        actions.addStretch(1)
        lay.addLayout(actions)

        self.status_label = QLabel("")
        self.status_label.setWordWrap(True)
        self.status_label.setTextFormat(Qt.RichText)
        lay.addWidget(self.status_label)

        self.hide()

    def set_result(self, res: dict[str, Any]) -> None:
        self._result = dict(res or {})
        name = str(res.get("name") or "Brewed Deck")
        fmt_label = str(res.get("format_label") or res.get("format_key") or "").strip()
        title_text = f"{name} · {fmt_label}" if fmt_label else name
        self.name_label.setText(theme.span(title_text, None, size="emphasis", weight=700))

        legality = res.get("legality") or {}
        if legality.get("legal"):
            self.legality_label.setText(
                theme.span(
                    f"Legal in {legality.get('format_label') or fmt_label or 'format'}", "good", weight=700
                )
            )
        else:
            issues = "; ".join(legality.get("issues") or []) or str(res.get("error") or "Illegal")
            self.legality_label.setText(theme.span(f"Illegal: {issues}", "bad", weight=700))

        how = str(res.get("how_it_wins") or "").strip()
        swaps = res.get("swaps") or []
        if how:
            self.plan_label.setText(theme.span(how))
            self.plan_label.show()
        elif swaps:
            self.plan_label.setText(
                theme.span(f"Adapted with {len(swaps)} collection replacement(s).", "muted")
            )
            self.plan_label.show()
        else:
            self.plan_label.hide()

        curve = res.get("curve") or {}
        curve_parts = [f"{bucket}: {int(curve.get(bucket, 0))}" for bucket in ("0-1", "2", "3", "4", "5+")]
        self.curve_label.setText(theme.span("Mana curve (spells): " + " · ".join(curve_parts), "muted"))

        roles = res.get("role_breakdown") or {}
        role_parts = [
            f"{role}: {int(roles.get(role, 0))}"
            for role in ("Ramp", "Threats", "Interaction", "Synergy", "Lands")
            if role in ALL_ROLES
        ]
        self.roles_label.setText(theme.span("Roles: " + " · ".join(role_parts), "muted"))

        wc = res.get("wildcard_delta") or {}
        spend = wc.get("spend") or {}
        if wc.get("owned") or not spend:
            wc_html = theme.span("Wildcard delta: 0 WC (100% Owned)", "good", weight=600)
        else:
            spend_str = ", ".join(f"{int(spend[r])} {r}" for r in RARITIES if int(spend.get(r) or 0) > 0)
            short = wc.get("shortfall_wildcards") or {}
            if short:
                short_str = ", ".join(f"{int(short[r])} {r}" for r in RARITIES if int(short.get(r) or 0) > 0)
                wc_html = theme.span(f"Wildcard delta: {spend_str} (short {short_str})", "warn", weight=600)
            else:
                wc_html = theme.span(f"Wildcard delta: {spend_str} (affordable)", "accent", weight=600)
        self.wildcard_label.setText(wc_html)

        export_text = ensure_named_arena_export(name, str(res.get("export_text") or ""))
        self.copy_export_btn.setEnabled(bool(export_text))
        can_import = (
            bool(res.get("piles"))
            and self._session is not None
            and hasattr(self._session, "request_import_synced_deck")
        )
        self.create_arena_btn.setEnabled(can_import)
        self.status_label.setText("")
        self.show()

    def named_export_text(self) -> str:
        if not self._result:
            return ""
        return ensure_named_arena_export(
            str(self._result.get("name") or "Brewed Deck"),
            str(self._result.get("export_text") or ""),
        )

    def _on_copy_export(self) -> None:
        text = self.named_export_text()
        if not text:
            return
        app = QApplication.instance()
        if app is not None and app.clipboard() is not None:
            app.clipboard().setText(text)
        name = str(self._result.get("name") or "Deck")
        self.status_label.setText(
            theme.span(
                f"Copied '{name}' with About / Name header — open Arena → Decks → Import. No wildcards spent.",
                "good",
            )
        )

    def _on_create_in_arena(self) -> None:
        if (
            not self._result
            or self._session is None
            or not hasattr(self._session, "request_import_synced_deck")
        ):
            return
        name = str(self._result.get("name") or "Brewed Deck")
        fmt = str(self._result.get("format_key") or "standard")
        payload = piles_to_import_payload(name, fmt, self._result.get("piles") or {})
        self._session.request_import_synced_deck(payload)
        self.status_label.setText(
            theme.span(
                f"Sending '{name}' to Arena via bridge (no wildcards spent automatically)…",
                "accent",
            )
        )


class CollectionMetaBuilderPane(QWidget):
    """Mode 0: Collection & wildcard metagame deck finder + 0-WC Adapt to My Collection."""

    def __init__(self, session: Any = None, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._session = session
        self._collection: dict[int, int] | None = None
        self._wildcards: dict[str, int] = {}
        self._candidates: list[dict[str, Any]] = []
        self._visible: list[dict[str, Any]] = []
        self._worker: Any = None
        self._adapt_worker: Any = None
        self._checking_paste = False
        self._source_warning = ""

        lay = QVBoxLayout(self)
        lay.setContentsMargins(6, 6, 6, 6)
        lay.setSpacing(6)

        actions = QHBoxLayout()
        self.refresh_button = QPushButton("Read collection and find decks")
        self.refresh_button.clicked.connect(self.refresh)
        self.browse_button = QPushButton("Browse decks now")
        self.browse_button.clicked.connect(self.browse_without_collection)
        self.mode = QComboBox()
        self.mode.addItems(
            [
                "Owned cards only",
                "Within my wildcard balance",
                "All candidates",
                "Close (≤ 4 extra wildcards)",
            ]
        )
        self.mode.currentIndexChanged.connect(self._render)
        self.format_filter = QComboBox()
        self.format_filter.setAccessibleName("Format filter")
        self.format_filter.addItem("All formats", "all")
        self.format_filter.addItem("Standard", "standard")
        self.format_filter.addItem("Brawl", "brawl")
        self.format_filter.addItem("Historic", "historic")
        self.format_filter.addItem("Alchemy", "alchemy")
        self.format_filter.addItem("Timeless", "timeless")
        self.format_filter.addItem("Explorer / Pioneer", "explorer")
        self.format_filter.currentIndexChanged.connect(self._render)

        self.source_filter = QComboBox()
        self.source_filter.setAccessibleName("Source filter")
        self.source_filter.addItem("All sources", "all")
        self.source_filter.addItem("EDHREC (built from your collection)", "edhrec")
        self.source_filter.addItem("AetherHub (Arena tracker)", "aetherhub")
        self.source_filter.addItem("MTGGoldfish", "mtggoldfish")
        self.source_filter.addItem("MTGTop8 (tournament)", "mtgtop8")
        self.source_filter.addItem("Moxfield (community)", "moxfield")
        self.source_filter.addItem("Archidekt (community)", "archidekt")
        self.source_filter.addItem("MTG Arena Zone (tier lists)", "mtgarenazone")
        self.source_filter.currentIndexChanged.connect(self._render)

        for w in (self.refresh_button, self.browse_button, self.mode, self.format_filter, self.source_filter):
            actions.addWidget(w)
        lay.addLayout(actions)

        actions2 = QHBoxLayout()
        self.order = QComboBox()
        self.order.setAccessibleName("Deck ordering")
        self.order.addItems(["Fewest wildcards first", "Highest measured win rate first"])
        self.order.currentIndexChanged.connect(self._render)
        self.list_scope = QComboBox()
        self.list_scope.setAccessibleName("List scope")
        self.list_scope.addItems(["Best-of-1 (60-card main deck)", "Full list (with Bo3 sideboard)"])
        self.list_scope.currentIndexChanged.connect(self._render)
        actions2.addWidget(self.order)
        actions2.addWidget(self.list_scope)
        actions2.addStretch(1)
        lay.addLayout(actions2)

        self.balance_label = QLabel("")
        self.balance_label.setWordWrap(True)
        lay.addWidget(self.balance_label)

        self.status = QLabel("Return to Arena's home screen to read your collection and wildcard balances.")
        self.status.setWordWrap(True)
        lay.addWidget(self.status)

        self.table = QTableWidget(0, 6)
        self.table.setHorizontalHeaderLabels(
            [
                "Deck / source order",
                "Meta share",
                "Missing copies",
                "Wildcard estimate",
                "Arena autopilot",
                "Source / retrieved",
            ]
        )
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        self.table.setSelectionBehavior(QTableWidget.SelectRows)
        self.table.setSelectionMode(QTableWidget.SingleSelection)
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.table.itemSelectionChanged.connect(self._select)
        lay.addWidget(self.table, 1)

        self.details = QLabel("")
        self.details.setWordWrap(True)
        self.details.setTextFormat(Qt.PlainText)
        lay.addWidget(self.details)

        paste_row = QHBoxLayout()
        self.paste = QTextEdit()
        self.paste.setPlaceholderText(
            "Paste an Arena deck export from your chosen source here to check its cost."
        )
        self.paste.setMaximumHeight(72)
        self.check_button = QPushButton("Check pasted deck")
        self.check_button.clicked.connect(self._check_pasted)
        paste_row.addWidget(self.paste, 1)
        paste_row.addWidget(self.check_button)
        lay.addLayout(paste_row)

        footer = QHBoxLayout()
        self.source_button = QPushButton("View selected source ↗")
        self.source_button.clicked.connect(self._open_source)
        self.adapt_button = QPushButton("Adapt to My Collection (0 WC)")
        self.adapt_button.setProperty("variant", "primary")
        self.adapt_button.clicked.connect(self._adapt_selected)
        self.create_arena_button = QPushButton("Create Deck in Arena")
        self.create_arena_button.clicked.connect(self._create_in_arena)
        self.copy_button = QPushButton("Copy Named Import (About / Name)")
        self.copy_button.clicked.connect(self._copy)
        for w in (self.source_button, self.adapt_button, self.create_arena_button, self.copy_button):
            footer.addWidget(w)
        footer.addStretch(1)
        lay.addLayout(footer)

        self.finish_bar = FinishDeckBar(session=session, parent=self)
        lay.addWidget(self.finish_bar)

        self._collection_connected = False
        self._deck_op_connected = False
        if session is not None:
            col_sig = getattr(session, "collectionChanged", None)
            if col_sig is not None and hasattr(col_sig, "connect"):
                col_sig.connect(self._on_collection)
                self._collection_connected = True
            op_sig = getattr(session, "deckOpResult", None)
            if op_sig is not None and hasattr(op_sig, "connect"):
                op_sig.connect(self._on_deck_op)
                self._deck_op_connected = True
        self._select()

    def _disconnect_signals(self) -> None:
        if self._session is None:
            return
        if getattr(self, "_collection_connected", False):
            col_sig = getattr(self._session, "collectionChanged", None)
            if col_sig is not None and hasattr(col_sig, "disconnect"):
                try:
                    col_sig.disconnect(self._on_collection)
                except (RuntimeError, TypeError):
                    pass
            self._collection_connected = False
        if getattr(self, "_deck_op_connected", False):
            op_sig = getattr(self._session, "deckOpResult", None)
            if op_sig is not None and hasattr(op_sig, "disconnect"):
                try:
                    op_sig.disconnect(self._on_deck_op)
                except (RuntimeError, TypeError):
                    pass
            self._deck_op_connected = False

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

    def set_collection_cache(self, collection: dict[int, int], wildcards: dict[str, int]) -> None:
        self._collection = dict(collection)
        self._wildcards = dict(wildcards)
        balance_summary = ", ".join(f"{int(self._wildcards.get(r) or 0)} {r}" for r in RARITIES)
        self.balance_label.setText(f"Your wildcard balance: {balance_summary}")

    def set_target_format(self, target_format: str) -> None:
        raw = str(target_format or "").strip()
        if not raw:
            return
        try:
            from arenamcp.between_match_coach import format_bucket_for_event

            key = format_bucket_for_event(raw) or raw.lower()
        except Exception:
            key = raw.lower()
        if "brawl" in key:
            key = "brawl"
        elif "pioneer" in key or "explorer" in key:
            key = "explorer"
        idx = self.format_filter.findData(key)
        if idx >= 0:
            self.format_filter.setCurrentIndex(idx)

    def refresh(self) -> None:
        if self._session is None or self._worker is not None:
            return
        self.refresh_button.setEnabled(False)
        self.browse_button.setEnabled(False)
        self.check_button.setEnabled(False)
        self.status.setText("Reading collection… Arena must be at its home screen.")
        self._session.request_collection()

    def browse_without_collection(self) -> None:
        if self._worker is not None:
            return
        if self._collection is None:
            self._collection = {}
            self._wildcards = {}
            self.balance_label.setText(
                "Collection not read yet — showing full wildcard costs (click 'Read collection' at Arena home to discount owned cards)."
            )
        self.refresh_button.setEnabled(False)
        self.browse_button.setEnabled(False)
        self.check_button.setEnabled(False)
        self.status.setText("Finding source decklists…")
        self._worker = _LoadDecks(self._collection, self._wildcards)
        self._worker.result.ready.connect(self._loaded)
        QThreadPool.globalInstance().start(self._worker)

    def _on_collection(self, payload: dict[str, Any]) -> None:
        if payload.get("ok") is not True:
            self.refresh_button.setEnabled(True)
            self.browse_button.setEnabled(True)
            self.check_button.setEnabled(True)
            self.status.setText(
                f"Collection unavailable: {payload.get('error', 'return to Arena home and retry')}. "
                "Click 'Browse decks now' to view lists without collection discounts."
            )
            return
        self.set_collection_cache(
            {int(k): int(v) for k, v in (payload.get("cards") or {}).items()},
            dict(payload.get("wildcards") or {}),
        )
        if not self.refresh_button.isEnabled() and self._worker is None:
            self.status.setText("Finding source decklists and comparing your cards…")
            self._worker = _LoadDecks(self._collection or {}, self._wildcards)
            self._worker.result.ready.connect(self._loaded)
            QThreadPool.globalInstance().start(self._worker)

    def _on_deck_op(self, payload: dict[str, Any]) -> None:
        if payload.get("submitted_type") != "SyncedDeckImport":
            return
        name = str(payload.get("name") or "Deck")
        if payload.get("ok") is not True:
            self.status.setText(
                f"Could not create '{name}' in Arena: {payload.get('error') or 'unknown error'}"
            )
            return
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
            self.status.setText(msg)
        else:
            export_text = str(payload.get("export_text") or "")
            if export_text and QApplication.instance() is not None:
                QApplication.clipboard().setText(export_text)
            self.status.setText(f"Copied '{name}' to clipboard — in Arena, open Decks → Import.")

    def _loaded(self, candidates: list[dict[str, Any]], error: str) -> None:
        self._worker = None
        self.refresh_button.setEnabled(True)
        self.browse_button.setEnabled(True)
        self.check_button.setEnabled(True)
        if self._checking_paste:
            self._candidates.extend(candidates)
            self.mode.setCurrentIndex(2)
            self.format_filter.setCurrentIndex(0)
            self.source_filter.setCurrentIndex(0)
        else:
            self._candidates = candidates
            self._source_warning = error if candidates else ""
        self._render()
        if self._checking_paste and candidates:
            idx = next((i for i, deck in enumerate(self._visible) if deck is candidates[-1]), -1)
            if idx >= 0:
                self.table.selectRow(idx)
        self._checking_paste = False
        if error and not candidates:
            self.status.setText(error + " You can still paste a source deck export to check its cost.")

    def _use_bo1(self, deck: dict[str, Any]) -> bool:
        return self.list_scope.currentIndex() == 0 and "bo1_cost" in deck and "bo1_export" in deck

    def _active_cost(self, deck: dict[str, Any]) -> dict[str, Any]:
        return deck["bo1_cost"] if self._use_bo1(deck) else deck["cost"]

    def _active_export(self, deck: dict[str, Any]) -> str:
        raw = str(deck["bo1_export"] if self._use_bo1(deck) else deck["export"]).strip()
        return ensure_named_arena_export(str(deck.get("name") or ""), raw)

    def _shortfall_for(self, cost: dict[str, Any]) -> dict[str, int]:
        explicit = cost.get("shortfall_wildcards")
        if isinstance(explicit, dict):
            return {r: int(explicit[r]) for r in RARITIES if int(explicit.get(r) or 0) > 0}
        if self._collection is None:
            return {}
        spend = cost.get("spend") or {}
        return {
            r: int(spend.get(r) or 0) - int(self._wildcards.get(r) or 0)
            for r in RARITIES
            if int(spend.get(r) or 0) > int(self._wildcards.get(r) or 0)
        }

    def _active_order_key(self, deck: dict[str, Any]) -> tuple:
        return cost_order_key({"cost": self._active_cost(deck), "source_rank": deck.get("source_rank", 999)})

    def _matches_mode(self, deck: dict[str, Any], mode: int) -> bool:
        if mode == 2:
            return True
        cost = self._active_cost(deck)
        if mode == 0:
            return bool(cost.get("owned"))
        if mode == 1:
            return bool(cost.get("affordable"))
        if cost.get("unknown"):
            return False
        if cost.get("affordable"):
            return True
        short = self._shortfall_for(cost)
        return bool(short) and sum(short.values()) <= 4

    def _render(self) -> None:
        mode = self.mode.currentIndex()
        fmt = self.format_filter.currentData()
        src = self.source_filter.currentData()

        def _matches_source(deck: dict[str, Any]) -> bool:
            if src == "all":
                return True
            site = str(deck.get("source_site") or "").strip().lower()
            if site:
                return site.replace(" ", "") == str(src).replace(" ", "")
            return str(src) in str(deck.get("source") or "").lower()

        pool = [
            d
            for d in self._candidates
            if (fmt == "all" or str(d.get("format") or "").strip().lower() == fmt) and _matches_source(d)
        ]
        filtered = [d for d in pool if self._matches_mode(d, mode)]
        if filtered or not pool:
            if self.order.currentIndex() == 0:
                self._visible = sorted(filtered, key=self._active_order_key)
            else:
                self._visible = sorted(
                    filtered,
                    key=lambda d: (
                        0
                        if isinstance(d.get("arena"), dict) and d["arena"].get("win_rate") is not None
                        else 1,
                        -(float((d.get("arena") or {}).get("win_rate") or 0.0)),
                        self._active_order_key(d),
                    ),
                )
            fallback = False
        else:
            self._visible = sorted(pool, key=self._active_order_key)
            fallback = True
        self.table.setRowCount(0)
        for deck in self._visible:
            row = self.table.rowCount()
            self.table.insertRow(row)
            cost = self._active_cost(deck)
            price = (
                ", ".join(f"{cost['spend'].get(r, 0)} {r}" for r in RARITIES if cost["spend"].get(r))
                or "None"
            )
            if self._use_bo1(deck):
                price += " (Bo1 main)"
            if cost.get("affordable") is False and not cost.get("unknown"):
                short = self._shortfall_for(cost)
                price += (
                    " · short " + ", ".join(f"{n} {r}" for r, n in short.items())
                    if short
                    else " · exceeds balance"
                )
            if cost.get("unknown"):
                price += " · unresolved cards"
            arena = deck.get("arena")
            unit = {"fleet": "matches", "local": "games"}.get(deck.get("arena_sample"), "results")
            arena_text = f"{arena['games']} {unit} · {arena['win_rate']:.0%} win rate" if arena else "—"
            for col, text in enumerate(
                [
                    f"{deck.get('source_rank', '—')}. {deck['name']}",
                    deck.get("meta_share") or ("Budget list" if deck.get("budget") else "Not supplied"),
                    str(sum((cost.get("missing") or {}).values())),
                    price,
                    arena_text,
                    str(deck.get("source") or "") + "\n" + str(deck.get("checked_at") or "Local entry")[:10],
                ]
            ):
                item = QTableWidgetItem(text)
                item.setToolTip(text)
                self.table.setItem(row, col, item)
        self.table.resizeRowsToContents()
        if fallback:
            self.status.setText(
                f"0 decks match '{self.mode.currentText()}' — showing all {len(self._visible)} candidates nearest first."
            )
        else:
            self.status.setText(f"{len(self._visible)} deck(s) match this filter.")
        if self._source_warning:
            self.status.setText(self.status.text() + "\n" + self._source_warning)
        self._select()

    def _selected(self) -> dict[str, Any] | None:
        row = self.table.currentRow()
        return self._visible[row] if 0 <= row < len(self._visible) else None

    def _select(self) -> None:
        deck = self._selected()
        self.copy_button.setEnabled(deck is not None)
        self.adapt_button.setEnabled(deck is not None and self._adapt_worker is None)
        self.create_arena_button.setEnabled(
            deck is not None
            and self._session is not None
            and hasattr(self._session, "request_import_synced_deck")
        )
        self.source_button.setEnabled(bool(deck and deck.get("url")))
        if deck:
            cost = self._active_cost(deck)
            parts = [
                f"[{deck.get('format', 'Pasted')}]",
                f"Source: {deck.get('source', '')}.",
                f"Checked: {deck.get('checked_at', 'locally')}.",
            ]
            if cost.get("affordable") is False:
                parts.append("Not enough wildcards — try Adapt to My Collection (0 WC).")
            self.details.setText(" ".join(parts))
        else:
            self.details.setText("Select a deck to review its source, cost, or adapt it to your collection.")

    def _check_pasted(self) -> None:
        if self._worker is not None:
            return
        if self._collection is None:
            self.status.setText("Read your collection before checking a deck's cost.")
            return
        deck = split_export(self.paste.toPlainText())
        try:
            deck["export"] = arena_export(deck)
        except ValueError as error:
            self.status.setText(str(error))
            return
        deck.setdefault("name", "Pasted deck")
        deck["source"] = "User-provided export"
        self._checking_paste = True
        self.refresh_button.setEnabled(False)
        self.check_button.setEnabled(False)
        self.status.setText("Checking pasted deck against your collection…")
        self._worker = _LoadDecks(self._collection, self._wildcards, deck)
        self._worker.result.ready.connect(self._loaded)
        QThreadPool.globalInstance().start(self._worker)

    def _open_source(self) -> None:
        deck = self._selected()
        if deck and deck.get("url"):
            open_url(deck["url"])

    def _adapt_selected(self) -> None:
        deck = self._selected()
        if not deck or self._adapt_worker is not None:
            return
        parsed = split_export(self._active_export(deck))
        adapt_input = {
            "name": str(deck.get("name") or "Netdeck"),
            "format": str(deck.get("format") or "standard").lower(),
            "mainboard": list(parsed.get("mainboard") or []),
            "sideboard": list(parsed.get("sideboard") or []),
            "commander": list(parsed.get("commander") or []),
            "companion": list(parsed.get("companion") or []),
        }
        requester = getattr(self._session, "request_adapt_deck", None)
        if callable(requester) and _session_engine_connected(self._session):
            self.adapt_button.setEnabled(False)
            self.status.setText(f"Adapting '{adapt_input['name']}' via Coach…")
            requester(
                adapt_input,
                format_name=adapt_input["format"],
                collection=self._collection or {},
                wildcards=self._wildcards or {},
            )
            return

        db = deck_editor._database()
        self.adapt_button.setEnabled(False)
        self.status.setText(f"Adapting '{adapt_input['name']}' to your collection (0 WC)…")
        self._adapt_worker = _AdaptDeck(
            adapt_input,
            format_name=adapt_input["format"],
            collection=self._collection or {},
            wildcards=self._wildcards or {},
            card_db=db if db else None,
        )
        self._adapt_worker.result.ready.connect(self.on_adapt_result)
        QThreadPool.globalInstance().start(self._adapt_worker)

    def on_adapt_result(self, res: dict[str, Any]) -> None:
        self._adapt_worker = None
        self.adapt_button.setEnabled(self._selected() is not None)
        if not res or (not res.get("export_text") and res.get("error")):
            self.status.setText(f"Adapt failed: {res.get('error') or 'unknown error'}")
            return
        self.finish_bar.set_result(res)
        self.status.setText(f"Adapted '{res.get('name', 'Deck')}' — review and import below.")

    def _create_in_arena(self) -> None:
        deck = self._selected()
        if not deck or self._session is None or not hasattr(self._session, "request_import_synced_deck"):
            return
        parsed = split_export(self._active_export(deck))

        def _rows(lines: list[str]) -> list[dict[str, Any]]:
            out = []
            for raw in lines or ():
                parts = raw.strip().split(None, 1)
                if len(parts) == 2 and parts[0].isdigit():
                    out.append({"count": int(parts[0]), "name": parts[1].strip()})
            return out

        payload = {
            "id": "",
            "name": str(deck.get("name") or "Imported Deck"),
            "format": str(deck.get("format") or "standard").lower(),
            "main": _rows(parsed.get("mainboard") or []),
            "sideboard": _rows(parsed.get("sideboard") or []),
            "commander": _rows(parsed.get("commander") or []),
            "companion": _rows(parsed.get("companion") or []),
        }
        self._session.request_import_synced_deck(payload)
        self.status.setText(
            f"Sending '{payload['name']}' to Arena via bridge (no wildcards spent automatically)…"
        )

    def _copy(self) -> None:
        deck = self._selected()
        if deck and QApplication.instance() is not None:
            QApplication.clipboard().setText(self._active_export(deck))
            self.status.setText(
                f"Copied '{deck.get('name', 'Deck')}' with About / Name header — open Arena → Decks → Import."
            )


class BuildAroundPane(QWidget):
    """Mode 1: Build Around a Card / Combo (1-3 seeds, banned-commander guard, Shared Finish Bar)."""

    def __init__(self, session: Any = None, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._session = session
        self._collection: dict[int, int] | None = None
        self._wildcards: dict[str, int] = {}
        self._brew_worker: _BrewDeckWorker | None = None
        self._swap_buttons: list[QPushButton] = []

        lay = QVBoxLayout(self)
        lay.setContentsMargins(6, 6, 6, 6)
        lay.setSpacing(8)

        seeds_row = QHBoxLayout()
        self.seed_input_1 = QLineEdit()
        self.seed_input_1.setPlaceholderText("Seed 1 / Commander (e.g. Minsc & Boo, Timeless Heroes)")
        self.seed_input_2 = QLineEdit()
        self.seed_input_2.setPlaceholderText("Optional seed 2 / combo piece")
        self.seed_input_3 = QLineEdit()
        self.seed_input_3.setPlaceholderText("Optional seed 3")
        seeds_row.addWidget(self.seed_input_1, 2)
        seeds_row.addWidget(self.seed_input_2, 1)
        seeds_row.addWidget(self.seed_input_3, 1)
        lay.addLayout(seeds_row)

        opts_row = QHBoxLayout()
        self.format_combo = QComboBox()
        self.format_combo.setAccessibleName("Target brew format")
        for label, key in _STUDIO_FORMAT_CHOICES:
            self.format_combo.addItem(label, key)

        self.budget_combo = QComboBox()
        self.budget_combo.setAccessibleName("Wildcard budget")
        self.budget_combo.addItem("Owned cards only (0 WC)", "owned_only")
        self.budget_combo.addItem("Within my wildcard balance", "within_balance")
        self.budget_combo.addItem("Unlimited wildcards (theorycraft)", "unlimited")

        self.archetype_input = QLineEdit()
        self.archetype_input.setPlaceholderText(
            "Optional archetype hint (e.g. Gruul aggro, landfall, control)"
        )

        self.build_btn = QPushButton("Build Deck")
        self.build_btn.setProperty("variant", "primary")
        self.build_btn.clicked.connect(self.build_deck)

        opts_row.addWidget(self.format_combo)
        opts_row.addWidget(self.budget_combo)
        opts_row.addWidget(self.archetype_input, 1)
        opts_row.addWidget(self.build_btn)
        lay.addLayout(opts_row)

        # Banned commander warning banner
        self.banned_banner = QFrame()
        self.banned_banner.setProperty("card", True)
        ban_lay = QVBoxLayout(self.banned_banner)
        ban_lay.setContentsMargins(10, 8, 10, 8)
        ban_lay.setSpacing(6)
        self.banned_label = QLabel("")
        self.banned_label.setWordWrap(True)
        self.banned_label.setTextFormat(Qt.RichText)
        ban_lay.addWidget(self.banned_label)

        self.banned_actions_row = QHBoxLayout()
        self.switch_brawl_btn = QPushButton("Switch to Casual Brawl")
        self.switch_brawl_btn.setProperty("variant", "primary")
        self.switch_brawl_btn.clicked.connect(self._switch_to_casual_brawl)
        self.banned_actions_row.addWidget(self.switch_brawl_btn)
        self.swap_buttons_row = QHBoxLayout()
        self.banned_actions_row.addLayout(self.swap_buttons_row)
        self.banned_actions_row.addStretch(1)
        ban_lay.addLayout(self.banned_actions_row)
        self.banned_banner.hide()
        lay.addWidget(self.banned_banner)

        self.status_label = QLabel("")
        self.status_label.setWordWrap(True)
        self.status_label.setTextFormat(Qt.RichText)
        lay.addWidget(self.status_label)

        self.finish_bar = FinishDeckBar(session=session, parent=self)
        lay.addWidget(self.finish_bar)
        lay.addStretch(1)

    def set_collection_cache(self, collection: dict[int, int], wildcards: dict[str, int]) -> None:
        self._collection = dict(collection)
        self._wildcards = dict(wildcards)

    def _collect_seeds(self) -> list[str]:
        db = deck_editor._database()
        seeds: list[str] = []
        for field in (self.seed_input_1, self.seed_input_2, self.seed_input_3):
            raw = field.text().strip()
            if not raw:
                continue
            # Preserve card names that legitimately include commas (e.g. "Minsc & Boo, Timeless Heroes")
            if ";" in raw or "\n" in raw:
                for part in raw.replace("\n", ";").split(";"):
                    if part.strip():
                        seeds.append(part.strip())
            elif (
                "," in raw
                and db
                and callable(getattr(db, "get_card_by_name", None))
                and db.get_card_by_name(raw) is not None
            ):
                seeds.append(raw)
            elif "," in raw and not self.seed_input_2.text().strip() and not self.seed_input_3.text().strip():
                # Heuristic: if two short clauses look like separate card names when card_db isn't loaded or didn't match full string,
                # check if the individual parts resolve in card_db; if neither resolves, keep full string.
                parts = [p.strip() for p in raw.split(",") if p.strip()]
                if (
                    db
                    and callable(getattr(db, "get_card_by_name", None))
                    and all(db.get_card_by_name(p) is not None for p in parts)
                ):
                    seeds.extend(parts)
                else:
                    seeds.append(raw)
            else:
                seeds.append(raw)
        return seeds[:3]

    def build_deck(self) -> None:
        seeds = self._collect_seeds()
        if not seeds:
            self.status_label.setText(theme.span("Enter 1 to 3 seed cards to brew around.", "warn"))
            return
        self.banned_banner.hide()
        fmt = str(self.format_combo.currentData() or "standard")
        budget = str(self.budget_combo.currentData() or "owned_only")
        hint = self.archetype_input.text().strip()

        requester = getattr(self._session, "request_brew_deck", None)
        if callable(requester) and _session_engine_connected(self._session):
            self.build_btn.setEnabled(False)
            self.status_label.setText(theme.span(f"Brewing {fmt} deck around {', '.join(seeds)}…", "accent"))
            requester(
                seeds,
                format_name=fmt,
                wildcard_budget=budget,
                archetype_hint=hint,
                collection=self._collection,
                wildcards=self._wildcards,
            )
            return

        if self._brew_worker is not None:
            return
        db = deck_editor._database()
        self.build_btn.setEnabled(False)
        self.status_label.setText(theme.span(f"Brewing {fmt} deck around {', '.join(seeds)}…", "accent"))
        self._brew_worker = _BrewDeckWorker(
            seeds,
            format_name=fmt,
            wildcard_budget=budget,
            archetype_hint=hint,
            collection=self._collection,
            wildcards=self._wildcards,
            card_db=db if db else None,
        )
        self._brew_worker.result.ready.connect(self.on_brew_result)
        QThreadPool.globalInstance().start(self._brew_worker)

    def _clear_swap_buttons(self) -> None:
        for btn in self._swap_buttons:
            self.swap_buttons_row.removeWidget(btn)
            btn.hide()
            btn.deleteLater()
        self._swap_buttons.clear()

    def _switch_to_casual_brawl(self) -> None:
        idx = self.format_combo.findData("brawl")
        if idx >= 0:
            self.format_combo.setCurrentIndex(idx)
        self.build_deck()

    def _use_suggested_commander(self, name: str) -> None:
        self.seed_input_1.setText(name)
        self.build_deck()

    def on_brew_result(self, res: dict[str, Any]) -> None:
        self._brew_worker = None
        self.build_btn.setEnabled(True)
        if res.get("banned_commander_warning"):
            self._clear_swap_buttons()
            err = str(res.get("error") or "This commander is banned as a commander in Competitive Brawl.")
            self.banned_label.setText(theme.span(f"Banned Commander: {err}", "bad", weight=600))
            for cname in (res.get("suggested_commanders") or [])[:4]:
                btn = QPushButton(f"Use {cname}")
                btn.clicked.connect(lambda _c=False, n=str(cname): self._use_suggested_commander(n))
                self.swap_buttons_row.addWidget(btn)
                self._swap_buttons.append(btn)
            self.banned_banner.show()
            self.finish_bar.hide()
            self.status_label.setText("")
            return

        self.banned_banner.hide()
        if not res.get("ok") and not res.get("piles"):
            self.finish_bar.hide()
            self.status_label.setText(theme.span(str(res.get("error") or "Could not build deck."), "bad"))
            return

        self.finish_bar.set_result(res)
        warn = str(res.get("warning") or "").strip()
        if warn:
            self.status_label.setText(theme.span(warn, "warn"))
        else:
            self.status_label.setText(theme.span(f"Built '{res.get('name', 'Deck')}'.", "good"))


class BuildDeckStudio(QWidget):
    """Unified 3-mode Deck Studio embedded inside the Build a Deck tab."""

    def __init__(self, session: Any = None, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._session = session

        root = QVBoxLayout(self)
        root.setContentsMargins(4, 4, 4, 4)
        root.setSpacing(8)

        pill_row = QHBoxLayout()
        self._mode_group = QButtonGroup(self)
        self._mode_group.setExclusive(True)

        self.meta_mode_btn = QPushButton("For My Collection & Meta")
        self.brew_mode_btn = QPushButton("Build Around a Card / Combo")
        self.limited_mode_btn = QPushButton("Sealed & Draft Event Pool")
        self.mode_buttons = [self.meta_mode_btn, self.brew_mode_btn, self.limited_mode_btn]
        for idx, btn in enumerate(self.mode_buttons):
            btn.setCheckable(True)
            self._mode_group.addButton(btn, idx)
            btn.clicked.connect(lambda _c=False, i=idx: self.set_mode(i))
            pill_row.addWidget(btn)
        pill_row.addStretch(1)
        root.addLayout(pill_row)

        self.mode_stack = QStackedWidget()
        self.collection_view = CollectionMetaBuilderPane(session=session, parent=self)
        self.brew_view = BuildAroundPane(session=session, parent=self)
        self.limited_view = LimitedBuilderWidget(session=session, parent=self)

        scroll0 = QScrollArea()
        scroll0.setWidgetResizable(True)
        scroll0.setFrameShape(QFrame.NoFrame)
        scroll0.setWidget(self.collection_view)

        scroll1 = QScrollArea()
        scroll1.setWidgetResizable(True)
        scroll1.setFrameShape(QFrame.NoFrame)
        scroll1.setWidget(self.brew_view)

        scroll2 = QScrollArea()
        scroll2.setWidgetResizable(True)
        scroll2.setFrameShape(QFrame.NoFrame)
        scroll2.setWidget(self.limited_view)

        self.mode_stack.addWidget(scroll0)
        self.mode_stack.addWidget(scroll1)
        self.mode_stack.addWidget(scroll2)
        root.addWidget(self.mode_stack, 1)

        self.set_mode(0)

        self._brew_connected = False
        if session is not None:
            brew_sig = getattr(session, "deckBrewChanged", None)
            if brew_sig is not None and hasattr(brew_sig, "connect"):
                brew_sig.connect(self._on_session_brew_changed)
                self._brew_connected = True

    def _disconnect_signals(self) -> None:
        self.collection_view._disconnect_signals()
        if self._session is not None and getattr(self, "_brew_connected", False):
            brew_sig = getattr(self._session, "deckBrewChanged", None)
            if brew_sig is not None and hasattr(brew_sig, "disconnect"):
                try:
                    brew_sig.disconnect(self._on_session_brew_changed)
                except (RuntimeError, TypeError):
                    pass
            self._brew_connected = False

    def closeEvent(self, event: Any) -> None:
        self._disconnect_signals()
        super().closeEvent(event)

    def set_mode(self, idx: int) -> None:
        clamped = max(0, min(2, int(idx)))
        self.mode_stack.setCurrentIndex(clamped)
        self.mode_buttons[clamped].setChecked(True)

    def current_mode(self) -> int:
        return self.mode_stack.currentIndex()

    def set_collection(self, collection: dict[int, int], wildcards: dict[str, int]) -> None:
        self.collection_view.set_collection_cache(collection, wildcards)
        self.brew_view.set_collection_cache(collection, wildcards)

    def load_limited_preview(self, preview_data: dict[str, Any]) -> None:
        if isinstance(preview_data, dict):
            self.limited_view.set_preview(preview_data)
            self.set_mode(2)

    def _on_session_brew_changed(self, payload: dict[str, Any]) -> None:
        if not isinstance(payload, dict):
            return
        mode = str(payload.get("mode") or payload.get("op") or "").strip().lower()
        if mode == "adapt" or "swaps" in payload:
            self.collection_view.on_adapt_result(payload)
        else:
            self.brew_view.on_brew_result(payload)


__all__ = [
    "BuildAroundPane",
    "BuildDeckStudio",
    "CollectionMetaBuilderPane",
    "FinishDeckBar",
    "ensure_named_arena_export",
    "piles_to_import_payload",
]
