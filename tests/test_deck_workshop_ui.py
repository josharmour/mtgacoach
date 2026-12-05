"""UI tests for Deck Builder v2: DecksTab hub, DeckDetailWorkspace, BuildDeckStudio, and DeckBuilderDialog adapt."""

from __future__ import annotations

from typing import Any

import pytest

pytest.importorskip("PySide6")

from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtWidgets import QApplication, QMessageBox

from arenamcp.deck_lineage import record_deck_revision
from arenamcp.desktop import deck_editor
from arenamcp.desktop.build_deck_studio import BuildDeckStudio
from arenamcp.desktop.deck_builder import DeckBuilderDialog
from arenamcp.desktop.deck_detail_workspace import DeckDetailWorkspace
from arenamcp.desktop.decks_tab import DecksTab
from arenamcp.limited_builder_view import LimitedBuilderWidget


class _FakeCardInfo:
    def __init__(
        self,
        name: str,
        *,
        arena_id: int,
        type_line: str = "",
        cmc: float = 2.0,
        colors: list[str] | None = None,
        color_identity: list[str] | None = None,
        rarity: str = "rare",
        oracle_text: str = "",
        legalities: dict[str, str] | None = None,
    ) -> None:
        self.name = name
        self.arena_id = arena_id
        self.type_line = type_line
        self.cmc = cmc
        self.colors = list(colors or [])
        self.color_identity = list(color_identity if color_identity is not None else self.colors)
        self.rarity = rarity
        self.oracle_text = oracle_text
        self.legalities = dict(legalities or {"standard": "legal", "brawl": "legal"})
        self.source = "scryfall"


class _FakeCardDB:
    def __init__(self) -> None:
        self.cards: dict[int, _FakeCardInfo] = {
            1: _FakeCardInfo(
                "Minsc & Boo, Timeless Heroes",
                arena_id=1,
                type_line="Legendary Planeswalker — Minsc",
                cmc=4,
                colors=["R", "G"],
                color_identity=["R", "G"],
                rarity="mythic",
                oracle_text="Create Boo, a legendary 1/1 red Hamster creature token with trample.",
            ),
            2: _FakeCardInfo(
                "Ruby, Daring Tracker",
                arena_id=2,
                type_line="Legendary Creature — Human Scout",
                cmc=2,
                colors=["R", "G"],
                color_identity=["R", "G"],
                rarity="uncommon",
                oracle_text="{T}: Add {R} or {G}.",
            ),
            3: _FakeCardInfo(
                "Lightning Bolt",
                arena_id=3,
                type_line="Instant",
                cmc=1,
                colors=["R"],
                color_identity=["R"],
                rarity="rare",
                oracle_text="Lightning Bolt deals 3 damage to any target.",
            ),
            4: _FakeCardInfo(
                "Llanowar Elves",
                arena_id=4,
                type_line="Creature — Elf Druid",
                cmc=1,
                colors=["G"],
                color_identity=["G"],
                rarity="common",
                oracle_text="{T}: Add {G}.",
            ),
            5: _FakeCardInfo(
                "Questing Beast",
                arena_id=5,
                type_line="Legendary Creature — Beast",
                cmc=4,
                colors=["G"],
                color_identity=["G"],
                rarity="mythic",
                oracle_text="Vigilance, deathtouch, haste",
            ),
            6: _FakeCardInfo(
                "Abrade",
                arena_id=6,
                type_line="Instant",
                cmc=2,
                colors=["R"],
                color_identity=["R"],
                rarity="common",
                oracle_text="Abrade deals 3 damage to target creature.",
            ),
            7: _FakeCardInfo(
                "Forest",
                arena_id=7,
                type_line="Basic Land — Forest",
                cmc=0,
                colors=[],
                color_identity=["G"],
                rarity="common",
            ),
            8: _FakeCardInfo(
                "Mountain",
                arena_id=8,
                type_line="Basic Land — Mountain",
                cmc=0,
                colors=[],
                color_identity=["R"],
                rarity="common",
            ),
            9: _FakeCardInfo(
                "Ragavan, Nimble Pilferer",
                arena_id=9,
                type_line="Legendary Creature — Monkey Pirate",
                cmc=1,
                colors=["R"],
                color_identity=["R"],
                rarity="mythic",
            ),
            10: _FakeCardInfo(
                "Shock",
                arena_id=10,
                type_line="Instant",
                cmc=1,
                colors=["R"],
                color_identity=["R"],
                rarity="common",
                oracle_text="Shock deals 2 damage to any target.",
            ),
        }

    def all_cards(self) -> list[_FakeCardInfo]:
        return list(self.cards.values())

    def get_card_by_arena_id(self, grp_id: int) -> _FakeCardInfo | None:
        return self.cards.get(int(grp_id))

    def get_card_by_name(self, name: str) -> _FakeCardInfo | None:
        want = str(name or "").strip().lower()
        for info in self.cards.values():
            if info.name.lower() == want:
                return info
        return None


