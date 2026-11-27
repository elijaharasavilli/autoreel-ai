"""The speech-to-text engine. faster-whisper runs fully offline after the first download."""

import wave
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from autoreel.config import Settings, get_settings
from autoreel.media.tools import MediaError
from autoreel.transcription.schema import Segment, Word

SAMPLE_RATE = 16000


class TranscriptionError(MediaError):
    """Transcription could not run or finish."""


@dataclass
class EngineResult:
    language: str
    language_probability: float
    segments: Iterator[Segment]  # produced lazily, one by one, while the model works


class TranscriptionEngine(Protocol):
    name: str

    def transcribe(
        self, audio_path: Path, start: float = 0.0, language: str | None = None
    ) -> EngineResult: ...


def read_wav(path: Path, start: float = 0.0):
    """Load our 16 kHz mono 16-bit WAV as float32 samples, without PyAV.

    Newer PyAV versions broke faster-whisper's own audio loader, and our
    audio.wav already has the exact format Whisper needs, so we read it directly.
    16 kHz mono float32 is about 230 MB per hour of audio, which fits in RAM.
    """
    import numpy as np

    with wave.open(str(path), "rb") as wav:
        if wav.getframerate() != SAMPLE_RATE or wav.getnchannels() != 1 or wav.getsampwidth() != 2:
            raise TranscriptionError(
                f"{path.name} must be 16 kHz mono 16-bit WAV. Delete it and run again."
            )
        first_frame = min(int(start * SAMPLE_RATE), wav.getnframes())
        wav.setpos(first_frame)
        raw = wav.readframes(wav.getnframes() - first_frame)
    return np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0


class FasterWhisperEngine:
    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()
        s = self.settings
        self.name = f"faster-whisper/{s.whisper_model}/{s.whisper_compute_type}"
        self._model = None

    def _load(self):
        if self._model is None:
            try:
                from faster_whisper import WhisperModel
            except ImportError as exc:
                raise TranscriptionError(
                    "faster-whisper is not installed. Run: pip install -r requirements.txt"
                ) from exc
            s = self.settings
            # First run downloads the model (small is about 460 MB) into HF_HOME.
            self._model = WhisperModel(
                s.whisper_model,
                device=s.whisper_device,
                compute_type=s.whisper_compute_type,
                cpu_threads=s.whisper_cpu_threads,
            )
        return self._model

    def transcribe(
        self, audio_path: Path, start: float = 0.0, language: str | None = None
    ) -> EngineResult:
        model = self._load()
        audio = read_wav(audio_path, start)

        raw_segments, info = model.transcribe(
            audio,
            language=language,
            beam_size=self.settings.whisper_beam_size,
            word_timestamps=True,
            vad_filter=True,  # skips silence: faster and fewer made-up words
            vad_parameters={"min_silence_duration_ms": 500},
            condition_on_previous_text=False,  # avoids repeating-text loops
            initial_prompt=self.settings.whisper_initial_prompt or None,
        )

        def convert() -> Iterator[Segment]:
            for index, seg in enumerate(raw_segments):
                words = [
                    Word(
                        start=w.start + start,
                        end=w.end + start,
                        text=w.word,
                        probability=w.probability,
                    )
                    for w in (seg.words or [])
                ]
                yield Segment(
                    id=index,
                    start=seg.start + start,
                    end=seg.end + start,
                    text=seg.text.strip(),
                    words=words,
                    avg_logprob=seg.avg_logprob,
                    no_speech_prob=seg.no_speech_prob,
                )

        return EngineResult(info.language, info.language_probability, convert())
