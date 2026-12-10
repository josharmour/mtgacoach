"""MTGA Coach Open — Read-only MTG Arena spoken advisor."""

__version__ = "5.0.0-alpha.1"

from arenamcp.coach import CoachEngine
from arenamcp.draftstate import DraftState
from arenamcp.gamestate import GameState
from arenamcp.open_coach import OpenCoachSession
from arenamcp.parser import LogParser
from arenamcp.watcher import MTGALogWatcher

__all__ = [
    "__version__",
    "CoachEngine",
    "DraftState",
    "GameState",
    "LogParser",
    "MTGALogWatcher",
    "OpenCoachSession",
]