class _WorkshopSession(QObject):
    deckListChanged = Signal(list, str)
    deckAnalysisChanged = Signal(dict)
    collectionChanged = Signal(dict)
    deckOpResult = Signal(dict)
    deckTuneChanged = Signal(dict)
    deckBrewChanged = Signal(dict)

    def __init__(self, *, running: bool = True) -> None:
        super().__init__()
        self._running = running
        self.requests: list[tuple[Any, ...]] = []

    @property
    def is_running(self) -> bool:
        return self._running

    def set_auto_queue(self, enabled: bool) -> None:
        self.requests.append(("auto_queue", enabled))

    def request_deck_list(self) -> None:
        self.requests.append(("list",))

    def request_collection(self) -> None:
        self.requests.append(("collection",))

    def request_update_deck(self, deck_id: str, piles: dict[str, Any], *, changes_summary: str = "") -> None:
        self.requests.append(("update", deck_id, piles, changes_summary))

    def request_create_deck(self, source_deck_id: str, name: str) -> None:
        self.requests.append(("create", source_deck_id, name))

    def request_craft(self, cards: list[dict[str, Any]]) -> None:
        self.requests.append(("craft", cards))

    def request_import_synced_deck(self, deck: dict[str, Any]) -> None:
        self.requests.append(("import_synced", deck))

    def request_brew_deck(self, seed_cards: list[str], **kwargs: Any) -> None:
        self.requests.append(("brew", list(seed_cards), kwargs))

    def request_adapt_deck(self, deck: dict[str, Any], **kwargs: Any) -> None:
        self.requests.append(("adapt", deck, kwargs))

    def analyze_deck(self, deck_id: str, *, refresh: bool = False) -> None:
        self.requests.append(("analyze", deck_id, refresh))

    def analyze_all_decks(self) -> None:
        self.requests.append(("all",))


@pytest.fixture(autouse=True)
def _fake_db(monkeypatch):
    db = _FakeCardDB()
    monkeypatch.setattr(deck_editor, "_card_db", db)
    return db


def _brawl_deck(
    *,
    deck_id: str = "d-minsc",
    name: str = "Minsc & Boo Gruul",
    commander_id: int = 1,
    extra_id: int = 2,
) -> dict[str, Any]:
    return {
        "deck_id": deck_id,
        "name": name,
        "format": "Brawl_Ladder",
        "cards": 100,
        "complete": True,
        "source": "bridge",
        "identity": f"id-{deck_id}-{commander_id}",
        "command_zone": [{"grp_id": commander_id, "count": 1}],
        "main": [
            {"grp_id": extra_id, "count": 1},
            {"grp_id": 3, "count": 1},
            {"grp_id": 4, "count": 1},
            {"grp_id": 5, "count": 1},
            {"grp_id": 6, "count": 1},
            {"grp_id": 7, "count": 48},
            {"grp_id": 8, "count": 46},
        ],
        "sideboard": [],
        "companions": [],
        "wins": 5,
        "losses": 8,
        "strategy": {"status": "none"},
    }


def test_banlist_alert_banner_and_legality_column_for_minsc_and_boo(qapp, monkeypatch):
    monkeypatch.setattr("PySide6.QtWidgets.QApplication.platformName", lambda: "offscreen")
    session = _WorkshopSession()
    tab = DecksTab(session=session)

    minsc = _brawl_deck(deck_id="d-minsc", name="Minsc & Boo Gruul", commander_id=1, extra_id=2)
    ruby = _brawl_deck(deck_id="d-ruby", name="Ruby Gruul", commander_id=2, extra_id=10)
    tab.set_decks([minsc, ruby])

    assert tab.hub_tabs.count() == 2
    assert tab.hub_tabs.tabText(0) == "My Decks"
    assert tab.hub_tabs.tabText(1) == "Build a Deck"

    assert not tab.banlist_alert_banner.isHidden()
    assert "Minsc &amp; Boo" in tab.banlist_alert_label.text()
    assert tab._table.item(0, 6).text() == "Banned Commander"
    assert tab._table.item(1, 6).text() == "Legal"

    # Clicking Show Modifications on the banlist banner opens the embedded workspace (no modal)
    tab.banlist_fix_btn.click()
    assert tab.selected_deck_id() == "d-minsc"
    assert tab._editor is tab._detail_workspace
    assert tab._detail_workspace.tabs.currentIndex() == 0

    # Control: when only Ruby is present, the banlist banner stays hidden
    tab.set_decks([ruby])
    assert tab.banlist_alert_banner.isHidden()
    tab.close()


