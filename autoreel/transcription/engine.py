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
CHUNK_SECONDS = 300.0  # the model hears 5 minutes at a time, so a long video fits in RAM
CUT_SEARCH_SECONDS = 30.0  # the cut goes to the quietest moment in the last 30 s of a chunk
QUIET_SECONDS = 0.4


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


def _check_format(wav: wave.Wave_read, path: Path) -> None:
    if wav.getframerate() != SAMPLE_RATE or wav.getnchannels() != 1 or wav.getsampwidth() != 2:
        raise TranscriptionError(
            f"{path.name} must be 16 kHz mono 16-bit WAV. Delete it and run again."
        )


def wav_seconds(path: Path) -> float:
    with wave.open(str(path), "rb") as wav:
        _check_format(wav, path)
        return wav.getnframes() / SAMPLE_RATE


def read_wav(path: Path, start: float = 0.0, seconds: float | None = None):
    """Load our 16 kHz mono 16-bit WAV as float32 samples, without PyAV.

    Newer PyAV versions broke faster-whisper's own audio loader, and our
    audio.wav already has the exact format Whisper needs, so we read it directly.
    `seconds` limits how much is read (None = to the end).
    """
    import numpy as np

    with wave.open(str(path), "rb") as wav:
        _check_format(wav, path)
        first_frame = min(int(start * SAMPLE_RATE), wav.getnframes())
        frames = wav.getnframes() - first_frame
        if seconds is not None:
            frames = min(frames, int(seconds * SAMPLE_RATE))
        wav.setpos(first_frame)
        raw = wav.readframes(frames)
    return np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0


def quietest_cut(audio) -> int:
    """Sample number of the quietest moment near the end, so a cut never splits a word."""
    import numpy as np

    window = int(QUIET_SECONDS * SAMPLE_RATE)
    first = max(len(audio) - int(CUT_SEARCH_SECONDS * SAMPLE_RATE), 0)
    tail = audio[first:].astype(np.float64)
    if len(tail) <= window:
        return len(audio)
    total = np.concatenate(([0.0], np.cumsum(tail * tail)))
    loudness = total[window:] - total[:-window]
    return first + int(np.argmin(loudness)) + window // 2


def audio_chunks(path: Path, start: float = 0.0) -> Iterator[tuple[float, object]]:
    """(start in seconds, samples) pieces of about CHUNK_SECONDS, cut at quiet moments."""
    end = wav_seconds(path)
    while end - start > 0:
        last = end - start <= CHUNK_SECONDS + CUT_SEARCH_SECONDS  # no tiny piece at the end
        audio = read_wav(path, start, None if last else CHUNK_SECONDS)
        if not len(audio):
            return
        if not last:
            audio = audio[: quietest_cut(audio)]
        yield start, audio
        if last:
            return
        start += len(audio) / SAMPLE_RATE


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

    def _hear(self, model, audio, language: str | None):
        return model.transcribe(
            audio,
            language=language,
            beam_size=self.settings.whisper_beam_size,
            word_timestamps=True,
            vad_filter=True,  # skips silence: faster and fewer made-up words
            vad_parameters={"min_silence_duration_ms": 500},
            condition_on_previous_text=False,  # avoids repeating-text loops
            initial_prompt=self.settings.whisper_initial_prompt or None,
        )

    def transcribe(
        self, audio_path: Path, start: float = 0.0, language: str | None = None
    ) -> EngineResult:
        """Hear the audio piece by piece.

        faster-whisper prepares everything it is given at once: an hour of speech needs
        gigabytes of RAM ("Unable to allocate 1.12 GiB"). Five minutes need far less.
        """
        model = self._load()
        chunks = audio_chunks(audio_path, start)
        offset, audio = next(chunks, (start, read_wav(audio_path, start)))
        raw_segments, info = self._hear(model, audio, language)
        if language is None:  # silent pieces say nothing about the language: try the next one
            while info.duration_after_vad == 0 and (following := next(chunks, None)):
                offset, audio = following
                raw_segments, info = self._hear(model, audio, None)
        heard_language = language or info.language

        def convert() -> Iterator[Segment]:
            index = 0
            piece = (offset, raw_segments)
            while piece:
                shift, raw = piece
                for seg in raw:
                    yield _to_segment(index, seg, shift)
                    index += 1
                following = next(chunks, None)
                piece = following and (
                    following[0],
                    self._hear(model, following[1], heard_language)[0],
                )

        return EngineResult(info.language, info.language_probability, convert())


def _to_segment(index: int, seg, shift: float) -> Segment:
    """faster-whisper's segment in our format, with times counted from the video's start."""
    words = [
        Word(start=w.start + shift, end=w.end + shift, text=w.word, probability=w.probability)
        for w in (seg.words or [])
    ]
    return Segment(
        id=index,
        start=seg.start + shift,
        end=seg.end + shift,
        text=seg.text.strip(),
        words=words,
        avg_logprob=seg.avg_logprob,
        no_speech_prob=seg.no_speech_prob,
    )
