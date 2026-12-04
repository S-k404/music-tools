"""
[EXPERIMENTAL] Local speech-to-text lyrics transcription using Whisper.

Used as an optional fallback in `mt lyrics --transcribe` when a song has no
lyrics locally or on lrclib.net. Transcription of singing over music is
inherently imperfect (misheard words, missed choruses, timing drift), so all
outputs are clearly labeled as experimental.

Supported local backends (auto-detected in order of preference):
  - mlx      : mlx-whisper (Apple Silicon Metal — fastest on macOS)
  - faster   : faster-whisper (CTranslate2 — fast on CPU/CUDA)
  - openai   : openai-whisper (PyTorch)
  - cli      : whisper-cli / whisper-cpp (whisper.cpp binary)

Optional vocal isolation:
  - demucs   : isolates vocals before transcription (--separate-vocals)
"""

import importlib.util
import json
import platform
import re
import shutil
import subprocess
import tempfile
import threading
from pathlib import Path

from common import IS_MAC, STOP
from lyrics_render import Line

BACKENDS = ("mlx", "faster", "openai", "cli")

DEFAULT_MODELS = {
    "mlx": "mlx-community/whisper-large-v3-turbo",
    "faster": "large-v3-turbo",
    "openai": "turbo",
    "cli": "",
}

# Serialize local GPU/CPU Whisper inference so multi-worker lyrics runs don't OOM.
_TRANSCRIBE_LOCK = threading.Lock()

# Common Whisper hallucinations on instrumentals, intros, outros, and silence.
_HALLUCINATION_RE = re.compile(
    r"^(?:"
    r"(?:thank\s+you|thanks)(?:\s+so\s+much)?\s+for\s+(?:watching|listening|viewing)[!.\s]*|"
    r"(?:please\s+)?(?:like\s+and\s+)?subscribe(?:\s+to\s+(?:my|our|the)\s+channel)?[!.\s]*|"
    r"subtitles?\s+by\s+.*|"
    r"captions?\s+by\s+.*|"
    r"transcribed\s+by\s+.*|"
    r"translated\s+by\s+.*|"
    r"(?:www\.|https?://)\S+|"
    r"amara\.org.*|"
    r"[\[(]\s*(?:music|instrumental|applause|laughter|silence|singing|cheering|intro|outro)\s*[\])]|"
    r"[♪♫♬♩\s.,!?…\-~～]+|"
    r"ご視聴ありがとうございました[。！!\s]*|"
    r"チャンネル登録(?:お願いします|よろしくお願いします)[。！!\s]*|"
    r"시청해\s*주셔서\s*감사합니다[.!\s]*|"
    r"구독과\s*좋아요.*|"
    r"mbc\s*뉴스.*|"
    r"请不吝点赞.*|"
    r"谢谢观看.*"
    r")$",
    re.IGNORECASE,
)

# Drop segments with very high silence probability, very low confidence, or looping compression.
MAX_NO_SPEECH_PROB = 0.65
MIN_AVG_LOGPROB = -1.25
MAX_COMPRESSION_RATIO = 2.4
MAX_CONSECUTIVE_REPEATS = 4


class WhisperError(Exception):
    """Local Whisper transcription failed."""


class WhisperUnavailable(WhisperError):
    """No local Whisper backend is installed."""


def install_hint() -> str:
    """Platform-appropriate install command for a local Whisper backend."""
    if IS_MAC and platform.machine() == "arm64":
        return (
            "No local Whisper backend is installed.\n"
            "  Recommended on Apple Silicon (fastest, native Metal):\n"
            "    pip install mlx-whisper\n"
            "  Alternatives:\n"
            "    pip install faster-whisper   (or: pip install openai-whisper)\n"
            "  Optional vocal isolation for dense mixes (--separate-vocals):\n"
            "    pip install demucs"
        )
    return (
        "No local Whisper backend is installed.\n"
        "  Install one of:\n"
        "    pip install faster-whisper\n"
        "    pip install openai-whisper\n"
        "  Optional vocal isolation for dense mixes (--separate-vocals):\n"
        "    pip install demucs"
    )