def test_pending_web_decks_strip_in_my_decks(qapp, monkeypatch):
    monkeypatch.setattr("PySide6.QtWidgets.QApplication.platformName", lambda: "offscreen")
    from arenamcp import cloud_sync

    pending = [
        {
            "id": "web-1",
            "name": "Gruul Web Brew",
            "format": "Standard",
            "main": [{"count": 4, "name": "Lightning Bolt"}, {"count": 56, "name": "Mountain"}],
            "sideboard": [],
            "commander": [],
            "companion": [],
        }
    ]
    monkeypatch.setattr(cloud_sync, "fetch_pending_arena_decks", lambda: pending)

    session = _WorkshopSession()
    tab = DecksTab(session=session)
    assert tab.pending_web_frame.isHidden()

    tab.set_pending_web_decks(pending)
    assert not tab.pending_web_frame.isHidden()
    assert "Gruul Web Brew" in tab.pending_web_label.text()

    tab.pending_copy_btn.click()
    clip = QApplication.clipboard().text()
    assert clip.startswith("About\nName Gruul Web Brew\n\n")

    tab.pending_send_btn.click()
    assert session.requests[-1] == ("import_synced", pending[0])

    # Control: clearing pending decks hides the strip again
    tab.set_pending_web_decks([])
    assert tab.pending_web_frame.isHidden()
    tab.close()


