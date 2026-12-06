"""Model, Kokoro voice, and optional Patreon Pro upgrade settings dialog."""

from __future__ import annotations

import webbrowser
from pathlib import Path

from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDoubleSpinBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QRadioButton,
    QVBoxLayout,
    QWidget,
)

from arenamcp.kokoro_voices import KOKORO_VOICES
from arenamcp.llm_backend import list_ollama_models
from arenamcp.settings import get_settings
from arenamcp.subscription import (
    SUBSCRIBE_URL,
    check_subscription,
    download_pro_installer,
    launch_installer,
)


class SettingsDialog(QDialog):
    """Configure local Ollama, custom OpenAI-compatible APIs, Kokoro voice, or Patreon."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Model & Voice Settings")
        self.setMinimumWidth(500)
        self._settings = get_settings()
        self._build_ui()
        self._load_values()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setSpacing(10)

        # Provider choice
        prov_box = QGroupBox("AI Model Provider")
        prov_layout = QVBoxLayout(prov_box)
        self.rb_ollama = QRadioButton("Local Ollama (Free, Private, Runs on Your Machine)")
        self.rb_openai = QRadioButton(
            "Custom OpenAI-Compatible API (OpenAI / OpenRouter / Gemini / LM Studio)"
        )
        self.rb_patreon = QRadioButton("MTGA Coach Custom-Trained Model (Patreon Key)")
        prov_layout.addWidget(self.rb_ollama)
        prov_layout.addWidget(self.rb_openai)
        prov_layout.addWidget(self.rb_patreon)
        root.addWidget(prov_box)

        # Ollama settings
        ollama_box = QGroupBox("Ollama")
        ollama_form = QFormLayout(ollama_box)
        self.ollama_url = QLineEdit()
        self.ollama_url.setPlaceholderText("http://localhost:11434/v1")
        ollama_form.addRow("Ollama URL:", self.ollama_url)

        model_row = QHBoxLayout()
        self.ollama_model = QComboBox()
        self.ollama_model.setEditable(True)
        model_row.addWidget(self.ollama_model, 1)
        detect_btn = QPushButton("Detect Models")
        detect_btn.clicked.connect(self._detect_ollama)
        model_row.addWidget(detect_btn)
        ollama_form.addRow("Model:", model_row)
        root.addWidget(ollama_box)

        # OpenAI-compatible settings
        api_box = QGroupBox("Custom OpenAI-Compatible API")
        api_form = QFormLayout(api_box)
        self.api_base_url = QLineEdit()
        self.api_base_url.setPlaceholderText("https://api.openai.com/v1")
        self.api_key = QLineEdit()
        self.api_key.setEchoMode(QLineEdit.Password)
        self.api_key.setPlaceholderText("sk-...")
        self.api_model = QLineEdit()
        self.api_model.setPlaceholderText("gpt-4o-mini")
        api_form.addRow("Base URL:", self.api_base_url)
        api_form.addRow("API Key:", self.api_key)
        api_form.addRow("Model:", self.api_model)
        root.addWidget(api_box)

        # Voice settings
        voice_box = QGroupBox("Spoken Voice (Local Kokoro TTS)")
        voice_form = QFormLayout(voice_box)
        self.tts_enabled = QCheckBox("Speak coaching advice aloud")
        voice_form.addRow(self.tts_enabled)

        self.tts_voice = QComboBox()
        for vid, info in KOKORO_VOICES.items():
            label = info.get("label") or info.get("name") or vid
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

        # Subtle Patreon custom model + Pro upgrade section
        patreon_box = QGroupBox("Upgrade Option: MTGA Coach Custom-Trained Model (Patreon)")
        patreon_layout = QVBoxLayout(patreon_box)
        note = QLabel(
            "Want our custom MTGA-trained model and Patron features? "
            "Subscribe on Patreon, paste your sk- license key below, and verify."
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
        sub_link = QPushButton("Subscribe on Patreon…")
        sub_link.clicked.connect(lambda: webbrowser.open(SUBSCRIBE_URL))
        upgrade_row.addWidget(sub_link)
        self.install_pro_btn = QPushButton("Download & Install Pro Edition…")
        self.install_pro_btn.setProperty("variant", "primary")
        self.install_pro_btn.setVisible(False)
        self.install_pro_btn.clicked.connect(self._install_pro_edition)
        upgrade_row.addWidget(self.install_pro_btn)
        upgrade_row.addStretch(1)
        patreon_layout.addLayout(upgrade_row)
        root.addWidget(patreon_box)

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
        root.addLayout(actions)

    def _load_values(self) -> None:
        prov = str(self._settings.get("provider", "ollama")).lower()
        self.rb_ollama.setChecked(prov == "ollama")
        self.rb_openai.setChecked(prov == "openai_compatible")
        self.rb_patreon.setChecked(prov == "mtgacoach")

        self.ollama_url.setText(str(self._settings.get("ollama_url", "http://localhost:11434/v1")))
        self.ollama_model.setCurrentText(str(self._settings.get("ollama_model", "qwen3:8b")))
        self.api_base_url.setText(str(self._settings.get("api_base_url", "https://api.openai.com/v1")))
        self.api_key.setText(str(self._settings.get("api_key", "")))
        self.api_model.setText(str(self._settings.get("api_model", "gpt-4o-mini")))
        self.license_key.setText(str(self._settings.get("license_key", "")))

        self.tts_enabled.setChecked(bool(self._settings.get("tts_enabled", True)))
        saved_voice = str(self._settings.get("tts_voice", "am_fenrir"))
        idx = self.tts_voice.findData(saved_voice)
        if idx >= 0:
            self.tts_voice.setCurrentIndex(idx)
        self.tts_volume.setValue(float(self._settings.get("tts_volume", 0.85)))
        self.tts_speed.setValue(float(self._settings.get("tts_speed", 1.05)))

    def _detect_ollama(self) -> None:
        models = list_ollama_models(self.ollama_url.text().strip())
        if not models:
            QMessageBox.information(
                self,
                "Ollama",
                "Could not reach Ollama or no models are installed yet. Start Ollama and pull a model (e.g. ollama pull qwen3:8b).",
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
            self.patreon_status.setText("Enter your Patreon sk- license key first.")
            self.install_pro_btn.setVisible(False)
            return
        st = check_subscription(key)
        if st.pro_access:
            self.patreon_status.setText(
                "Active Patron key verified! You can use the custom MTGA model or install MTGA Coach Pro."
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
        key = self.license_key.text().strip()
        self._settings.set("license_key", key, save=True)
        try:
            dest = Path.home() / ".arenamcp" / "downloads"
            installer = download_pro_installer(key, dest)
            launch_installer(installer)
            QMessageBox.information(
                self,
                "MTGA Coach Pro",
                f"Downloaded Pro installer to:\n{installer}\n\nFollow the installer prompts to switch to MTGA Coach Pro.",
            )
        except Exception as exc:
            QMessageBox.warning(self, "Pro Download Failed", str(exc))

    def _save_and_close(self) -> None:
        provider = (
            "mtgacoach"
            if self.rb_patreon.isChecked()
            else ("openai_compatible" if self.rb_openai.isChecked() else "ollama")
        )
        self._settings.set("provider", provider, save=False)
        self._settings.set(
            "ollama_url", self.ollama_url.text().strip() or "http://localhost:11434/v1", save=False
        )
        self._settings.set("ollama_model", self.ollama_model.currentText().strip() or "qwen3:8b", save=False)
        self._settings.set("api_base_url", self.api_base_url.text().strip(), save=False)
        self._settings.set("api_key", self.api_key.text().strip(), save=False)
        self._settings.set("api_model", self.api_model.text().strip(), save=False)
        self._settings.set("license_key", self.license_key.text().strip(), save=False)
        self._settings.set("tts_enabled", self.tts_enabled.isChecked(), save=False)
        voice_id = self.tts_voice.currentData() or "am_fenrir"
        self._settings.set("tts_voice", str(voice_id), save=False)
        self._settings.set("tts_volume", float(self.tts_volume.value()), save=False)
        self._settings.set("tts_speed", float(self.tts_speed.value()), save=True)
        self.accept()
