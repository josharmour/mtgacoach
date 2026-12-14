"""Text-to-speech synthesis using Kokoro ONNX.

This module provides TTS using the kokoro-onnx library for offline,
low-latency speech synthesis with high-quality neural voices.

NOTE: Model files must be downloaded manually (~300MB total):
- kokoro-v1.0.onnx: https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/kokoro-v1.0.onnx
- voices-v1.0.bin: https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/voices-v1.0.bin

Place files in ~/.cache/kokoro/ or specify paths explicitly.
"""

import copy
import ctypes
import io
import logging
import os
import subprocess
import sys
import tempfile
import threading
import wave
from pathlib import Path

from arenamcp.kokoro_voices import KOKORO_VOICES

# Lazy numpy import — module-level import hangs in subprocess contexts
np = None


def _ensure_numpy():
    global np
    if np is None:
        import numpy

        np = numpy


# Audio backend selection:
# - Windows: use winsound with temp WAV files. SND_MEMORY blocks when the
#   process has no foreground window; file-based playback avoids this.
#   sounddevice/PortAudio hangs during device enumeration on some systems.
# - Other platforms: use sounddevice (PortAudio).
_USE_WINSOUND = sys.platform == "win32"
sd = None
winsound = None
if _USE_WINSOUND:
    import winsound


def _ensure_playback_backend():
    global sd
    if not _USE_WINSOUND and sd is None:
        try:
            import sounddevice

            sd = sounddevice
        except ImportError:
            pass


logger = logging.getLogger(__name__)

if _USE_WINSOUND:
    _winmm = ctypes.WinDLL("winmm", use_last_error=True)
    _play_sound_w = _winmm.PlaySoundW
    _play_sound_w.argtypes = [ctypes.c_wchar_p, ctypes.c_void_p, ctypes.c_uint]
    _play_sound_w.restype = ctypes.c_bool

    _SND_ASYNC = 0x00000001
    _SND_NODEFAULT = 0x00000002
    _SND_PURGE = 0x00000040
    _SND_FILENAME = 0x00020000
    # Route pipe-mode playback through the system audio session instead of the
    # hidden python.exe session. This avoids the focus/input gating seen when
    # the launcher window has not yet received user input.
    _SND_SYSTEM = 0x00200000


def _native_play_sound(path: str | None, flags: int) -> bool:
    if not _USE_WINSOUND:
        return False

    ctypes.set_last_error(0)
    ok = bool(_play_sound_w(path, None, flags))
    err = ctypes.get_last_error()
    target = path if path is not None else "<null>"
    logger.info("PlaySoundW(path=%s, flags=0x%08X) => ok=%s last_error=%s", target, flags, ok, err)
    return ok


def _samples_to_pcm_bytes(samples, volume: float = 1.0) -> bytes:
    """Convert float32 numpy samples to normalized 16-bit little-endian PCM bytes."""
    from arenamcp.settings import clamp_voice_volume

    _ensure_numpy()
    vol = clamp_voice_volume(volume, default=1.0)
    # Kokoro does not guarantee peaks <= 1.0; without normalization hot
    # samples hard-clip at int16 conversion and speech sounds maxed-out /
    # crackly. Only ever scale DOWN, to 0.95 headroom.
    if len(samples):
        peak = float(np.max(np.abs(samples)))
        if peak > 0.95:
            samples = samples * (0.95 / peak)
        if vol < 0.999:
            samples = samples * vol
    int_samples = np.clip(samples * 32767, -32768, 32767).astype(np.int16)
    return int_samples.tobytes()


def _samples_to_wav_bytes(samples, sample_rate: int, volume: float = 1.0) -> bytes:
    """Convert float32 numpy samples to WAV bytes in memory."""
    pcm_bytes = _samples_to_pcm_bytes(samples, volume=volume)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)  # 16-bit
        wf.setframerate(sample_rate)
        wf.writeframes(pcm_bytes)
    return buf.getvalue()


def _with_lead_in(samples, sample_rate: int, seconds: float | None = None):
    """Prepend leading silence to the samples (defaults to LEAD_IN_SECONDS)."""
    _ensure_numpy()
    pad = LEAD_IN_SECONDS if seconds is None else max(0.0, float(seconds))
    if pad <= 0.0:
        return samples
    silence = np.zeros(int(sample_rate * pad), dtype=np.float32)
    return np.concatenate([silence, samples])


