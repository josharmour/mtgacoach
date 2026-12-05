"""An opt-in workspace for sourced decks and collection / wildcard comparisons."""

from __future__ import annotations

import inspect
import logging

from PySide6.QtCore import QObject, QRunnable, Qt, QThreadPool, Signal
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QTextEdit,
    QVBoxLayout,
)

from arenamcp.deck_brewery import adapt_netdeck_to_collection
from arenamcp.deck_candidates import (
    ALL_SOURCES,
    RARITIES,
    arena_export,
    bo1_variant,
    compare_collection,
    cost_order_key,
    fleet_autopilot_results,
    load_candidates,
    local_autopilot_results,
    pricing_database,
    rank_candidates,
    split_export,
)

from .runtime import open_url

logger = logging.getLogger(__name__)


class _Result(QObject):
    ready = Signal(list, str)


class _AdaptResult(QObject):
    ready = Signal(dict)


class _AdaptDeck(QRunnable):
    def __init__(
        self,
        deck: dict,
        *,
        format_name: str = "",
        collection: dict | None = None,
        wildcards: dict | None = None,
        card_db=None,
    ):
        super().__init__()
        self.result = _AdaptResult()
        self.deck = dict(deck or {})
        self.format_name = str(format_name or "")
        self.collection = dict(collection) if collection is not None else None
        self.wildcards = dict(wildcards) if wildcards is not None else None
        self.card_db = card_db

    def run(self):
        try:
            res = adapt_netdeck_to_collection(
                self.deck,
                format_name=self.format_name,
                collection=self.collection,
                wildcards=self.wildcards,
                card_db=self.card_db,
            )
            self.result.ready.emit(dict(res or {}))
        except Exception as error:
            self.result.ready.emit({"ok": False, "error": str(error)})


class _LoadDecks(QRunnable):
    def __init__(self, collection, wildcards, deck=None):
        super().__init__()
        self.result = _Result()
        self.collection, self.wildcards = dict(collection), dict(wildcards)
        self.deck = deck

    def run(self):
        warning = ""
        try:
            if self.deck is None:
                # Rank by results where the coach has them: this machine's
                # recorded games (P1) plus the fleet's shared match-bundle
                # corpus (W1). Both sources keep their recorded queue names,
                # so a rate only attaches on an unambiguous format match.
                results = []
                try:
                    results.extend(dict(row, sample_source="local") for row in local_autopilot_results())
                except Exception as local_error:
                    warning = "Local match history unavailable."
                    logger.warning("local autopilot results unavailable: %s", local_error)
                try:
                    results.extend(dict(row, sample_source="fleet") for row in fleet_autopilot_results())
                except Exception as fleet_error:  # noqa: BLE001 - degraded, not fatal
                    # A missing fleet corpus must never blank the suggestion
                    # table: viable candidates still load and rank on this
                    # machine's measured rates alone. Surface the degraded
                    # source explicitly instead of inventing fleet data or
                    # failing silently.
                    source_note = (
                        "showing this machine's rates only" if not warning else "no measured rates available"
                    )
                    warning = f"{warning} Fleet results unavailable ({fleet_error}); {source_note}.".strip()
                    logger.warning("fleet autopilot results unavailable: %s", fleet_error)
                params = inspect.signature(load_candidates).parameters
                kwargs = {}
                if "formats" in params:
                    kwargs["formats"] = ("standard", "brawl", "historic", "alchemy", "timeless", "explorer")
                if "sources" in params:
                    kwargs["sources"] = ALL_SOURCES
                raw_decks = load_candidates(self.collection, self.wildcards, **kwargs)
                decks = rank_candidates(raw_decks, results)
            else:
                database = pricing_database()
                self.deck["export"] = arena_export(self.deck, database=database)
                self.deck["cost"] = compare_collection(self.deck, self.collection, self.wildcards, database)
                bo1 = bo1_variant(self.deck, database=database)
                if bo1 is not None:
                    self.deck["bo1_export"] = arena_export(bo1, database=database)
                    self.deck["bo1_cost"] = compare_collection(bo1, self.collection, self.wildcards, database)
                decks = [self.deck]
            message = "" if decks else "No complete decklists available from the source."
            if warning:
                message = f"{warning}\n{message}" if message else warning
            self.result.ready.emit(decks, message)
        except Exception as error:
            self.result.ready.emit([], f"Could not load candidate decks: {error}")


