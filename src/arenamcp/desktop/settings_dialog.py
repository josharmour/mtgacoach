"""Model, coaching, Kokoro voice, and optional MTGA Coach Pro trial / upgrade settings dialog."""

from __future__ import annotations

import webbrowser
from pathlib import Path

from PySide6.QtCore import QThread, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDoubleSpinBox,
    QFormLayout,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QRadioButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from arenamcp.desktop.visual_overlay import VisualOverlaySettingsWidget
from arenamcp.kokoro_voices import KOKORO_VOICES
from arenamcp.llm_backend import list_ollama_models
from arenamcp.settings import get_settings
from arenamcp.subscription import (
    SUBSCRIBE_URL,
    TRIAL_URL,
    check_subscription,
    download_pro_installer,
    launch_installer,
)


class _ProDownloadWorker(QThread):
    """Download the Pro installer in a background thread so the dialog stays responsive."""

    progress = Signal(int, object)
    finished_path = Signal(str)
    failed = Signal(str)

    def __init__(self, license_key: str, dest_dir: Path, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._key = license_key
        self._dest = dest_dir

    def run(self) -> None:
        try:
            installer = download_pro_installer(
                self._key,
                self._dest,
                progress_cb=lambda done, total: self.progress.emit(done, total),
            )
            self.finished_path.emit(str(installer))
        except Exception as exc:
            self.failed.emit(str(exc))


class SettingsDialog(QDialog):
    """Configure local Ollama/oMLX, coaching style, Kokoro voice, or MTGA Coach Pro hosted engine."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Model & Voice Settings")
        self.setMinimumWidth(560)
        self.resize(580, 720)
        self._settings = get_settings()
        self._download_worker: _ProDownloadWorker | None = None
        self._build_ui()
        self._load_values()

    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setSpacing(10)

        scroll = QScrollArea(self)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        body = QWidget()
        root = QVBoxLayout(body)
        root.setContentsMargins(0, 0, 4, 0)
        root.setSpacing(10)

        # Provider choice
        prov_box = QGroupBox("AI Model Provider")
        prov_layout = QVBoxLayout(prov_box)
        self.rb_ollama = QRadioButton(
            "Local Ollama / oMLX / llama.cpp (Free, Private — Runs on Your Machine)"
        )
        self.rb_patreon = QRadioButton("MTGA Coach Pro — Hosted Magic AI Engine (Free 7-Day Trial / Patreon)")
        prov_layout.addWidget(self.rb_ollama)
        prov_layout.addWidget(self.rb_patreon)
        root.addWidget(prov_box)

        # Ollama / local OpenAI-compatible server settings
        ollama_box = QGroupBox("Local Ollama / oMLX / llama.cpp")
        ollama_form = QFormLayout(ollama_box)
        self.ollama_url = QLineEdit()
        self.ollama_url.setPlaceholderText("http://localhost:11434/v1")
        ollama_form.addRow("Server URL:", self.ollama_url)

        self.local_api_key = QLineEdit()
        self.local_api_key.setEchoMode(QLineEdit.Password)
        self.local_api_key.setPlaceholderText("Optional (for llama.cpp / LM Studio / oMLX)")
        ollama_form.addRow("API Key (optional):", self.local_api_key)

        model_row = QHBoxLayout()
        self.ollama_model = QComboBox()
        self.ollama_model.setEditable(True)
        model_row.addWidget(self.ollama_model, 1)
        detect_btn = QPushButton("Detect Models")
        detect_btn.clicked.connect(self._detect_ollama)
        model_row.addWidget(detect_btn)
        ollama_form.addRow("Model:", model_row)
        root.addWidget(ollama_box)

        # Coaching intelligence settings
        coach_box = QGroupBox("Coaching Behavior")
        coach_form = QFormLayout(coach_box)
        self.advice_style = QComboBox()
        self.advice_style.addItem("Quick (Concise spoken play)", "quick")
        self.advice_style.addItem("Chatty (Detailed explanation)", "chatty")
        coach_form.addRow("Advice Style:", self.advice_style)

        self.prompt_profile = QComboBox()
        self.prompt_profile.addItem("Auto (Compact for Local, Full for Hosted Pro)", "auto")
        self.prompt_profile.addItem("Compact (Faster local models)", "compact")
        self.prompt_profile.addItem("Full (Maximum context)", "full")
        coach_form.addRow("Context Profile:", self.prompt_profile)

        self.auto_deck_strategy = QCheckBox("Build oracle-grounded deck playbook automatically")
        coach_form.addRow(self.auto_deck_strategy)

        self.auto_game_plan = QCheckBox("Maintain live multi-turn game plan")
        coach_form.addRow(self.auto_game_plan)
        root.addWidget(coach_box)

        # Voice settings
        voice_box = QGroupBox("Spoken Voice (Local Kokoro TTS)")
        voice_form = QFormLayout(voice_box)
        self.tts_enabled = QCheckBox("Speak coaching advice aloud")
        voice_form.addRow(self.tts_enabled)

        self.tts_voice = QComboBox()
        for vid, label in KOKORO_VOICES:
            self.tts_voice.addItem(f"{label} ({vid})", vid)
        voice_form.addRow("Voice:", self.tts_voice)

        self.tts_volume = QDoubleSpinBox()
        self.tts_volume.setRange(0.0, 1.0)
        self.tts_volume.setSingleStep(0.05)
        voice_form.addRow("Volume (0-1):", self.tts_volume)

        self.tts_speed = QDoubleSpinBox()
        self.tts_speed.setRange(0.7, 1.5)
        self.tts_speed.setSingleStep(0.05)
        voice_form.addRow("Speed:", self.tts_speed)
        root.addWidget(voice_box)

        # Visual Overlay settings
        self.overlay_settings = VisualOverlaySettingsWidget(
            settings_obj=self._settings,
            parent=body,
            auto_save=False,
        )
        root.addWidget(self.overlay_settings)

        # Optional MTGA Coach Pro trial / upgrade section
        patreon_box = QGroupBox("Optional Upgrade: MTGA Coach Pro (Free 7-Day Trial)")
        patreon_layout = QVBoxLayout(patreon_box)
        note = QLabel(
            "Skip local GPU setup with our hosted Magic AI engine, synced deck playbooks, "
            "and hands-free Voice Copilot. Start a free 7-day email trial (no card or Patreon needed), "
            "paste your sk- license key below, and click Verify Key."
        )
        note.setWordWrap(True)
        note.setProperty("role", "muted")
        patreon_layout.addWidget(note)

        key_row = QHBoxLayout()
        self.license_key = QLineEdit()
        self.license_key.setEchoMode(QLineEdit.Password)
        self.license_key.setPlaceholderText("sk-...")
        key_row.addWidget(self.license_key, 1)
        verify_btn = QPushButton("Verify Key")
        verify_btn.clicked.connect(self._verify_patreon_key)
        key_row.addWidget(verify_btn)
        patreon_layout.addLayout(key_row)

        self.patreon_status = QLabel("")
        self.patreon_status.setWordWrap(True)
        patreon_layout.addWidget(self.patreon_status)

        upgrade_row = QHBoxLayout()
        trial_link = QPushButton("Start Free 7-Day Trial…")
        trial_link.setProperty("variant", "primary")
        trial_link.clicked.connect(lambda: webbrowser.open(TRIAL_URL))
        upgrade_row.addWidget(trial_link)
        sub_link = QPushButton("Patreon…")
        sub_link.clicked.connect(lambda: webbrowser.open(SUBSCRIBE_URL))
        upgrade_row.addWidget(sub_link)
        self.install_pro_btn = QPushButton("Download && Install Pro Edition…")
        self.install_pro_btn.setProperty("variant", "primary")
        self.install_pro_btn.setVisible(False)
        self.install_pro_btn.clicked.connect(self._install_pro_edition)
        upgrade_row.addWidget(self.install_pro_btn)
        upgrade_row.addStretch(1)
        patreon_layout.addLayout(upgrade_row)
        root.addWidget(patreon_box)
        root.addStretch(1)

        scroll.setWidget(body)
        outer.addWidget(scroll, 1)

        # Dialog actions
        actions = QHBoxLayout()
        actions.addStretch(1)
        cancel_btn = QPushButton("Cancel")
        cancel_btn.clicked.connect(self.reject)
        save_btn = QPushButton("Save")
        save_btn.setProperty("variant", "primary")
        save_btn.clicked.connect(self._save_and_close)
        actions.addWidget(cancel_btn)
        actions.addWidget(save_btn)
        outer.addLayout(actions)

    def _load_values(self) -> None:
        prov = str(self._settings.get("provider", "ollama")).lower()
        self.rb_patreon.setChecked(prov == "mtgacoach")
        self.rb_ollama.setChecked(prov != "mtgacoach")

        self.ollama_url.setText(str(self._settings.get("ollama_url", "http://localhost:11434/v1")))
        self.local_api_key.setText(str(self._settings.get("local_api_key", "")))
        self.ollama_model.setCurrentText(str(self._settings.get("ollama_model", "qwen3:8b")))
        self.license_key.setText(str(self._settings.get("license_key", "")))

        saved_style = str(self._settings.get("advice_style", "quick")).lower()
        idx_style = self.advice_style.findData(saved_style)
        if idx_style >= 0:
            self.advice_style.setCurrentIndex(idx_style)

        saved_prof = str(self._settings.get("prompt_profile", "auto")).lower()
        idx_prof = self.prompt_profile.findData(saved_prof)
        if idx_prof >= 0:
            self.prompt_profile.setCurrentIndex(idx_prof)

        self.auto_deck_strategy.setChecked(bool(self._settings.get("auto_deck_strategy", True)))
        self.auto_game_plan.setChecked(bool(self._settings.get("auto_game_plan", True)))

        self.tts_enabled.setChecked(bool(self._settings.get("tts_enabled", True)))
        saved_voice = str(self._settings.get("tts_voice", "am_fenrir"))
        idx = self.tts_voice.findData(saved_voice)
        if idx >= 0:
            self.tts_voice.setCurrentIndex(idx)
        self.tts_volume.setValue(float(self._settings.get("tts_volume", 0.85)))
        self.tts_speed.setValue(float(self._settings.get("tts_speed", 1.05)))
        self.overlay_settings.sync_from_settings()

    def _detect_ollama(self) -> None:
        models = list_ollama_models(
            self.ollama_url.text().strip(),
            api_key=self.local_api_key.text().strip(),
        )
        if not models:
            QMessageBox.information(
                self,
                "Local Model Server",
                "Could not reach your local model server or no models were returned. "
                "Start Ollama / oMLX / llama.cpp (and enter an API key if required).",
            )
            return
        cur = self.ollama_model.currentText().strip()
        self.ollama_model.clear()
        self.ollama_model.addItems(models)
        if cur and cur in models:
            self.ollama_model.setCurrentText(cur)

    def _verify_patreon_key(self) -> None:
        key = self.license_key.text().strip()
        if not key:
            self.patreon_status.setText("Enter your Pro trial or Patreon sk- license key first.")
            self.install_pro_btn.setVisible(False)
            return
        st = check_subscription(key)
        if st.pro_access:
            self.patreon_status.setText(
                "Active Pro key verified! You can use the hosted Magic AI engine or install MTGA Coach Pro."
            )
            self.install_pro_btn.setVisible(True)
            self.rb_patreon.setChecked(True)
        elif st.is_valid:
            self.patreon_status.setText("Key verified for hosted coaching.")
            self.install_pro_btn.setVisible(False)
            self.rb_patreon.setChecked(True)
        else:
            self.patreon_status.setText(st.message or "License key could not be verified.")
            self.install_pro_btn.setVisible(False)

    def _install_pro_edition(self) -> None:
        if self._download_worker is not None and self._download_worker.isRunning():
            return
        key = self.license_key.text().strip()
        self._settings.set("license_key", key, save=True)
        dest = Path.home() / ".mtgacoach-open" / "downloads"
        self.install_pro_btn.setEnabled(False)
        self.patreon_status.setText("Downloading MTGA Coach Pro…")

        worker = _ProDownloadWorker(key, dest, self)
        self._download_worker = worker
        worker.progress.connect(self._on_pro_download_progress)
        worker.finished_path.connect(self._on_pro_download_finished)
        worker.failed.connect(self._on_pro_download_failed)
        worker.finished.connect(worker.deleteLater)
        worker.start()

    def _on_pro_download_progress(self, downloaded: int, total: object) -> None:
        done_mb = downloaded / (1024 * 1024)
        if isinstance(total, int) and total > 0:
            total_mb = total / (1024 * 1024)
            self.patreon_status.setText(f"Downloading MTGA Coach Pro… {done_mb:.1f} / {total_mb:.1f} MB")
        else:
            self.patreon_status.setText(f"Downloading MTGA Coach Pro… {done_mb:.1f} MB")

    def _on_pro_download_finished(self, installer_path: str) -> None:
        self._download_worker = None
        self.install_pro_btn.setEnabled(True)
        self.patreon_status.setText("Pro installer downloaded!")
        installer = Path(installer_path)
        launch_installer(installer)
        if self.isVisible():
            QMessageBox.information(
                self,
                "MTGA Coach Pro",
                f"Downloaded Pro installer to:\n{installer}\n\nFollow the installer prompts to switch to MTGA Coach Pro.",
            )

    def _on_pro_download_failed(self, err: str) -> None:
        self._download_worker = None
        self.install_pro_btn.setEnabled(True)
        self.patreon_status.setText("Pro download failed.")
        if self.isVisible():
            QMessageBox.warning(self, "Pro Download Failed", err)

    def closeEvent(self, event) -> None:
        self._detach_download_worker()
        super().closeEvent(event)

    def reject(self) -> None:
        self._detach_download_worker()
        super().reject()

    def _detach_download_worker(self) -> None:
        worker = self._download_worker
        if worker is not None and worker.isRunning():
            worker.setParent(None)
            try:
                worker.progress.disconnect(self._on_pro_download_progress)
                worker.finished_path.disconnect(self._on_pro_download_finished)
                worker.failed.disconnect(self._on_pro_download_failed)
            except (RuntimeError, TypeError):
                pass
            self._download_worker = None

    def _save_and_close(self) -> None:
        provider = "mtgacoach" if self.rb_patreon.isChecked() else "ollama"
        self._settings.set("provider", provider, save=False)
        self._settings.set(
            "ollama_url", self.ollama_url.text().strip() or "http://localhost:11434/v1", save=False
        )
        self._settings.set("local_api_key", self.local_api_key.text().strip(), save=False)
        self._settings.set("ollama_model", self.ollama_model.currentText().strip() or "qwen3:8b", save=False)
        self._settings.set("license_key", self.license_key.text().strip(), save=False)
        self._settings.set("advice_style", str(self.advice_style.currentData() or "quick"), save=False)
        self._settings.set("prompt_profile", str(self.prompt_profile.currentData() or "auto"), save=False)
        self._settings.set("auto_deck_strategy", self.auto_deck_strategy.isChecked(), save=False)
        self._settings.set("auto_game_plan", self.auto_game_plan.isChecked(), save=False)
        self._settings.set("tts_enabled", self.tts_enabled.isChecked(), save=False)
        voice_id = self.tts_voice.currentData() or "am_fenrir"
        self._settings.set("tts_voice", str(voice_id), save=False)
        self.overlay_settings.save_to_settings(save=False)
        self._settings.set("tts_volume", float(self.tts_volume.value()), save=False)
        self._settings.set("tts_speed", float(self.tts_speed.value()), save=True)
        self.accept()