def test_embedded_deck_detail_workspace_tabs_modifications_and_inplace_save(qapp, tmp_path, monkeypatch):
    monkeypatch.setattr("PySide6.QtWidgets.QApplication.platformName", lambda: "offscreen")
    lineage_file = tmp_path / "deck_lineage.json"
    record_deck_revision(
        "d-minsc",
        "old-ident",
        "new-ident",
        label="Minsc & Boo Gruul",
        changes_summary="Swap Commander",
        path=lineage_file,
    )
    records = [
        {"deck_identity": "old-ident", "result": "loss", "deck_name": "Minsc & Boo Gruul"},
        {"deck_identity": "old-ident", "result": "loss", "deck_name": "Minsc & Boo Gruul"},
        {"deck_identity": "old-ident", "result": "win", "deck_name": "Minsc & Boo Gruul"},
        {"deck_identity": "new-ident", "result": "win", "deck_name": "Minsc & Boo Gruul"},
        {"deck_identity": "new-ident", "result": "win", "deck_name": "Minsc & Boo Gruul"},
    ]

    deck = _brawl_deck(deck_id="d-minsc", name="Minsc & Boo Gruul", commander_id=1, extra_id=2)
    deck["identity"] = "new-ident"
    deck["lineage_path"] = lineage_file
    deck["match_records"] = records

    session = _WorkshopSession()
    ws = DeckDetailWorkspace(session=session)
    ws.load_deck(
        deck,
        collection={1: 1, 2: 1, 3: 1, 4: 1, 6: 1, 7: 48, 8: 46, 10: 1},  # missing #5 Questing Beast (mythic)
        wildcards={"common": 4, "uncommon": 4, "rare": 2, "mythic": 1},
    )

    assert ws.tabs.count() == 3
    assert ws.tabs.tabText(0) == "Overview && Modifications"
    assert ws.tabs.tabText(1) == "Cards && Legality"
    assert ws.tabs.tabText(2) == "How to Pilot"

    # Header shows revision progression and last-5 form
    assert "Before tuning: 33% (1W-2L)" in ws._progression_label.text()
    assert "After tuning: 100% (2W-0L)" in ws._progression_label.text()
    assert "W" in ws._form_label.text() and "L" in ws._form_label.text()

    # Tab 1 shows 5 columns including Legality flag for banned commander
    assert ws._table.columnCount() == 5
    assert ws._table.item(0, 0).text() == "Minsc & Boo, Timeless Heroes"
    assert ws._table.item(0, 4).text() == "Banned (Commander)"

    # Tune changes render [Required], [Owned · 0 WC], [Optional +N rarity WC] & enforce mutually exclusive swap_commander
    ws.on_deck_tune(
        {
            "ok": True,
            "deck_id": "d-minsc",
            "diagnosis": "Commander is banned in Competitive Brawl.",
            "changes": [
                {
                    "kind": "swap_commander",
                    "pile": "command_zone",
                    "cut_card": "Minsc & Boo, Timeless Heroes",
                    "cut_grp_id": 1,
                    "add_card": "Ruby, Daring Tracker",
                    "add_grp_id": 2,
                    "count": 1,
                    "reason": "Legal RG commander from your 99.",
                    "owned": True,
                    "wildcard_cost": 0,
                    "source": "legality",
                    "default_checked": True,
                },
                {
                    "kind": "swap_commander",
                    "pile": "command_zone",
                    "cut_card": "Minsc & Boo, Timeless Heroes",
                    "cut_grp_id": 1,
                    "add_card": "Questing Beast",
                    "add_grp_id": 5,
                    "count": 1,
                    "reason": "Alternate commander.",
                    "owned": False,
                    "rarity": "mythic",
                    "wildcard_cost": 1,
                    "source": "legality",
                    "default_checked": False,
                },
                {
                    "kind": "swap",
                    "pile": "main",
                    "cut_card": "Abrade",
                    "cut_grp_id": 6,
                    "add_card": "Shock",
                    "add_grp_id": 10,
                    "count": 1,
                    "reason": "Cheaper 1-mana interaction.",
                    "owned": True,
                    "wildcard_cost": 0,
                    "source": "coach",
                    "default_checked": True,
                },
                {
                    "kind": "add",
                    "pile": "main",
                    "cut_card": "",
                    "cut_grp_id": 0,
                    "add_card": "Ragavan, Nimble Pilferer",
                    "add_grp_id": 9,
                    "count": 1,
                    "reason": "High-impact 1-drop.",
                    "owned": False,
                    "rarity": "mythic",
                    "wildcard_cost": 1,
                    "source": "coach",
                    "default_checked": False,
                },
            ],
        }
    )
    assert ws._tune_list.count() == 4
    assert "[Required]" in ws._tune_list.item(0).text()
    assert "[Owned · 0 WC]" in ws._tune_list.item(2).text()
    assert "[Optional +1 mythic WC]" in ws._tune_list.item(3).text()
    assert ws._tune_list.item(0).checkState() == Qt.Checked
    assert ws._tune_list.item(1).checkState() == Qt.Unchecked
    ws._tune_list.item(1).setCheckState(Qt.Checked)
    assert ws._tune_list.item(0).checkState() == Qt.Unchecked
    # Switch back to Ruby (0 WC) and apply locally + save in place with changes_summary
    ws._tune_list.item(0).setCheckState(Qt.Checked)
    assert ws._tune_list.item(1).checkState() == Qt.Unchecked

    ws._apply_checked_tune_changes()
    piles = ws.current_piles()
    assert piles["command_zone"] == [{"grp_id": 2, "count": 1}]
    ws._save()
    last_req = session.requests[-1]
    assert last_req[0] == "update" and last_req[1] == "d-minsc"
    assert "Swap Commander" in last_req[3]

    # Craft confirmation strictly gates wildcard spend
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **kw: QMessageBox.No)
    ws._confirm_craft()
    assert all(r[0] != "craft" for r in session.requests)
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **kw: QMessageBox.Yes)
    ws._confirm_craft()
    assert session.requests[-1] == ("craft", [{"grp_id": 5, "count": 1}])

    # Tab 2 How to Pilot buttons emit cleanly
    clicked_signals: list[str] = []
    ws.strategyRequested.connect(lambda: clicked_signals.append("strategy"))
    ws.rebuildRequested.connect(lambda: clicked_signals.append("rebuild"))
    ws.cardStudyRequested.connect(lambda: clicked_signals.append("study"))
    ws.set_strategy_actions(can_build=True, can_rebuild=True, can_study=True)
    ws.strategy_btn.click()
    ws.rebuild_btn.click()
    ws.card_study_btn.click()
    assert clicked_signals == ["strategy", "rebuild", "study"]

    ws.close()
    assert ws._tune_connected is False