class DeckBuilderDialog(QDialog):
    def __init__(self, session, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Build a stronger deck")
        self.resize(880, 640)
        self._session = session
        self._collection = None
        self._wildcards = {}
        self._candidates = []
        self._visible = []
        self._worker = None
        self._adapt_worker = None
        self._adapted_result = None
        self._checking_paste = False
        self._source_warning = ""
        layout = QVBoxLayout(self)
        intro = QLabel(
            "Find a deck you can build with your cards or wildcards, then import it into Arena. "
            "Find this again in Decks → Build a stronger deck.\n"
            "Auto-queue is turned off when you enter this workspace; turn it back on when ready to play.\n"
            "Suggestions combine EDHREC synergy Brawl decks built directly from the cards you own "
            "(and your wildcard budget) with Standard, Brawl, and Historic lists from AetherHub, "
            "MTGGoldfish, MTGTop8, Moxfield, Archidekt, and MTG Arena Zone. "
            "Where the coach's own autopilot has at least 20 recorded games with a matching deck, its "
            "measured Arena win rate is shown; decks without data are never given one. "
            "Any other Arena deck export can be checked by pasting it below."
        )
        intro.setWordWrap(True)
        layout.addWidget(intro)
        actions = QHBoxLayout()
        self.refresh_button = QPushButton("Read collection and find decks")
        self.refresh_button.clicked.connect(self.refresh)
        self.browse_button = QPushButton("Browse decks now")
        self.browse_button.setToolTip(
            "Load metagame decks immediately without waiting for Arena's home screen"
        )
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
        self.order = QComboBox()
        self.order.setAccessibleName("Deck ordering")
        self.order.addItems(["Fewest wildcards first", "Highest measured win rate first"])
        self.order.currentIndexChanged.connect(self._render)
        self.list_scope = QComboBox()
        self.list_scope.setAccessibleName("List scope")
        self.list_scope.addItems(["Best-of-1 (60-card main deck)", "Full list (with Bo3 sideboard)"])
        self.list_scope.currentIndexChanged.connect(self._render)
        for widget in (
            self.refresh_button,
            self.browse_button,
            self.mode,
            self.format_filter,
            self.source_filter,
        ):
            actions.addWidget(widget)
        layout.addLayout(actions)
        actions2 = QHBoxLayout()
        for widget in (
            self.order,
            self.list_scope,
        ):
            actions2.addWidget(widget)
        layout.addLayout(actions2)
        self.balance_label = QLabel("")
        self.balance_label.setWordWrap(True)
        layout.addWidget(self.balance_label)
        self.status = QLabel("Return to Arena's home screen to read your collection and wildcard balances.")
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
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
        layout.addWidget(self.table, 1)
        self.details = QLabel("")
        self.details.setWordWrap(True)
        self.details.setTextFormat(Qt.PlainText)
        layout.addWidget(self.details)
        self.paste = QTextEdit()
        self.paste.setPlaceholderText(
            "Paste an Arena deck export from your chosen source here to check its cost."
        )
        self.paste.setMaximumHeight(100)
        layout.addWidget(self.paste)
        self.check_button = QPushButton("Check pasted deck against my collection")
        self.check_button.clicked.connect(self._check_pasted)
        layout.addWidget(self.check_button)
        self.adapt_summary = QLabel("")
        self.adapt_summary.setWordWrap(True)
        self.adapt_summary.hide()
        layout.addWidget(self.adapt_summary)
        adapt_actions = QHBoxLayout()
        self.copy_adapted_button = QPushButton("Copy Adapted Export")
        self.copy_adapted_button.clicked.connect(self._copy_adapted)
        self.copy_adapted_button.hide()
        self.create_adapted_button = QPushButton("Create Adapted in Arena")
        self.create_adapted_button.clicked.connect(self._create_adapted_in_arena)
        self.create_adapted_button.hide()
        adapt_actions.addWidget(self.copy_adapted_button)
        adapt_actions.addWidget(self.create_adapted_button)
        adapt_actions.addStretch(1)
        layout.addLayout(adapt_actions)
        footer = QHBoxLayout()
        self.source_button = QPushButton("View selected source ↗")
        self.source_button.clicked.connect(self._open_source)
        self.adapt_button = QPushButton("Adapt to My Collection (0 WC)")
        self.adapt_button.setToolTip(
            "Replace unowned cards in the selected list with owned same-role alternatives"
        )
        self.adapt_button.clicked.connect(self._adapt_selected)
        self.create_arena_button = QPushButton("Create deck in Arena")
        self.create_arena_button.setToolTip(
            "Create this deck directly in Arena via the bridge (never spends wildcards automatically)"
        )
        self.create_arena_button.clicked.connect(self._create_in_arena)
        self.copy_button = QPushButton("Copy deck for Arena import")
        self.copy_button.clicked.connect(self._copy)
        close = QPushButton("Close")
        close.clicked.connect(self.close)
        for widget in (
            self.source_button,
            self.adapt_button,
            self.create_arena_button,
            self.copy_button,
            close,
        ):
            footer.addWidget(widget)
        layout.addLayout(footer)
        self._collection_connected = False
        self._deck_op_connected = False
        if session is not None:
            col_sig = getattr(session, "collectionChanged", None)
            if col_sig is not None and hasattr(col_sig, "connect"):
                col_sig.connect(self._on_collection)
                self._collection_connected = True
            deck_op_sig = getattr(session, "deckOpResult", None)
            if deck_op_sig is not None and hasattr(deck_op_sig, "connect"):
                deck_op_sig.connect(self._on_deck_op)
                self._deck_op_connected = True
        self._select()

    def _disconnect_signals(self):
        if self._session is not None and getattr(self, "_collection_connected", False):
            col_sig = getattr(self._session, "collectionChanged", None)
            if col_sig is not None and hasattr(col_sig, "disconnect"):
                try:
                    col_sig.disconnect(self._on_collection)
                except (RuntimeError, TypeError):
                    pass
            self._collection_connected = False
        if self._session is not None and getattr(self, "_deck_op_connected", False):
            deck_op_sig = getattr(self._session, "deckOpResult", None)
            if deck_op_sig is not None and hasattr(deck_op_sig, "disconnect"):
                try:
                    deck_op_sig.disconnect(self._on_deck_op)
                except (RuntimeError, TypeError):
                    pass
            self._deck_op_connected = False

    def closeEvent(self, event):
        self._disconnect_signals()
        super().closeEvent(event)

    def done(self, result):
        self._disconnect_signals()
        super().done(result)

    def _on_deck_op(self, payload: dict):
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
                msg += f" ({missing} missing copies — review or craft in Arena. No wildcards spent automatically.)"
            self.status.setText(msg)
        else:
            export_text = str(payload.get("export_text") or "")
            if export_text:
                QApplication.clipboard().setText(export_text)
            reason = str(payload.get("reason") or "").strip()
            suffix = f" ({reason})" if reason else ""
            self.status.setText(f"Copied '{name}' to clipboard{suffix} — in Arena, open Decks → Import.")

    def set_target_format(self, target_format: str) -> None:
        """Pre-select the format filter (e.g. 'brawl', 'Historic_Ladder', 'standard')."""
        from arenamcp.between_match_coach import format_bucket_for_event

        raw = str(target_format or "").strip()
        if not raw:
            return
        key = format_bucket_for_event(raw) or raw.lower()
        if "brawl" in key:
            key = "brawl"
        elif "pioneer" in key or "explorer" in key:
            key = "explorer"
        idx = self.format_filter.findData(key)
        if idx >= 0:
            self.format_filter.setCurrentIndex(idx)

    def refresh(self):
        if self._session is None or self._worker is not None:
            return
        self.refresh_button.setEnabled(False)
        self.browse_button.setEnabled(False)
        self.check_button.setEnabled(False)
        self.status.setText("Reading collection… Arena must be at its home screen.")
        self._session.request_collection()

    def browse_without_collection(self):
        """Load metagame decks immediately using cached or empty collection (works even mid-match)."""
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

    def _on_collection(self, payload):
        if self.refresh_button.isEnabled() or self._worker is not None:
            return
        if payload.get("ok") is not True:
            self.refresh_button.setEnabled(True)
            self.browse_button.setEnabled(True)
            self.check_button.setEnabled(True)
            self.status.setText(
                f"Collection unavailable: {payload.get('error', 'return to Arena home and retry')}. "
                "Click 'Browse decks now' to view lists without collection discounts."
            )
            return
        self._collection = {int(k): int(v) for k, v in (payload.get("cards") or {}).items()}
        self._wildcards = dict(payload.get("wildcards") or {})
        balance_summary = ", ".join(f"{int(self._wildcards.get(r) or 0)} {r}" for r in RARITIES)
        self.balance_label.setText(f"Your wildcard balance: {balance_summary}")
        self.status.setText("Finding source decklists and comparing your cards…")
        self._worker = _LoadDecks(self._collection, self._wildcards)
        self._worker.result.ready.connect(self._loaded)
        QThreadPool.globalInstance().start(self._worker)

    def _loaded(self, candidates, error):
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

    def _use_bo1(self, deck: dict) -> bool:
        return self.list_scope.currentIndex() == 0 and "bo1_cost" in deck and "bo1_export" in deck

    def _active_cost(self, deck: dict) -> dict:
        return deck["bo1_cost"] if self._use_bo1(deck) else deck["cost"]

    def _active_export(self, deck: dict) -> str:
        raw = str(deck["bo1_export"] if self._use_bo1(deck) else deck["export"]).strip()
        name = " ".join(str(deck.get("name") or "").split())[:80]
        if name and raw and not raw.casefold().startswith("about\n"):
            return f"About\nName {name}\n\n{raw}"
        return raw

    def _shortfall_for(self, cost: dict) -> dict[str, int]:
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

    def _active_order_key(self, deck: dict) -> tuple:
        return cost_order_key({"cost": self._active_cost(deck), "source_rank": deck.get("source_rank", 999)})

    def _matches_mode(self, deck: dict, mode: int) -> bool:
        if mode == 2:
            return True
        cost = self._active_cost(deck)
        if mode == 0:
            return bool(cost.get("owned"))
        if mode == 1:
            return bool(cost.get("affordable"))
        # Mode 3: Close to affordable (<= 4 total extra wildcards needed, no unresolved cards)
        if cost.get("unknown"):
            return False
        if cost.get("affordable"):
            return True
        short = self._shortfall_for(cost)
        return bool(short) and sum(short.values()) <= 4

    def _render(self):
        mode = self.mode.currentIndex()
        fmt = self.format_filter.currentData() if hasattr(self, "format_filter") else "all"
        src = self.source_filter.currentData() if hasattr(self, "source_filter") else "all"

        def _matches_source(deck: dict) -> bool:
            if src == "all":
                return True
            site = str(deck.get("source_site") or "").strip().lower()
            if site:
                return site.replace(" ", "") == src.replace(" ", "")
            return src in str(deck.get("source") or "").lower()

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
            # Never show an empty table: when no candidate fits the filter,
            # show every candidate nearest first (fewest wildcards to craft)
            # and say so, instead of leaving the customer with nothing.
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
            if cost["unknown"]:
                price += " · unresolved cards"
            arena = deck.get("arena")
            unit = {"fleet": "matches", "local": "games"}.get(deck.get("arena_sample"), "results")
            arena_text = f"{arena['games']} {unit} · {arena['win_rate']:.0%} win rate" if arena else "—"
            for col, text in enumerate(
                [
                    f"{deck.get('source_rank', '—')}. {deck['name']}",
                    deck.get("meta_share") or ("Budget list" if deck.get("budget") else "Not supplied"),
                    str(sum(cost["missing"].values())),
                    price,
                    arena_text,
                    deck["source"] + "\n" + (deck.get("checked_at") or "Local entry")[:10],
                ]
            ):
                item = QTableWidgetItem(text)
                item.setToolTip(text)
                self.table.setItem(row, col, item)
        self.table.resizeRowsToContents()
        if fallback:
            self.status.setText(
                f"0 decks match '{self.mode.currentText()}' — No candidate fits this filter yet; "
                f"showing all {len(self._visible)} candidates nearest first (fewest wildcards to craft)."
            )
        else:
            count_word = "deck matches" if len(self._visible) == 1 else "decks match"
            total_pool = len(pool)
            of_total = f" of {total_pool}" if total_pool > len(self._visible) else ""
            self.status.setText(
                f"{len(self._visible)}{of_total} {count_word} this filter. "
                "Try Close or All candidates, or paste another deck."
            )
        if self._source_warning:
            self.status.setText(self.status.text() + "\n" + self._source_warning)
        self._select()

    def _selected(self):
        row = self.table.currentRow()
        return self._visible[row] if 0 <= row < len(self._visible) else None

    def _select(self):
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
                f"Source: {deck['source']}.",
                f"Checked: {deck.get('checked_at', 'locally')}.",
            ]
            if self._use_bo1(deck):
                parts.append("Scope: Best-of-1 main deck (sideboard omitted).")
            arena = deck.get("arena")
            if arena:
                source, unit = {
                    "fleet": ("Shared fleet", "matches"),
                    "local": ("This machine", "games"),
                }.get(deck.get("arena_sample"), ("Recorded autopilot", "results"))
                parts.append(
                    f"{source}: {arena['games']} autopilot {unit} with this archetype, "
                    f"{arena['win_rate']:.0%} win rate."
                )
            if cost.get("affordable") is False:
                short = self._shortfall_for(cost)
                if short:
                    parts.append(
                        "Not enough wildcards: short " + ", ".join(f"{n} {r}" for r, n in short.items()) + "."
                    )
                else:
                    parts.append("Not enough wildcards for this list under your current balance.")
            parts.append("Arena verifies format legality and final wildcard cost at import.")
            if cost["unknown"]:
                parts.append("Unresolved: " + ", ".join(cost["unknown"]))
            text = " ".join(parts)
        else:
            text = "Select a deck to review its source and cost."
        self.details.setText(text)

    def _check_pasted(self):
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
        deck["source"] = "User-provided export; performance statistics not supplied"
        self._checking_paste = True
        self.refresh_button.setEnabled(False)
        self.check_button.setEnabled(False)
        self.status.setText("Checking the pasted deck against your collection…")
        self._worker = _LoadDecks(self._collection, self._wildcards, deck)
        self._worker.result.ready.connect(self._loaded)
        QThreadPool.globalInstance().start(self._worker)

    def _open_source(self):
        deck = self._selected()
        if deck and deck.get("url"):
            open_url(deck["url"])

    def _adapt_selected(self):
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
        self.adapt_button.setEnabled(False)
        self.status.setText(f"Adapting '{adapt_input['name']}' to your collection (0 WC)…")
        self._adapt_worker = _AdaptDeck(
            adapt_input,
            format_name=adapt_input["format"],
            collection=self._collection or {},
            wildcards=self._wildcards or {},
        )
        self._adapt_worker.result.ready.connect(self._on_adapted)
        QThreadPool.globalInstance().start(self._adapt_worker)

    def _on_adapted(self, res: dict):
        self._adapt_worker = None
        self.adapt_button.setEnabled(self._selected() is not None)
        if not res or (not res.get("export_text") and res.get("error")):
            self.status.setText(f"Could not adapt deck: {res.get('error') or 'unknown error'}")
            return
        self._adapted_result = dict(res)
        swaps = res.get("swaps") or []
        legality = res.get("legality") or {}
        leg_text = "Legal" if legality.get("legal") else f"Issues: {', '.join(legality.get('issues') or [])}"
        wc_delta = res.get("wildcard_delta") or {}
        spend = wc_delta.get("spend") or {}
        wc_text = (
            "0 WC (Owned)"
            if wc_delta.get("owned") or not spend
            else ", ".join(f"{v} {k}" for k, v in spend.items() if v)
        )
        name = str(res.get("name") or "Adapted Deck")
        self.adapt_summary.setText(f"Adapted: {name} · {len(swaps)} swap(s) · {wc_text} · {leg_text}")
        self.adapt_summary.show()
        self.copy_adapted_button.setVisible(bool(res.get("export_text")))
        can_import = self._session is not None and hasattr(self._session, "request_import_synced_deck")
        self.create_adapted_button.setVisible(bool(res.get("piles")) and can_import)
        self.status.setText(
            f"Adapted '{name}' ({len(swaps)} swap(s), {wc_text}). Copy or send to Arena below."
        )

    def _copy_adapted(self):
        if not self._adapted_result:
            return
        export_text = str(self._adapted_result.get("export_text") or "").strip()
        name = " ".join(str(self._adapted_result.get("name") or "Adapted Deck").split())[:80]
        if export_text and not export_text.casefold().startswith("about\n"):
            export_text = f"About\nName {name}\n\n{export_text}"
        if export_text:
            QApplication.clipboard().setText(export_text)
            self.status.setText(
                f"Copied adapted '{name}' for Arena import (0 wildcards spent automatically)."
            )

    def _create_adapted_in_arena(self):
        if not self._adapted_result or self._session is None:
            return
        if not hasattr(self._session, "request_import_synced_deck"):
            return
        piles = self._adapted_result.get("piles") or {}
        name = str(self._adapted_result.get("name") or "Adapted Deck")
        payload = {
            "id": "",
            "name": name,
            "format": str(self._adapted_result.get("format_key") or "standard").lower(),
            "main": [
                {"count": int(c["count"]), "name": str(c.get("name") or "")}
                for c in (piles.get("main") or [])
                if c.get("name")
            ],
            "sideboard": [
                {"count": int(c["count"]), "name": str(c.get("name") or "")}
                for c in (piles.get("sideboard") or [])
                if c.get("name")
            ],
            "commander": [
                {"count": int(c["count"]), "name": str(c.get("name") or "")}
                for c in (piles.get("command_zone") or [])
                if c.get("name")
            ],
            "companion": [
                {"count": int(c["count"]), "name": str(c.get("name") or "")}
                for c in (piles.get("companions") or [])
                if c.get("name")
            ],
        }
        self._session.request_import_synced_deck(payload)
        self.status.setText(
            f"Sending adapted '{name}' to Arena via bridge (no wildcards spent automatically)…"
        )

    def _create_in_arena(self):
        deck = self._selected()
        if not deck or self._session is None or not hasattr(self._session, "request_import_synced_deck"):
            return
        export_text = self._active_export(deck)
        parsed = split_export(export_text)

        def _rows(lines: list[str]) -> list[dict]:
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
            f"Sending '{payload['name']}' to Arena via bridge (Arena must be at home screen; no wildcards spent automatically)…"
        )

    def _copy(self):
        deck = self._selected()
        if deck:
            QApplication.clipboard().setText(self._active_export(deck))
            cost = self._active_cost(deck)
            if cost.get("affordable") is False:
                short = self._shortfall_for(cost)
                short_text = (
                    "short " + ", ".join(f"{n} {r}" for r, n in short.items()) if short else "exceeds balance"
                )
                bo1_hint = (
                    " or switch to Best-of-1" if (not self._use_bo1(deck) and "bo1_export" in deck) else ""
                )
                self.status.setText(
                    f"Deck copied — NOT ENOUGH WILDCARDS ({short_text}). "
                    f"Arena Craft All will fail unless you have those wildcards{bo1_hint}. "
                    "No wildcards have been spent by Coach."
                )
            else:
                self.status.setText(
                    "Deck copied. In Arena, open Decks → Import. Review the list and any missing cards; "
                    "use Craft All only if you accept Arena's wildcard cost. No wildcards have been spent by Coach."
                )
