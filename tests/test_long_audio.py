"""A long video is heard in pieces, so it never needs gigabytes of RAM at once."""

import wave
from types import SimpleNamespace

import numpy as np
import pytest

from autoreel.transcription import engine as engine_module
from autoreel.transcription.engine import (
    SAMPLE_RATE,
    FasterWhisperEngine,
    audio_chunks,
    read_wav,
)


def write_wav(path, samples):
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(SAMPLE_RATE)
        wav.writeframes((samples * 32767).astype(np.int16).tobytes())
    return path


def speech(seconds, quiet_every=7.0):
    """Noise with a silent second every few seconds, like pauses between sentences."""
    rng = np.random.default_rng(1)
    samples = rng.uniform(-0.5, 0.5, int(seconds * SAMPLE_RATE)).astype(np.float32)
    for at in np.arange(quiet_every, seconds, quiet_every):
        samples[int(at * SAMPLE_RATE) : int((at + 1) * SAMPLE_RATE)] = 0
    return samples


class FakeModel:
    """Says one segment per piece and remembers what it was given."""

    def __init__(self, silent_pieces=0):
        self.calls = []
        self.silent_pieces = silent_pieces

    def transcribe(self, audio, language=None, **options):
        self.calls.append((len(audio) / SAMPLE_RATE, language))
        silent = len(self.calls) <= self.silent_pieces
        word = SimpleNamespace(start=1.0, end=2.0, word=" hi", probability=0.9)
        seg = SimpleNamespace(
            start=1.0, end=2.0, text=" hi", words=[word], avg_logprob=-0.1, no_speech_prob=0.0
        )
        info = SimpleNamespace(
            language=language or ("en" if silent else "te"),
            language_probability=0.9,
            duration_after_vad=0 if silent else 100,
        )
        return iter([] if silent else [seg]), info


@pytest.fixture
def small_chunks(monkeypatch):
    monkeypatch.setattr(engine_module, "CHUNK_SECONDS", 60.0)
    monkeypatch.setattr(engine_module, "CUT_SEARCH_SECONDS", 15.0)


def engine_with(model):
    engine = FasterWhisperEngine()
    engine._model = model
    return engine


def test_pieces_cover_everything_and_cut_in_silence(tmp_path, small_chunks):
    path = write_wav(tmp_path / "a.wav", speech(200))
    pieces = list(audio_chunks(path))
    assert len(pieces) > 2
    assert np.array_equal(np.concatenate([a for _, a in pieces]), read_wav(path))
    for start, audio in pieces[:-1]:
        assert len(audio) <= 60 * SAMPLE_RATE
        assert np.abs(audio[-1000:]).max() == 0  # the cut is inside a pause
        assert start + len(audio) / SAMPLE_RATE < 200


def test_short_audio_stays_in_one_piece(tmp_path, small_chunks):
    path = write_wav(tmp_path / "a.wav", speech(70))
    assert len(list(audio_chunks(path))) == 1


def test_times_ids_and_language_go_on_across_pieces(tmp_path, small_chunks):
    path = write_wav(tmp_path / "a.wav", speech(200))
    starts = [s for s, _ in audio_chunks(path)]
    model = FakeModel()
    result = engine_with(model).transcribe(path)
    segments = list(result.segments)
    assert result.language == "te"
    assert [s.id for s in segments] == list(range(len(starts)))
    assert [s.start for s in segments] == pytest.approx([s + 1.0 for s in starts])
    assert [s.words[0].end for s in segments] == pytest.approx([s + 2.0 for s in starts])
    assert [lang for _, lang in model.calls] == [None] + ["te"] * (len(starts) - 1)


def test_resume_starts_in_the_middle(tmp_path, small_chunks):
    path = write_wav(tmp_path / "a.wav", speech(200))
    segments = list(engine_with(FakeModel()).transcribe(path, start=150.0, language="hi").segments)
    assert [s.start for s in segments] == pytest.approx([151.0])


def test_a_silent_opening_does_not_choose_the_language(tmp_path, small_chunks):
    path = write_wav(tmp_path / "a.wav", speech(200))
    model = FakeModel(silent_pieces=1)
    result = engine_with(model).transcribe(path)
    assert result.language == "te"
    segments = list(result.segments)
    assert model.calls[1][1] is None and model.calls[2][1] == "te"
    assert len(segments) == len(list(audio_chunks(path))) - 1


def test_audio_without_any_sound_still_finishes(tmp_path, small_chunks):
    path = write_wav(tmp_path / "a.wav", np.zeros(200 * SAMPLE_RATE, dtype=np.float32))
    assert list(engine_with(FakeModel(silent_pieces=99)).transcribe(path).segments) == []
