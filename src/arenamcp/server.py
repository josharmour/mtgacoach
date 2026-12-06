"""Read-only FastMCP server exposing live MTGA Player.log game & draft state."""

from __future__ import annotations

import json
import logging
from typing import Any

from mcp.server.fastmcp import FastMCP

from arenamcp.card_db import get_card_database
from arenamcp.draftstate import DraftState, create_draft_handler
from arenamcp.gamestate import GameState, create_game_state_handler
from arenamcp.parser import LogParser
from arenamcp.watcher import MTGALogWatcher

logger = logging.getLogger(__name__)

mcp = FastMCP("mtga-coach-open")

game_state = GameState()
draft_state = DraftState()
parser = LogParser()
parser.register_handler("GreToClientEvent", create_game_state_handler(game_state))
parser.register_handler("GameStateMessage", create_game_state_handler(game_state))
parser.register_handler("MulliganReq", create_game_state_handler(game_state))
parser.register_handler("MatchGameRoomStateChangedEvent", create_game_state_handler(game_state))
_draft_handler = create_draft_handler(draft_state)
for _ev in (
    "Draft.Notify",
    "DraftPack",
    "CardsInPack",
    "DraftStatus",
    "BotDraft_DraftPick",
    "Draft.MakeHumanDraftPick",
    "Event_PlayerDraftMakePick",
    "EventName",
):
    parser.register_handler(_ev, lambda p, _ev=_ev: _draft_handler(_ev, p))

_watcher: MTGALogWatcher | None = None


def _ensure_started() -> None:
    global _watcher
    if _watcher is None:
        _watcher = MTGALogWatcher(callback=parser.process_chunk)
        _watcher.start()


@mcp.tool()
def get_game_state() -> dict[str, Any]:
    """Return the current MTG Arena match snapshot parsed from Player.log."""
    _ensure_started()
    return game_state.get_snapshot()


@mcp.tool()
def get_hand() -> list[dict[str, Any]]:
    """Return cards currently in your hand."""
    _ensure_started()
    return game_state.get_snapshot()["you"]["hand"]


@mcp.tool()
def get_battlefield() -> dict[str, list[dict[str, Any]]]:
    """Return permanents on your and your opponent's battlefield."""
    _ensure_started()
    snap = game_state.get_snapshot()
    return {
        "you": snap["you"]["battlefield"],
        "opponent": snap["opponent"]["battlefield"],
    }


@mcp.tool()
def get_draft_pack() -> dict[str, Any]:
    """Return the active MTGA draft pack and already-picked cards."""
    _ensure_started()
    return {
        "active": draft_state.is_active,
        "set_code": draft_state.set_code,
        "pack_number": draft_state.pack_number,
        "pick_number": draft_state.pick_number,
        "current_pack": list(draft_state.current_pack),
        "picked_cards": list(draft_state.picked_cards),
    }


@mcp.tool()
def get_card_info(grp_id: int) -> str:
    """Look up card metadata by Arena grpId."""
    info = get_card_database().get_card(int(grp_id))
    if not info:
        return json.dumps({"grp_id": grp_id, "found": False})
    return json.dumps(
        {
            "grp_id": grp_id,
            "found": True,
            "name": getattr(info, "name", ""),
            "type_line": getattr(info, "type_line", ""),
            "oracle_text": getattr(info, "oracle_text", ""),
        }
    )


def main() -> None:
    _ensure_started()
    mcp.run()


if __name__ == "__main__":
    main()
