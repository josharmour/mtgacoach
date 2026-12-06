"""MTGA Coach Open — Read-only MTG Arena spoken advisor and MCP server."""

__version__ = "4.2.0"

from arenamcp.draftstate import DraftState
from arenamcp.gamestate import GameState
from arenamcp.parser import LogParser
from arenamcp.watcher import MTGALogWatcher

__all__ = [
    "__version__",
    "DraftState",
    "GameState",
    "LogParser",
    "MTGALogWatcher",
]