def _cli_binary() -> str | None:
    for name in ("whisper-cli", "whisper-cpp"):
        found = shutil.which(name)
        if found:
            return found
    return None


def backend_available(name: str) -> bool:
    """Return True if the named local Whisper backend is installed."""
    if name == "mlx":
        return importlib.util.find_spec("mlx_whisper") is not None
    if name == "faster":
        return importlib.util.find_spec("faster_whisper") is not None
    if name == "openai":
        return importlib.util.find_spec("whisper") is not None
    if name == "cli":
        return _cli_binary() is not None
    return False


def detect_backend(preferred: str = "auto") -> str | None:
    """Pick an installed local Whisper backend, or None if none is available."""
    preferred = (preferred or "auto").strip().lower()
    if preferred != "auto":
        if preferred not in BACKENDS:
            raise WhisperError(f"unknown whisper backend {preferred!r}; choose from: auto, {', '.join(BACKENDS)}")
        return preferred if backend_available(preferred) else None
    for name in BACKENDS:
        if backend_available(name):
            return name
    return None


def is_hallucination(text: str) -> bool:
    """True when a Whisper segment looks like a boilerplate hallucination rather than real lyrics."""
    cleaned = " ".join((text or "").split()).strip()
    if not cleaned:
        return True
    return bool(_HALLUCINATION_RE.match(cleaned))


def clean_segments(segments: list) -> list:
    """Filter hallucinated/silent Whisper segments and return synced Line objects."""
    lines = []
    prev_norm = ""
    repeat_run = 0
    for seg in segments:
        if not isinstance(seg, dict):
            continue
        text = " ".join(str(seg.get("text") or "").split()).strip()
        if not text or is_hallucination(text):
            continue
        no_speech = seg.get("no_speech_prob")
        if no_speech is not None and float(no_speech) > MAX_NO_SPEECH_PROB:
            continue
        avg_logprob = seg.get("avg_logprob")
        if avg_logprob is not None and float(avg_logprob) < MIN_AVG_LOGPROB:
            continue
        compression = seg.get("compression_ratio")
        if compression is not None and float(compression) > MAX_COMPRESSION_RATIO:
            continue
        key = text.casefold()
        if key == prev_norm:
            repeat_run += 1
            if repeat_run >= MAX_CONSECUTIVE_REPEATS:
                continue
        else:
            prev_norm = key
            repeat_run = 0
        start = seg.get("start")
        t = max(0.0, float(start)) if start is not None else None
        lines.append(Line(t, text))
    lines.sort(key=lambda l: (l.time is None, l.time or 0.0))
    return lines


def separate_vocals(audio_path: Path, tmp_dir: Path) -> Path:
    """Run Demucs two-stems vocal isolation into `tmp_dir` and return the vocals WAV path."""
    demucs = shutil.which("demucs")
    if not demucs:
        raise WhisperError("Demucs is not installed (required for --separate-vocals). Install with: pip install demucs")
    cmd = [demucs, "--two-stems=vocals", "-n", "htdemucs", "-o", str(tmp_dir), str(audio_path)]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip().splitlines()
        raise WhisperError(f"demucs vocal separation failed: {err[-1] if err else 'unknown error'}")
    vocals = list(tmp_dir.rglob("vocals.wav"))
    if not vocals:
        raise WhisperError("demucs finished but vocals.wav was not created")
    return vocals[0]


def _run_mlx(audio_path: Path, model: str, language: str) -> tuple:
    import mlx_whisper  # type: ignore

    kwargs = {"path_or_hf_repo": model, "condition_on_previous_text": False}
    if language:
        kwargs["language"] = language
    result = mlx_whisper.transcribe(str(audio_path), **kwargs)
    return result.get("segments") or [], str(result.get("language") or language or "")


def _run_faster(audio_path: Path, model: str, language: str) -> tuple:
    from faster_whisper import WhisperModel  # type: ignore

    wm = WhisperModel(model, device="auto", compute_type="default")
    kwargs = {"vad_filter": True, "condition_on_previous_text": False}
    if language:
        kwargs["language"] = language
    raw_segments, info = wm.transcribe(str(audio_path), **kwargs)
    segments = [
        {
            "start": s.start,
            "end": s.end,
            "text": s.text,
            "no_speech_prob": getattr(s, "no_speech_prob", None),
            "avg_logprob": getattr(s, "avg_logprob", None),
            "compression_ratio": getattr(s, "compression_ratio", None),
        }
        for s in raw_segments
    ]
    return segments, str(getattr(info, "language", "") or language or "")