def split_speech_chunks(text: str, *, max_chunk_chars: int = 120) -> list[str]:
    """Split text into sentence-first chunks for low-latency streaming synthesis.

    Sentence boundaries are preferred so the first short sentence begins playing
    while later sentences synthesize. Very long single sentences (> ``max_chunk_chars``)
    also break cleanly at semicolon, em-dash, or comma clause boundaries when both
    halves are substantial. Abbreviations (``Mr.``, ``Dr.``, ``vs.``), decimals,
    and domain names stay intact.
    """
    import re

    clean = " ".join(str(text or "").split())
    if not clean:
        return []

    abbrev_re = re.compile(
        r"(?:\b(?:Mr|Mrs|Ms|Dr|Prof|Sr|Jr|St|vs|etc|No|Fig|Ch|Mt|Rev|Gen|Lt|Sgt|Capt|Col)\.$|"
        r"\b(?:e\.g|i\.e)\.$|"
        r"\b[A-Z]\.$)",
        re.IGNORECASE,
    )
    parts = re.split(r"(?<=[.!?])\s+", clean)
    sentences: list[str] = []
    for part in parts:
        piece = part.strip()
        if not piece:
            continue
        if sentences and abbrev_re.search(sentences[-1]):
            sentences[-1] = f"{sentences[-1]} {piece}"
        else:
            sentences.append(piece)

    chunks: list[str] = []
    limit = max(40, int(max_chunk_chars))
    for sentence in sentences:
        if len(sentence) <= limit:
            chunks.append(sentence)
            continue
        # First try splitting long single sentences on semicolons / em-dashes.
        clauses = [c.strip() for c in re.split(r"(?<=;)\s+|\s+[—–]\s+", sentence) if c.strip()]
        merged_clauses: list[str] = []
        for clause in clauses:
            if merged_clauses and len(clause) < 25:
                merged_clauses[-1] = f"{merged_clauses[-1]} {clause}"
            else:
                merged_clauses.append(clause)
        # If any clause is still very long, split on the earliest substantial comma.
        for clause in merged_clauses:
            rem = clause
            while len(rem) > limit:
                split_at = -1
                for match in re.finditer(r",\s+", rem):
                    left_len = match.end()
                    right_len = len(rem) - left_len
                    if left_len >= 40 and right_len >= 25:
                        split_at = match.end()
                        break
                if split_at == -1:
                    break
                chunks.append(rem[:split_at].strip())
                rem = rem[split_at:].strip()
            if rem:
                chunks.append(rem)
    return chunks