def test_build_deck_studio_three_modes_banned_commander_and_shared_finish_bar(qapp, monkeypatch):
    monkeypatch.setattr("PySide6.QtWidgets.QApplication.platformName", lambda: "offscreen")
    session = _WorkshopSession(running=False)  # exercise local deterministic fallbacks cleanly
    studio = BuildDeckStudio(session=session)

    # 3 mode pills drive QStackedWidget
    assert studio.current_mode() == 0
    assert isinstance(studio.limited_view, LimitedBuilderWidget)
    studio.brew_mode_btn.click()
    assert studio.current_mode() == 1
    studio.limited_mode_btn.click()
    assert studio.current_mode() == 2

    # Mode 1: Banned commander in Competitive Brawl shows warning banner + 1-click fixes
    studio.brew_mode_btn.click()
    brew = studio.brew_view
    brew.set_collection_cache({2: 1, 3: 1, 4: 1, 6: 1, 7: 40, 8: 40}, {"common": 10, "uncommon": 10})
    comp_idx = brew.format_combo.findData("competitive_brawl")
    assert comp_idx >= 0
    brew.format_combo.setCurrentIndex(comp_idx)
    brew.seed_input_1.setText("Minsc & Boo, Timeless Heroes")
    # Trigger brew synchronously via on_brew_result after testing _collect_seeds preservation of commas
    assert brew._collect_seeds() == ["Minsc & Boo, Timeless Heroes"]

    from arenamcp.deck_brewery import brew_deck

    db = deck_editor._database()
    banned_res = brew_deck(
        ["Minsc & Boo, Timeless Heroes"],
        format_name="competitive_brawl",
        wildcard_budget="unlimited",
        card_db=db,
    )
    brew.on_brew_result(banned_res)
    assert not brew.banned_banner.isHidden()
    assert "Minsc &amp; Boo" in brew.banned_label.text()
    assert len(brew._swap_buttons) >= 1

    # Simulated 1-click Casual Brawl switch changes format to 'brawl'
    brew.on_brew_result(
        {
            "ok": True,
            "name": "Minsc & Boo Brawl",
            "format_key": "brawl",
            "format_label": "Brawl",
            "how_it_wins": "Hamster pressure with Gruul ramp.",
            "piles": {
                "command_zone": [{"grp_id": 1, "count": 1, "name": "Minsc & Boo, Timeless Heroes"}],
                "main": [
                    {"grp_id": 7, "count": 50, "name": "Forest"},
                    {"grp_id": 8, "count": 49, "name": "Mountain"},
                ],
                "sideboard": [],
                "companions": [],
            },
            "curve": {"0-1": 10, "2": 18, "3": 16, "4": 10, "5+": 8},
            "role_breakdown": {"Ramp": 8, "Threats": 18, "Interaction": 10, "Synergy": 26, "Lands": 37},
            "legality": {"legal": True, "format_key": "brawl", "format_label": "Brawl", "issues": []},
            "wildcard_delta": {
                "spend": {},
                "missing": {},
                "shortfall_wildcards": {},
                "owned": True,
                "affordable": True,
            },
            "export_text": "Commander\n1 Minsc & Boo, Timeless Heroes\n\nDeck\n50 Forest\n49 Mountain",
        }
    )
    assert brew.banned_banner.isHidden()
    assert not brew.finish_bar.isHidden()
    assert "Minsc &amp; Boo Brawl" in brew.finish_bar.name_label.text()
    assert "Mana curve" in brew.finish_bar.curve_label.text()
    assert "Ramp:" in brew.finish_bar.roles_label.text()
    assert "Threats:" in brew.finish_bar.roles_label.text()
    assert "Legal in Brawl" in brew.finish_bar.legality_label.text()
    assert "0 WC" in brew.finish_bar.wildcard_label.text()

    brew.finish_bar.copy_export_btn.click()
    copied = QApplication.clipboard().text()
    assert copied.startswith("About\nName Minsc & Boo Brawl\n\n")

    brew.finish_bar.create_arena_btn.click()
    assert session.requests[-1][0] == "import_synced"
    assert session.requests[-1][1]["name"] == "Minsc & Boo Brawl"

    # Mode 0: Adapt to My Collection dispatches session.request_adapt_deck when connected
    conn_session = _WorkshopSession(running=True)
    tab = DecksTab(session=conn_session)
    tab.open_builder(prefer_wildcard_filter=True, target_format="standard")
    assert tab.hub_tabs.currentIndex() == 1
    assert tab.build_studio.current_mode() == 0
    col_view = tab.build_studio.collection_view
    col_view._loaded(
        [
            {
                "name": "Red Deck",
                "format": "standard",
                "source": "Test",
                "source_rank": 1,
                "export": "Deck\n4 Lightning Bolt\n56 Mountain",
                "cost": {
                    "owned": False,
                    "affordable": True,
                    "missing": {"Lightning Bolt": 4},
                    "spend": {"rare": 4},
                    "unknown": [],
                },
            }
        ],
        "",
    )
    col_view.table.selectRow(0)
    col_view.adapt_button.click()
    assert conn_session.requests[-1][0] == "adapt"

    # Mode 2: Sealed & Draft embedding via DecksTab.open_limited_builder / load_limited_preview
    preview = {
        "event": "Sealed Test",
        "source": "sealed_eval",
        "options": [
            {
                "label": "RG Beatdown",
                "cards": [
                    {"name": "Mountain", "count": 17, "is_basic": True},
                    {"name": "Shock", "count": 23, "cost": "{R}"},
                ],
                "cuts": [],
                "basic_lands": {"R": 17},
            }
        ],
    }
    tab.open_limited_builder(preview)
    assert tab.hub_tabs.currentIndex() == 1
    assert tab.build_studio.current_mode() == 2
    assert tab.build_studio.limited_view.state is not None
    assert tab.build_studio.limited_view.state.event_name == "Sealed Test"
    tab.close()


