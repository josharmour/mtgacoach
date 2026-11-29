"""Verify desktop session recaps are removed and never block window close."""

from __future__ import annotations

import importlib.util
import json
from unittest.mock import Mock


def test_session_recap_modules_and_main_window_hooks_removed(qapp, monkeypatch, tmp_path):
    assert importlib.util.find_spec("arenamcp.session_recap") is None
    assert importlib.util.find_spec("arenamcp.desktop.session_recap") is None
    assert importlib.util.find_spec("arenamcp.session_review") is None

    home = tmp_path / "home"
    dot_arenamcp = home / ".arenamcp"
    dot_arenamcp.mkdir(parents=True)
    (dot_arenamcp / "session_recaps.json").write_text(
        json.dumps({"pending": [{"id": "review:a,b,c", "text": "old recap", "actions": []}]}),
        encoding="utf-8",
    )
    (dot_arenamcp / "loss_streak_reviews.json").write_text(
        json.dumps(
            {
                "version": 1,
                "jobs": {
                    "job1": {
                        "status": "complete",
                        "matches": ["a", "b", "c"],
                        "report": {
                            "matches": ["a", "b", "c"],
                            "recommendation": "Review",
                            "analysis": "",
                        },
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr("pathlib.Path.home", lambda: home)

    from arenamcp.desktop import main_window
    from arenamcp.desktop.repair_tab import RepairTab

    monkeypatch.setattr(main_window.MainWindow, "_start_session", lambda self: None)
    monkeypatch.setattr(main_window, "WatchdogPingBridge", None)
    monkeypatch.setattr(RepairTab, "run_checks", Mock())

    window = main_window.MainWindow()
    try:
        assert not hasattr(window, "_session_recap")
        window.close()
        assert window._closed is True
    finally:
        window.deleteLater()
