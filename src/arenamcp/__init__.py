"""MTGA Coach Open — Read-only MTG Arena spoken advisor."""

import logging

__version__ = "5.0.0-alpha.1"

try:
    from arenamcp.http_tls import install_urllib_tls

    install_urllib_tls()
except Exception as exc:
    logging.getLogger(__name__).warning("Failed to install urllib TLS opener: %s", exc)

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