def _trim_leading_quiet(samples, sample_rate: int):
    """Cut the near-silence before the first word (see ONSET_DB)."""
    _ensure_numpy()
    window = max(1, sample_rate // 100)
    count = len(samples) // window
    if count == 0:
        return samples
    rms = np.sqrt(np.mean(np.square(samples[: count * window].reshape(count, window)), axis=1))
    loud = np.flatnonzero(rms > np.max(np.abs(samples)) * 10 ** (ONSET_DB / 20))
    if len(loud) == 0:
        return samples
    return samples[max(0, loud[0] * window - int(sample_rate * ONSET_MARGIN_SECONDS)) :]


# Temp WAV file for winsound file-based playback (avoids SND_MEMORY focus bug)
_winsound_tmp_path: str | None = None


def _winsound_play_samples(samples, sample_rate: int, blocking: bool = True, volume: float = 1.0) -> None:
    """Play samples via winsound using a temp WAV file.

    Always uses SND_ASYNC to avoid blocking when the process has no
    foreground window. Playback is routed through the Windows system audio
    session so the hidden pipe child is not dependent on window focus.
    For blocking mode, sleeps for the audio duration.
    """
    global _winsound_tmp_path
    _ensure_numpy()

    wav_data = _samples_to_wav_bytes(samples, sample_rate, volume=volume)

    # Write to a persistent temp file (reused across calls)
    if _winsound_tmp_path is None:
        fd, _winsound_tmp_path = tempfile.mkstemp(suffix=".wav", prefix="mtgacoach_")
        os.close(fd)

    with open(_winsound_tmp_path, "wb") as f:
        f.write(wav_data)

    # Always use SND_ASYNC — blocking PlaySound hangs when the process
    # lacks a foreground window (no active audio session).
    flags = _SND_FILENAME | _SND_ASYNC | _SND_NODEFAULT | _SND_SYSTEM
    if not _native_play_sound(_winsound_tmp_path, flags):
        # Fall back to winsound's wrapper without the system-session flag if
        # the native call fails for any reason on the current machine.
        logger.warning("PlaySoundW with SND_SYSTEM failed; falling back to winsound.PlaySound")
        winsound.PlaySound(
            _winsound_tmp_path,
            winsound.SND_FILENAME | winsound.SND_ASYNC | winsound.SND_NODEFAULT,
        )

    if blocking:
        # Approximate playback duration and wait
        duration = len(samples) / sample_rate
        import time as _time

        _time.sleep(duration)


# Default model cache location
DEFAULT_CACHE_DIR = Path.home() / ".cache" / "kokoro"
MODEL_FILE = "kokoro-v1.0.onnx"
VOICES_FILE = "voices-v1.0.bin"

# A Kokoro v1.0 voice is one style vector per input length (shape (510, 1, 256))
# and kokoro_onnx speaks with voice[len(tokens)], so short lines got a different
# voice: for am_fenrir, "Passing." (7 tokens) used a row with cosine 0.32 to row
# 90 and 2.6x its norm, and was spoken faster. Every line now uses this length's
# row. Coaching lines run a median ~100 tokens (session log 2026-10-18); row
# 90 is central to rows 60-260 for all 28 voices (mean cosine 0.98) and keeps
# their pace (29.5 tokens/s for am_fenrir vs 30.3 natively).
STYLE_TOKENS = 90

# Silence before each line so the output stream is running when speech starts;
# Kokoro's trimmed audio already opens with 20-50 ms of quiet. Was 0.5 s, which
# delayed every line by half a second.
LEAD_IN_SECONDS = 0.1

# Kokoro's own trim (60 dB under the peak) can leave ~140 ms of inaudible noise
# before the first word ("Passing."); audio quieter than this is cut, keeping
# ONSET_MARGIN_SECONDS of it.
ONSET_DB = -50.0
ONSET_MARGIN_SECONDS = 0.02

# Model download URLs for error messages
MODEL_URL = "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/kokoro-v1.0.onnx"
VOICES_URL = "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/voices-v1.0.bin"

# Language code → Kokoro lang ID mapping
# Kokoro v1.0 supports: en-us, en-gb, ja, zh, ko, fr, de, es, pt-br, hi, it
LANG_MAP = {
    "en": "en-us",
    "en-us": "en-us",
    "en-gb": "en-gb",
    "ja": "ja",
    "zh": "zh",
    "ko": "ko",
    "fr": "fr",
    "de": "de",
    "es": "es",
    "pt": "pt-br",
    "pt-br": "pt-br",
    "hi": "hi",
    "it": "it",
    # Unsupported languages fall back to en-us via .get() default
}


EXPRESSIVE_PARTNERS: dict[str, str] = {
    "am_adam": "am_fenrir",
    "am_michael": "am_fenrir",
    "am_eric": "am_fenrir",
    "am_liam": "am_puck",
    "am_echo": "am_fenrir",
    "am_onyx": "am_fenrir",
    "am_fenrir": "am_puck",
    "am_puck": "am_fenrir",
    "af_heart": "af_bella",
    "af_nicole": "af_bella",
    "af_sarah": "af_sky",
    "af_bella": "af_sky",
    "af_sky": "af_bella",
    "af_nova": "af_bella",
    "bf_emma": "bf_isabella",
    "bf_alice": "bf_emma",
    "bf_lily": "bf_isabella",
    "bf_isabella": "bf_emma",
    "bm_george": "bm_fable",
    "bm_lewis": "bm_fable",
    "bm_daniel": "bm_fable",
    "bm_fable": "bm_lewis",
}

CALM_PARTNERS: dict[str, str] = {
    "am_adam": "am_michael",
    "am_fenrir": "am_michael",
    "am_puck": "am_adam",
    "am_michael": "am_adam",
    "af_bella": "af_nicole",
    "af_sky": "af_sarah",
    "af_heart": "af_nicole",
    "af_nicole": "af_sarah",
    "bf_isabella": "bf_alice",
    "bf_emma": "bf_alice",
    "bf_alice": "bf_emma",
    "bm_fable": "bm_george",
    "bm_lewis": "bm_george",
    "bm_daniel": "bm_george",
    "bm_george": "bm_daniel",
}

_DEFAULT_EXPRESSIVE_BY_PREFIX: dict[str, tuple[str, ...]] = {
    "af_": ("af_bella", "af_sky"),
    "am_": ("am_fenrir", "am_puck"),
    "bf_": ("bf_emma", "bf_isabella"),
    "bm_": ("bm_fable", "bm_lewis"),
}

_DEFAULT_CALM_BY_PREFIX: dict[str, tuple[str, ...]] = {
    "af_": ("af_nicole", "af_sarah"),
    "am_": ("am_michael", "am_adam"),
    "bf_": ("bf_alice", "bf_emma"),
    "bm_": ("bm_george", "bm_daniel"),
}

EXCITEMENT_BLEND_WEIGHTS: dict[str, float] = {
    "calm": 0.25,
    "normal": 0.0,
    "tense": 0.25,
    "electric": 0.40,
}


def _resolve_composite_voice(voice_spec: str) -> tuple[str, str | None, float]:
    """Parse ``voice_a+voice_b:weight`` composite syntax into ``(base, partner, weight)``."""
    spec = (voice_spec or "").strip()
    if "+" not in spec:
        return spec, None, 0.0
    base_part, rest = spec.split("+", 1)
    base_id = base_part.strip()
    weight = 0.35
    if ":" in rest:
        partner_part, weight_part = rest.split(":", 1)
        partner_id = partner_part.strip() or None
        try:
            parsed = float(weight_part.strip())
            if parsed == parsed:  # exclude NaN
                weight = max(0.0, min(1.0, parsed))
        except (TypeError, ValueError):
            weight = 0.35
    else:
        partner_id = rest.strip() or None
    return base_id, partner_id, weight


class KokoroTTS:
    """Text-to-speech synthesizer using Kokoro ONNX.

    Uses lazy model loading to avoid startup delay. The model is only
    loaded when the first synthesis is requested.

    Example:
        tts = KokoroTTS()
        # First call loads model (~300MB)
        samples, sample_rate = tts.synthesize("Hello, how can I help?")

    Note:
        Model files must be downloaded manually. See module docstring
        for download URLs. Default location: ~/.cache/kokoro/
    """

    # Kokoro outputs at fixed 24kHz sample rate
    SAMPLE_RATE = 24000

    def __init__(
        self,
        model_path: str | None = None,
        voices_path: str | None = None,
        voice: str = "am_adam",
        speed: float = 1.0,
        lang: str = "en-us",
        excitement: str = "normal",
        expressive_blend: bool | None = None,
    ) -> None:
        """Initialize the TTS synthesizer.

        Args:
            model_path: Path to kokoro-v1.0.onnx file. Defaults to
                       ~/.cache/kokoro/kokoro-v1.0.onnx
            voices_path: Path to voices-v1.0.bin file. Defaults to
                        ~/.cache/kokoro/voices-v1.0.bin
            voice: Voice ID to use. Default 'am_adam' (American Male Adam).
            speed: Speech speed multiplier. Default 1.0.
            lang: Language code. Default 'en-us'.
            excitement: Delivery excitement level ('calm', 'normal', 'tense', 'electric').
            expressive_blend: Override settings.kokoro_expressive_blend when set.
        """
        # Resolve model paths
        if model_path is None:
            self._model_path = DEFAULT_CACHE_DIR / MODEL_FILE
        else:
            self._model_path = Path(model_path)

        if voices_path is None:
            self._voices_path = DEFAULT_CACHE_DIR / VOICES_FILE
        else:
            self._voices_path = Path(voices_path)

        self._voice = voice
        self._speed = speed
        self._lang = lang
        self._excitement = excitement if excitement in EXCITEMENT_BLEND_WEIGHTS else "normal"
        if expressive_blend is None:
            try:
                from arenamcp.settings import get_settings

                self._expressive_blend = bool(get_settings().get("kokoro_expressive_blend", True))
            except Exception:
                self._expressive_blend = True
        else:
            self._expressive_blend = bool(expressive_blend)

        # Lazy-loaded model
        self._kokoro: object | None = None
        self._load_lock = threading.Lock()
        self._style = None  # the voice's STYLE_TOKENS row, shaped as a full voice

    def _ensure_model_loaded(self) -> None:
        """Lazy-load the Kokoro model on first use.

        Raises:
            FileNotFoundError: If model files are not found, with
                             download instructions.
            ImportError: If kokoro-onnx is not installed.
        """
        if self._kokoro is not None:
            return

        with self._load_lock:
            # Double-check after acquiring lock
            if self._kokoro is not None:
                return

            # Check model files exist, auto-download if missing
            if not self._model_path.exists() or not self._voices_path.exists():
                self._model_path.parent.mkdir(parents=True, exist_ok=True)
                import urllib.request

                try:
                    if not self._voices_path.exists():
                        logger.info("Downloading Kokoro voices from %s...", VOICES_URL)
                        urllib.request.urlretrieve(VOICES_URL, str(self._voices_path))
                    if not self._model_path.exists():
                        logger.info("Downloading Kokoro ONNX model from %s...", MODEL_URL)
                        urllib.request.urlretrieve(MODEL_URL, str(self._model_path))
                except Exception as exc:
                    logger.warning("Failed to auto-download Kokoro models: %s", exc)
                    raise FileNotFoundError(f"Kokoro TTS model files could not be downloaded: {exc}") from exc

            # Import and load kokoro
            try:
                from kokoro_onnx import Kokoro
            except ImportError as e:
                raise ImportError("kokoro-onnx not installed. Run: pip install kokoro-onnx") from e

            # Cap intra-op threads so TTS inference does not saturate all CPU cores
            # and starve Windows DWM / game render threads. Two, not four: on an
            # Apple M2 (Asahi) 4 threads took all four performance cores Arena's
            # VM runs on and were slower than 2 (10.9 s vs 7.9 s for a 6.5 s line
            # on the efficiency cores; 2026-10-18 22:40 benchmark).
            try:
                import onnxruntime as rt
                from kokoro_onnx.session import resolve_providers

                opts = rt.SessionOptions()
                cpu_count = os.cpu_count() or 1
                opts.intra_op_num_threads = min(2, max(1, cpu_count // 2))
                opts.inter_op_num_threads = 1
                session = rt.InferenceSession(
                    str(self._model_path), sess_options=opts, providers=resolve_providers()
                )
                self._kokoro = Kokoro.from_session(session, str(self._voices_path))
                logger.debug("Kokoro ONNX initialized with %d intra-op threads", opts.intra_op_num_threads)
            except Exception as exc:
                logger.debug("Custom session init failed, falling back to default Kokoro: %s", exc)
                self._kokoro = Kokoro(
                    str(self._model_path),
                    str(self._voices_path),
                )

    def synthesize(self, text: str):
        """Synthesize text to audio samples.

        Returns:
            Tuple of (samples, sample_rate) where samples is a numpy
            array of float32 audio data and sample_rate is always 24000.
        """
        _ensure_numpy()
        self._ensure_model_loaded()

        if not text or not text.strip():
            return np.array([], dtype=np.float32), self.SAMPLE_RATE

        # Generate audio using Kokoro
        samples, sample_rate = self._kokoro.create(
            text,
            voice=self._voice_style(),
            speed=self._speed,
            lang=self._lang,
        )

        return _trim_leading_quiet(samples, sample_rate), sample_rate

    def for_delivery(self, voice: str, speed: float, excitement: str | None = None) -> "KokoroTTS":
        """Share the loaded ONNX session while an earlier render keeps its own settings."""
        delivery = copy.copy(self)
        delivery._voice = voice
        delivery._speed = speed
        new_excitement = (
            getattr(self, "_excitement", "normal")
            if excitement is None
            else (excitement if excitement in EXCITEMENT_BLEND_WEIGHTS else "normal")
        )
        delivery._excitement = new_excitement
        if voice != self._voice or new_excitement != getattr(self, "_excitement", "normal"):
            delivery._style = None
        return delivery

    def _style_row(self, voice_id: str):
        _ensure_numpy()
        pack = np.asarray(self._kokoro.get_voice_style(voice_id))
        return pack[min(STYLE_TOKENS, len(pack) - 1)], pack.shape

    def _pick_blend_partner(self, base_id: str) -> tuple[str | None, float]:
        if not getattr(self, "_expressive_blend", True):
            return None, 0.0
        excitement = getattr(self, "_excitement", "normal")
        weight = EXCITEMENT_BLEND_WEIGHTS.get(excitement, 0.0)
        if weight <= 0.0:
            return None, 0.0
        if excitement == "calm":
            primary, fallback_map = CALM_PARTNERS, _DEFAULT_CALM_BY_PREFIX
        else:
            primary, fallback_map = EXPRESSIVE_PARTNERS, _DEFAULT_EXPRESSIVE_BY_PREFIX

        voices = self._kokoro.voices
        candidate = primary.get(base_id)
        if candidate and candidate != base_id and candidate in voices:
            return candidate, weight
        for fallback in fallback_map.get(base_id[:3], ()):
            if fallback != base_id and fallback in voices:
                return fallback, weight
        return None, 0.0

    def _voice_style(self):
        """The voice with its STYLE_TOKENS row (and optional blend) at every length."""
        if self._style is None:
            base_id, explicit_partner, explicit_weight = _resolve_composite_voice(self._voice)
            if base_id not in self._kokoro.voices:
                return self._voice  # kokoro_onnx reports the unknown voice
            base_row, target_shape = self._style_row(base_id)

            partner_id: str | None = None
            weight = 0.0
            if (
                explicit_partner is not None
                and explicit_partner in self._kokoro.voices
                and explicit_weight > 0.0
            ):
                partner_id = explicit_partner
                weight = explicit_weight
            else:
                partner_id, weight = self._pick_blend_partner(base_id)

            if partner_id is not None and weight > 0.0:
                partner_row, _ = self._style_row(partner_id)
                row = ((1.0 - weight) * base_row + weight * partner_row).astype(base_row.dtype, copy=False)
            else:
                row = base_row
            self._style = np.broadcast_to(row, target_shape)
        return self._style


class VoiceOutput:
    """Unified voice output interface for TTS playback.

    Provides speak(), speak_async(), and stop() methods for easy
    text-to-speech with audio playback. Counterpart to VoiceInput.

    Example:
        output = VoiceOutput()
        output.speak("Hello, I'm your coach!")  # Blocks until done

        output.speak_async("This plays in background")
        # ... do other work ...
        output.stop()  # Interrupt if needed

    Note:
        First call loads TTS model (~300MB). Model files must be
        downloaded manually - see KokoroTTS docstring.
    """

    # Available Kokoro voices (name, description)
    VOICES = KOKORO_VOICES

    def __init__(
        self,
        voice: str | None = None,
        speed: float | None = None,
        *,
        volume: float | None = None,
        render_only: bool = False,
    ) -> None:
        """Initialize VoiceOutput.

        Args:
            voice: Kokoro voice ID. If None, loads from settings
                  (default: 'am_adam' - American Male Adam).
            speed: Speech speed multiplier. If None, loads from settings
                  (default: 1.0).
            volume: Output volume multiplier in ``[0.0, 1.0]``. If None,
                   defaults to ``1.0`` in ``render_only`` mode or loads from settings.
            render_only: Render files for a parent that owns mute/playback. Do not
                inherit playback mute or persist per-utterance voice/speed choices.
        """
        # Load from settings if not specified
        from arenamcp.settings import clamp_voice_volume, get_settings

        settings = get_settings()

        self._voice = voice if voice is not None else settings.get("voice", "am_adam")
        self._speed = speed if speed is not None else settings.get("voice_speed", 1.0)
        self._volume = (
            1.0
            if render_only and volume is None
            else clamp_voice_volume(volume if volume is not None else settings.get("voice_volume", 1.0))
        )
        self._expressive_blend = bool(settings.get("kokoro_expressive_blend", True))
        self._excitement = "normal"
        self._device_index = settings.get("device_index", None)
        self._voice_index = 0  # Index into VOICES list
        self._muted = False if render_only else settings.get("muted", False)
        self._settings = None if render_only else settings

        # Language: map short codes to Kokoro lang IDs
        lang_code = settings.get("language", "en")
        self._lang = LANG_MAP.get(lang_code, "en-us")

        # Find initial voice index
        base_voice = _resolve_composite_voice(self._voice)[0]
        for i, (vid, _) in enumerate(self.VOICES):
            if vid == base_voice:
                self._voice_index = i
                break

        # Lazy-initialized TTS
        self._tts_engine = None

        # Playback state
        self._lock = threading.Lock()
        self._speak_lock = threading.Lock()  # Prevents overlapping speech
        self._is_speaking = False
        self._stop_requested = False
        self._stream = None
        self._playback_thread: threading.Thread | None = None
        self._windows_tts_proc: subprocess.Popen | None = None
        self._fallback_tts_error_logged = False

    def warmup(self, delay: float = 0) -> None:
        """Pre-load the TTS model so first speak() has no delay.

        Call this in a background thread during startup. Loads the ONNX
        model (~300MB) and runs a tiny synthesis to warm the inference path.

        Args:
            delay: Seconds to wait before starting warmup. Allows other
                   startup threads (coaching loop) to initialize first.
        """
        try:
            if delay > 0:
                import time as _time

                _time.sleep(delay)
            self._ensure_tts()
            # Run a tiny synthesis to warm the ONNX runtime session.
            # Must hold _speak_lock to serialize with speak()/speak_async(),
            # otherwise concurrent ONNX calls trigger access violations.
            with self._speak_lock:
                self._tts_engine.synthesize(".")
            logger.info("TTS model warmed up")
        except Exception as e:
            logger.warning(f"TTS warmup failed: {e}")

    def _ensure_tts(self) -> None:
        """Initialize TTS on first use."""
        if self._tts_engine is None:
            self._tts_engine = KokoroTTS(
                voice=self._voice,
                speed=self._speed,
                lang=self._lang,
                excitement=self._excitement,
                expressive_blend=self._expressive_blend,
            )

    def _windows_rate(self) -> int:
        """Map Kokoro speed multiplier to Windows SpeechSynthesizer rate."""
        rate = int(round((self._speed - 1.0) * 8))
        return max(-10, min(10, rate))

    def _try_windows_tts_fallback(self, text: str, blocking: bool) -> bool:
        """Fallback to built-in Windows SAPI TTS when Kokoro isn't available."""
        if os.name != "nt":
            return False

        sapi_volume = max(0, min(100, int(round(self._volume * 100))))
        script = (
            "Add-Type -AssemblyName System.Speech; "
            "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
            f"$s.Rate = {self._windows_rate()}; "
            f"$s.Volume = {sapi_volume}; "
            "$inputText = [Console]::In.ReadToEnd(); "
            "if (-not [string]::IsNullOrWhiteSpace($inputText)) { $s.Speak($inputText) }"
        )
        cmd = ["powershell.exe", "-NoProfile", "-Command", script]
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)

        try:
            if blocking:
                with self._lock:
                    self._is_speaking = True
                    self._stop_requested = False
                subprocess.run(
                    cmd,
                    input=text,
                    text=True,
                    check=False,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=creationflags,
                )
                with self._lock:
                    self._is_speaking = False
                return True

            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                text=True,
                creationflags=creationflags,
            )
            if proc.stdin is not None:
                proc.stdin.write(text)
                proc.stdin.close()

            with self._lock:
                self._windows_tts_proc = proc
                self._is_speaking = True
                self._stop_requested = False

            def _wait_proc() -> None:
                proc.wait()
                with self._lock:
                    if self._windows_tts_proc is proc:
                        self._windows_tts_proc = None
                    self._is_speaking = False

            threading.Thread(target=_wait_proc, daemon=True).start()
            return True
        except Exception as e:
            if not self._fallback_tts_error_logged:
                logger.error(f"Windows TTS fallback failed: {e}")
                self._fallback_tts_error_logged = True
            with self._lock:
                self._is_speaking = False
            return False

    @property
    def muted(self) -> bool:
        """Check if output is muted."""
        return self._muted

    @property
    def current_voice(self) -> tuple[str, str]:
        """Get current voice (id, description)."""
        for vid, desc in self.VOICES:
            if vid == self._voice:
                return (vid, desc)
        return (self._voice, self._voice)

    @property
    def speed(self) -> float:
        """Get the current speed multiplier."""
        return float(self._speed)

    @property
    def volume(self) -> float:
        """Get the current output volume multiplier in ``[0.0, 1.0]``."""
        return float(self._volume)

    def set_volume(self, volume: float) -> float:
        """Set output volume multiplier directly in ``[0.0, 1.0]``."""
        from arenamcp.settings import clamp_voice_volume

        self._volume = clamp_voice_volume(volume, default=self._volume)
        if self._settings is not None:
            self._settings.set("voice_volume", self._volume)
        return self._volume

    def toggle_mute(self) -> bool:
        """Toggle mute state.

        Returns:
            New mute state (True if now muted).
        """
        self._muted = not self._muted
        if self._muted:
            self.stop()  # Stop any current playback

        # Persist setting
        if self._settings is not None:
            self._settings.set("muted", self._muted)
        return self._muted

    def next_voice(self, step: int = 1) -> tuple[str, str]:
        """Cycle to the next voice.

        Args:
            step: Number of voices to skip (default 1).

        Returns:
            Tuple of (voice_id, description) for the new voice.
        """
        index = (self._voice_index + step) % len(self.VOICES)
        voice_id, description = self.VOICES[index]
        self.set_voice(voice_id)
        return (voice_id, description)

    # Speed presets for cycling
    SPEED_PRESETS = [1.0, 1.2, 1.4]

    def cycle_speed(self) -> float:
        """Cycle TTS speed through presets (1.0x → 1.2x → 1.4x → 1.0x).

        Returns:
            The new speed value.
        """
        try:
            idx = self.SPEED_PRESETS.index(self._speed)
            idx = (idx + 1) % len(self.SPEED_PRESETS)
        except ValueError:
            idx = 0  # Reset to 1.0x if current speed isn't a preset

        return self.set_speed(self.SPEED_PRESETS[idx])

    def set_speed(self, speed: float) -> float:
        """Set TTS speed directly.

        Args:
            speed: Speech speed multiplier.

        Returns:
            The applied speed value.
        """
        try:
            new_speed = float(speed)
        except (TypeError, ValueError):
            return self._speed

        if new_speed <= 0:
            return self._speed

        changed = new_speed != self._speed
        self._speed = new_speed

        if changed and self._tts_engine is not None:
            self._tts_engine = self._tts_engine.for_delivery(
                self._voice, self._speed, excitement=self._excitement
            )

        if self._settings is not None:
            self._settings.set("voice_speed", self._speed)
        return self._speed

    def set_voice(self, voice_id: str) -> str:
        """Set active TTS voice directly by voice ID.

        Args:
            voice_id: Identifier of the target voice (e.g. 'af_sky', 'am_adam').

        Returns:
            The applied voice ID.
        """
        voice_id = (voice_id or "").strip()
        if not voice_id:
            return self._voice

        base_id = _resolve_composite_voice(voice_id)[0]
        found = False
        for idx, (vid, _) in enumerate(self.VOICES):
            if vid == base_id:
                self._voice_index = idx
                found = True
                break

        if not found:
            logger.warning(f"Voice {voice_id} not found, ignoring.")
            return self._voice

        changed = voice_id != self._voice
        self._voice = voice_id

        if changed and self._tts_engine is not None:
            self._tts_engine = self._tts_engine.for_delivery(
                self._voice, self._speed, excitement=self._excitement
            )

        if self._settings is not None:
            self._settings.set("voice", voice_id)
        return self._voice

    def _delivery_engine(self, excitement: str = "normal"):
        engine = self._tts_engine
        if getattr(engine, "_kokoro", None) is None and hasattr(engine, "_ensure_model_loaded"):
            engine._ensure_model_loaded()
        if hasattr(engine, "for_delivery"):
            try:
                return engine.for_delivery(self._voice, self._speed, excitement=excitement)
            except TypeError:
                return engine.for_delivery(self._voice, self._speed)
        return engine

    def render_to_pcm_bytes(
        self,
        text: str,
        excitement: str = "normal",
        *,
        lead_in_seconds: float | None = None,
    ) -> tuple[bytes, float] | None:
        """Render speech directly to 24kHz mono 16-bit PCM bytes for streaming playback."""
        if self._muted:
            return None

        text = self._clean_text(text)
        if not text or not text.strip():
            return None

        with self._speak_lock:
            self._ensure_tts()
            try:
                engine = self._delivery_engine(excitement)
                samples, sample_rate = engine.synthesize(text)
            except (ImportError, FileNotFoundError) as e:
                logger.warning(
                    "Kokoro unavailable while streaming pipe audio (%s); falling back to in-process playback",
                    e,
                )
                return None

            if len(samples) == 0:
                return None

            samples = _with_lead_in(samples, sample_rate, seconds=lead_in_seconds)
            pcm_bytes = _samples_to_pcm_bytes(samples, volume=self._volume)
            duration = len(samples) / sample_rate
            return pcm_bytes, duration

    def render_to_wav_file(self, text: str, excitement: str = "normal") -> tuple[str, float] | None:
        """Render speech to a temp WAV file for parent-process playback."""
        if self._muted:
            return None

        text = self._clean_text(text)
        if not text or not text.strip():
            return None

        with self._speak_lock:
            self._ensure_tts()
            try:
                engine = self._delivery_engine(excitement)
                samples, sample_rate = engine.synthesize(text)
            except (ImportError, FileNotFoundError) as e:
                logger.warning(
                    "Kokoro unavailable while rendering pipe audio (%s); falling back to in-process playback",
                    e,
                )
                return None

            if len(samples) == 0:
                return None

            # Same lead-in as direct playback, so the first word is not
            # clipped when the parent process starts the stream.
            samples = _with_lead_in(samples, sample_rate)

            fd, path = tempfile.mkstemp(suffix=".wav", prefix="mtgacoach_pipe_")
            os.close(fd)
            with open(path, "wb") as f:
                f.write(_samples_to_wav_bytes(samples, sample_rate, volume=self._volume))

            duration = len(samples) / sample_rate
            logger.info(
                "Rendered pipe audio wav=%s duration=%.2fs text=%s...",
                path,
                duration,
                text[:50],
            )
            return path, duration

    @property
    def is_speaking(self) -> bool:
        """Check if audio is currently playing.

        Returns:
            True if speak() or speak_async() is actively playing audio.
        """
        with self._lock:
            return self._is_speaking

    def _clean_text(self, text: str) -> str:
        """Remove markdown and special characters that TTS shouldn't pronounce."""
        import re

        # Remove asterisks (bold/italic)
        text = text.replace("**", "").replace("*", "")
        # Remove hash (headers)
        text = text.replace("##", "").replace("#", "")
        # Remove backticks (code)
        text = text.replace("```", "").replace("`", "")
        # Remove ellipsis to prevent "dot dot dot" or "d d d"
        text = text.replace("...", " ")
        # Remove game-state bracket annotations like [S,NEED:1], [I,OK], [RM:creat], [T], [FLY]
        text = re.sub(r"\[[A-Z][A-Za-z0-9_,:{}/ ]*\]", "", text)
        # Remove warning emoji that TTS might try to pronounce
        text = text.replace("\u26a0\ufe0f", "Warning:")
        # Normalize short ALL-CAPS decision prefixes ("KEEP:", "MULLIGAN \u2014",
        # "TOP:", "BOTTOM:", "GRAVEYARD:", "LIBRARY:") into a standalone
        # sentence. Kokoro's ONNX model clips stop-consonants (K/M/T) at
        # the head of an utterance on some voices even with leading silence;
        # turning the prefix into its own sentence fixes the "KEEP" being
        # swallowed in mulligan advice.
        _DECISION_PREFIXES = (
            "KEEP",
            "MULLIGAN",
            "TOP",
            "BOTTOM",
            "GRAVEYARD",
            "LIBRARY",
            "SKIP",
            "ATTACK",
            "BLOCK",
            "PASS",
            "DRAW",
            "DISCARD",
        )
        text = re.sub(
            r"^\s*(" + "|".join(_DECISION_PREFIXES) + r")\s*[:\-\u2014]+\s+",
            lambda m: m.group(1).capitalize() + ". ",
            text,
        )
        return text

    def speak(self, text: str, blocking: bool = True, excitement: str = "normal") -> None:
        """Synthesize and play text as speech.

        Args:
            text: Text to speak.
            blocking: If True (default), block until audio finishes.
                     If False, same as speak_async().
            excitement: Delivery excitement level ('calm', 'normal', 'tense', 'electric').

        Raises:
            FileNotFoundError: If TTS model files not found.
            sd.PortAudioError: If no audio output device available.
        """
        # Skip if muted
        if self._muted:
            return

        # SAPI-only mode (pipe) — use Windows built-in TTS directly
        if getattr(self, "_sapi_only", False):
            if not text or not text.strip():
                return
            text = self._clean_for_tts(text)
            self._try_windows_tts_fallback(text, blocking=blocking)
            return

        text = self._clean_text(text)

        if not blocking:
            self.speak_async(text, excitement=excitement)
            return

        self._ensure_tts()

        if not text or not text.strip():
            return

        # Use speak lock to prevent overlapping speech from multiple threads
        with self._speak_lock:
            # Stop any existing playback
            self.stop()

            # Synthesize
            try:
                engine = self._delivery_engine(excitement)
                samples, sample_rate = engine.synthesize(text)
            except (ImportError, FileNotFoundError) as e:
                logger.warning(f"Kokoro unavailable ({e}); trying Windows TTS fallback")
                if self._try_windows_tts_fallback(text, blocking=True):
                    return
                raise
            if len(samples) == 0:
                return

            # Leading silence so the first word is not cut off while the
            # device starts the stream after sd.stop().
            samples = _with_lead_in(samples, sample_rate)

            with self._lock:
                self._is_speaking = True
                self._stop_requested = False

            try:
                logger.info(f"Speaking (device={self._device_index}): {text[:50]}...")
                _ensure_playback_backend()
                if _USE_WINSOUND:
                    _winsound_play_samples(samples, sample_rate, blocking=True, volume=self._volume)
                elif sd is not None:
                    play_samples = samples * self._volume if self._volume < 0.999 else samples
                    sd.play(play_samples, sample_rate, device=self._device_index)
                    sd.wait()
                else:
                    logger.error("No audio backend available")
            except Exception as e:
                logger.error(f"Audio playback failed: {e}")
            finally:
                with self._lock:
                    self._is_speaking = False

    def speak_async(self, text: str, excitement: str = "normal") -> None:
        """Synthesize and play text without blocking.

        Returns immediately. Use is_speaking property to check status
        or stop() to interrupt.

        Args:
            text: Text to speak.
            excitement: Delivery excitement level ('calm', 'normal', 'tense', 'electric').

        Raises:
            FileNotFoundError: If TTS model files not found.
        """
        self._ensure_tts()

        if not text or not text.strip():
            return

        # Use speak lock to prevent two threads from both synthesizing
        # and starting playback concurrently (race condition: both call
        # stop() before either starts, then both play simultaneously).
        with self._speak_lock:
            # Stop any existing playback
            self.stop()

            # Synthesize
            try:
                engine = self._delivery_engine(excitement)
                samples, sample_rate = engine.synthesize(text)
            except (ImportError, FileNotFoundError) as e:
                logger.warning(f"Kokoro unavailable ({e}); trying Windows TTS fallback")
                if self._try_windows_tts_fallback(text, blocking=False):
                    return
                raise
            if len(samples) == 0:
                return

            samples = _with_lead_in(samples, sample_rate)

            def _playback_worker():
                with self._lock:
                    self._is_speaking = True
                    self._stop_requested = False

                try:
                    logger.info(f"Speaking async (device={self._device_index}): {text[:50]}...")
                    _ensure_playback_backend()
                    if _USE_WINSOUND:
                        _winsound_play_samples(samples, sample_rate, blocking=True, volume=self._volume)
                    elif sd is not None:
                        play_samples = samples * self._volume if self._volume < 0.999 else samples
                        sd.play(play_samples, sample_rate, device=self._device_index)
                        sd.wait()
                    else:
                        logger.error("No audio backend available")

                except Exception as e:
                    logger.error(f"Audio playback failed: {e}")
                finally:
                    with self._lock:
                        self._is_speaking = False
                        self._playback_thread = None

            # Start playback in background thread
            with self._lock:
                self._playback_thread = threading.Thread(
                    target=_playback_worker,
                    daemon=True,
                )
                self._playback_thread.start()

    def stop(self) -> None:
        """Stop any ongoing playback.

        Safe to call even if nothing is playing.
        """
        with self._lock:
            self._stop_requested = True
            thread = self._playback_thread
            win_proc = self._windows_tts_proc
            self._windows_tts_proc = None

        # Stop audio playback
        if _USE_WINSOUND:
            try:
                if not _native_play_sound(None, _SND_PURGE):
                    winsound.PlaySound(None, winsound.SND_PURGE)
            except Exception:
                pass
        elif sd is not None:
            sd.stop()

        if win_proc is not None and win_proc.poll() is None:
            try:
                win_proc.terminate()
                win_proc.wait(timeout=0.5)
            except Exception:
                pass

        # Wait for async thread to finish
        if thread is not None:
            thread.join(timeout=1.0)

        with self._lock:
            self._is_speaking = False