def test_deck_builder_dialog_has_adapt_button(qapp, monkeypatch):
    monkeypatch.setattr("PySide6.QtWidgets.QApplication.platformName", lambda: "offscreen")
    session = _WorkshopSession()
    dlg = DeckBuilderDialog(session)
    dlg._collection = {6: 4, 8: 56}
    dlg._wildcards = {"common": 4, "uncommon": 2, "rare": 0, "mythic": 0}
    dlg._loaded(
        [
            {
                "name": "Net Burn",
                "format": "standard",
                "source": "Test",
                "source_rank": 1,
                "export": "Deck\n4 Lightning Bolt\n56 Mountain",
                "cost": {
                    "owned": False,
                    "affordable": False,
                    "missing": {"Lightning Bolt": 4},
                    "spend": {"rare": 4},
                    "unknown": [],
                },
            }
        ],
        "",
    )
    dlg.table.selectRow(0)
    assert dlg.adapt_button.isEnabled()

    # Verify _on_adapted renders summary and named About/Name clipboard export
    dlg._on_adapted(
        {
            "ok": True,
            "name": "Net Burn (Adapted)",
            "format_key": "standard",
            "swaps": [{"cut_card": "Lightning Bolt", "add_card": "Abrade", "count": 4}],
            "legality": {"legal": True, "issues": []},
            "wildcard_delta": {"owned": True, "spend": {}},
            "piles": {
                "main": [
                    {"grp_id": 6, "count": 4, "name": "Abrade"},
                    {"grp_id": 8, "count": 56, "name": "Mountain"},
                ],
                "sideboard": [],
                "command_zone": [],
                "companions": [],
            },
            "export_text": "Deck\n4 Abrade\n56 Mountain",
        }
    )
    assert not dlg.adapt_summary.isHidden()
    assert "Net Burn (Adapted)" in dlg.adapt_summary.text()
    dlg._copy_adapted()
    assert QApplication.clipboard().text().startswith("About\nName Net Burn (Adapted)\n\n")
    dlg.close()


def test_deck_detail_workspace_unloaded_collection_does_not_claim_all_missing(qapp, monkeypatch):
    monkeypatch.setattr("PySide6.QtWidgets.QApplication.platformName", lambda: "offscreen")
    deck = _brawl_deck(deck_id="d-nocol", name="Crucias Combo", commander_id=2, extra_id=1)
    ws = DeckDetailWorkspace(session=_WorkshopSession())
    try:
        ws.load_deck(deck, collection={})
        summary_txt = ws._summary.text()
        assert "collection not loaded (read at Arena home screen)" in summary_txt
        assert "missing from collection" not in summary_txt
        assert ws._craft_btn.text() == "Craft Missing…"
        assert not ws._craft_btn.isEnabled()
        assert ws._table.item(0, 3).text() == "—"
    finally:
        ws.close()