def _run_openai(audio_path: Path, model: str, language: str) -> tuple:
    import whisper  # type: ignore

    loaded = whisper.load_model(model)
    kwargs = {"condition_on_previous_text": False, "verbose": False}
    if language:
        kwargs["language"] = language
    result = loaded.transcribe(str(audio_path), **kwargs)
    return result.get("segments") or [], str(result.get("language") or language or "")


def _run_cli(audio_path: Path, model: str, language: str, tmp_dir: Path) -> tuple:
    binary = _cli_binary()
    if not binary:
        raise WhisperUnavailable(install_hint())
    if not model:
        raise WhisperError("whisper-cli requires --whisper-model PATH (path to a ggml-*.bin model file)")
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise WhisperError("ffmpeg is required to convert audio for whisper-cli")
    wav_path = tmp_dir / "input.wav"
    conv = subprocess.run(
        [ffmpeg, "-y", "-i", str(audio_path), "-ar", "16000", "-ac", "1", "-c:a", "pcm_s16le", str(wav_path)],
        capture_output=True, text=True,
    )
    if conv.returncode != 0 or not wav_path.is_file():
        raise WhisperError("ffmpeg failed to decode audio for whisper-cli")
    out_prefix = tmp_dir / "transcript"
    cmd = [binary, "-m", model, "-f", str(wav_path), "-oj", "-of", str(out_prefix)]
    if language:
        cmd += ["-l", language]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    json_path = tmp_dir / "transcript.json"
    if proc.returncode != 0 or not json_path.is_file():
        err = (proc.stderr or proc.stdout or "").strip().splitlines()
        raise WhisperError(f"whisper-cli failed: {err[-1] if err else 'unknown error'}")
    data = json.loads(json_path.read_text(encoding="utf-8", errors="replace"))
    segments = []
    for item in data.get("transcription") or []:
        offsets = item.get("offsets") or {}
        start_ms = offsets.get("from", 0)
        segments.append({"start": float(start_ms) / 1000.0, "text": item.get("text") or ""})
    lang = str((data.get("result") or {}).get("language") or language or "")
    return segments, lang


def transcribe_audio(
    path: Path,
    *,
    backend: str = "auto",
    model: str = "",
    language: str = "",
    separate: bool = False,
) -> tuple:
    """
    [EXPERIMENTAL] Transcribe `path` locally with Whisper.
    Returns `(lines, detected_lang, source_label)`.
    Raises WhisperUnavailable if no backend is installed, or WhisperError on failure.
    """
    chosen = detect_backend(backend)
    if not chosen:
        raise WhisperUnavailable(install_hint())
    if STOP.is_set():
        raise WhisperError("stopped")

    chosen_model = (model or "").strip() or DEFAULT_MODELS[chosen]
    short_model = chosen_model.rsplit("/", 1)[-1] if chosen_model else "default"
    source_label = f"local whisper [experimental: {chosen}/{short_model}]"

    with _TRANSCRIBE_LOCK:
        if STOP.is_set():
            raise WhisperError("stopped")
        with tempfile.TemporaryDirectory(prefix="mt-whisper-") as td:
            tmp_dir = Path(td)
            audio_in = separate_vocals(path, tmp_dir) if separate else path
            if chosen == "mlx":
                raw_segments, detected_lang = _run_mlx(audio_in, chosen_model, language)
            elif chosen == "faster":
                raw_segments, detected_lang = _run_faster(audio_in, chosen_model, language)
            elif chosen == "openai":
                raw_segments, detected_lang = _run_openai(audio_in, chosen_model, language)
            else:
                raw_segments, detected_lang = _run_cli(audio_in, chosen_model, language, tmp_dir)

    lines = clean_segments(raw_segments)
    if not lines:
        raise WhisperError("no vocals detected by local Whisper (instrumental or too noisy)")
    return lines, detected_lang, source_label
