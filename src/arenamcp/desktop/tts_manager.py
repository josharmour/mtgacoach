"""Lazy Kokoro subprocess TTS manager for MTGA Coach Open."""

from __future__ import annotations

import json
import logging
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

from PySide6.QtCore import QObject, Signal

from arenamcp.desktop.audio import AudioPlayback
from arenamcp.settings import get_settings

logger = logging.getLogger(__name__)


class TtsManager(QObject):
    """Spawns the isolated Kokoro worker on demand and plays rendered WAV clips."""

    ready = Signal(str, str)  # voice_id, voice_name
    statusLine = Signal(str)
    errorLine = Signal(str)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[str] | None = None
        self._reader_thread: threading.Thread | None = None
        self._generation = 0
        self._ready = False
        self._closing = False

    def _ensure_worker(self) -> bool:
        with self._lock:
            if self._closing:
                return False
            if self._proc is not None and self._proc.poll() is None:
                return True
            try:
                self._proc = subprocess.Popen(
                    [sys.executable, "-m", "arenamcp.desktop.tts_worker"],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    encoding="utf-8",
                    bufsize=1,
                )
            except Exception as exc:
                self.errorLine.emit(f"Could not start speech worker: {exc}")
                return False
            self._ready = False
            self._reader_thread = threading.Thread(
                target=self._read_loop, args=(self._proc,), daemon=True, name="open-tts-reader"
            )
            self._reader_thread.start()
            return True

    def _read_loop(self, proc: subprocess.Popen[str]) -> None:
        assert proc.stdout is not None
        for line in proc.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                msg: dict[str, Any] = json.loads(line)
            except json.JSONDecodeError:
                continue
            mtype = msg.get("type")
            if mtype == "ready":
                self._ready = True
                self.ready.emit(str(msg.get("voice_id") or ""), str(msg.get("voice_name") or ""))
                self.statusLine.emit(f"Voice ready ({msg.get('voice_name') or 'Kokoro'})")
            elif mtype == "rendered":
                gen = int(msg.get("generation") or 0)
                if gen == self._generation and not self._closing:
                    vol = float(get_settings().get("tts_volume", 0.85))
                    path = str(msg.get("path") or "")
                    if path:
                        AudioPlayback.play_file(path, volume=vol)
            elif mtype == "error":
                err = str(msg.get("message") or "Voice render error")
                self.errorLine.emit(err)

    def speak(self, text: str) -> None:
        s = get_settings()
        if not s.get("tts_enabled", True):
            return
        clean = " ".join((text or "").split()).strip()
        if not clean:
            return
        if not self._ensure_worker():
            return
        with self._lock:
            self._generation += 1
            payload = {
                "cmd": "render",
                "generation": self._generation,
                "text": clean,
                "voice_id": str(s.get("tts_voice") or "am_fenrir"),
                "speed": float(s.get("tts_speed", 1.05)),
            }
            if self._proc and self._proc.stdin and self._proc.poll() is None:
                try:
                    self._proc.stdin.write(json.dumps(payload) + "\n")
                    self._proc.stdin.flush()
                except OSError as exc:
                    logger.debug("TTS pipe write failed: %s", exc)

    def stop(self) -> None:
        with self._lock:
            self._generation += 1
        AudioPlayback.stop()

    def shutdown(self) -> None:
        self._closing = True
        AudioPlayback.stop()
        with self._lock:
            proc = self._proc
            self._proc = None
        if proc is not None and proc.poll() is None:
            try:
                if proc.stdin:
                    proc.stdin.write(json.dumps({"cmd": "shutdown"}) + "\n")
                    proc.stdin.flush()
                proc.wait(timeout=1.5)
            except Exception:
                proc.terminate()
        with self._lock:
            tmp_files = Path(".").glob("arenamcp_vol_*.wav")
            for _p in tmp_files:
                pass
