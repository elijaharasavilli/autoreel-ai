import wave

import pytest

from autoreel.database import session_scope
from autoreel.ingest import ingest_video
from autoreel.media.audio import extract_audio
from autoreel.media.tools import MediaError
from autoreel.models import Job, JobStatus, ProcessingMode, Video
from tests.conftest import make_test_video, needs_ffmpeg

pytestmark = needs_ffmpeg


def test_ingest_copies_video_and_creates_job(app_env, tmp_path):
    source = make_test_video(tmp_path / "talk.mp4")
    result = ingest_video(source, mode=ProcessingMode.SEQUENTIAL)

    assert source.exists()  # original is preserved
    assert result.stored_path.exists()
    assert result.stored_path.parent == app_env.uploads_dir

    with session_scope() as session:
        video = session.get(Video, result.video_id)
        assert video.original_filename == "talk.mp4"
        assert video.has_audio
        job = session.query(Job).one()
        assert job.mode == ProcessingMode.SEQUENTIAL
        assert job.status == JobStatus.PENDING


def test_ingest_without_copy_uses_original(app_env, tmp_path):
    source = make_test_video(tmp_path / "big.mp4")
    result = ingest_video(source, copy=False)
    assert result.stored_path == source.resolve()
    assert result.job_id is None
    assert not any(app_env.uploads_dir.iterdir())


def test_extract_audio_is_16khz_mono(tmp_path):
    source = make_test_video(tmp_path / "talk.mp4", seconds=2)
    wav_path = extract_audio(source, tmp_path / "out" / "audio.wav")

    with wave.open(str(wav_path)) as wav:
        assert wav.getframerate() == 16000
        assert wav.getnchannels() == 1
        assert wav.getnframes() / 16000 == pytest.approx(2.0, abs=0.2)


def test_extract_audio_fails_cleanly_without_audio(tmp_path):
    source = make_test_video(tmp_path / "silent.mp4", audio=False)
    output = tmp_path / "audio.wav"
    with pytest.raises(MediaError):
        extract_audio(source, output)
    assert not output.exists()
    assert not (tmp_path / "audio.partial.wav").exists()


def test_read_wav_matches_extracted_audio(tmp_path):
    from autoreel.transcription.engine import read_wav

    source = make_test_video(tmp_path / "talk.mp4", seconds=2)
    wav_path = extract_audio(source, tmp_path / "audio.wav")

    samples = read_wav(wav_path)
    assert samples.dtype.name == "float32"
    assert len(samples) == pytest.approx(32000, abs=3200)  # 2 s at 16 kHz
    assert 0 < abs(samples).max() <= 1.0  # the beep is there, values in range

    later = read_wav(wav_path, start=1.0)
    assert len(later) == pytest.approx(len(samples) - 16000, abs=10)


def test_long_clip_gets_a_short_story_version(tmp_path):
    from autoreel.media.probe import probe_video
    from autoreel.publish.publisher import prepare_story_video

    short = make_test_video(tmp_path / "short.mp4", seconds=5)
    assert prepare_story_video(short) == short
    long = make_test_video(tmp_path / "long.mp4", seconds=63, size="160x120")
    story = prepare_story_video(long)
    assert story != long and story.name == "long.story.mp4"
    assert probe_video(story).duration_seconds <= 60.5
