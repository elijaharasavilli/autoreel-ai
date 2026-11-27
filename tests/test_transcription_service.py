import pytest

from autoreel.database import session_scope
from autoreel.ingest import ingest_video
from autoreel.models import Job, JobStatus, ProcessingMode, TranscriptRecord
from autoreel.transcription.engine import EngineResult
from autoreel.transcription.schema import Segment, Word
from autoreel.transcription.service import load_transcript, transcribe_video
from tests.conftest import make_test_video, needs_ffmpeg

pytestmark = needs_ffmpeg

SCRIPT = [
    (0.0, 2.0, "Welcome to the show."),
    (2.0, 4.0, "Today we talk about AI."),
    (4.0, 6.0, "Thanks for listening."),
]


def scripted_segments(start: float):
    for i, (s, e, text) in enumerate(x for x in SCRIPT if x[0] >= start):
        tokens = text.split()
        step = (e - s) / len(tokens)
        words = [
            Word(start=s + k * step, end=s + (k + 1) * step, text=" " + tok)
            for k, tok in enumerate(tokens)
        ]
        yield Segment(id=i, start=s, end=e, text=text, words=words)


class FakeEngine:
    name = "fake-engine"

    def __init__(self, fail_after: int | None = None):
        self.fail_after = fail_after
        self.starts: list[float] = []

    def transcribe(self, audio_path, start=0.0, language=None):
        self.starts.append(start)
        assert audio_path.exists()

        def gen():
            for count, seg in enumerate(scripted_segments(start)):
                if self.fail_after is not None and count == self.fail_after:
                    raise RuntimeError("simulated crash")
                yield seg

        return EngineResult(language or "en", 0.98, gen())


@pytest.fixture
def video_id(app_env, tmp_path):
    source = make_test_video(tmp_path / "talk.mp4", seconds=6)
    return ingest_video(source, mode=ProcessingMode.SEQUENTIAL).video_id


def test_transcribe_creates_all_files_and_updates_job(video_id):
    progress = []
    result = transcribe_video(video_id, engine=FakeEngine(), on_progress=progress.append)

    t = result.transcript
    assert [s.text for s in t.sentences] == [text for _, _, text in SCRIPT]
    assert t.language == "en"
    assert all(path.exists() for path in result.files.values())
    assert "00:00:02,000 --> " in result.files["srt"].read_text(encoding="utf-8")
    assert progress[-1] == 1.0

    with session_scope() as session:
        job = session.query(Job).one()
        assert job.current_stage == "transcribed"
        assert job.status == JobStatus.PENDING
        record = session.query(TranscriptRecord).one()
        assert record.sentence_count == 3
    assert load_transcript(video_id).sentences[0].text == "Welcome to the show."


def test_second_run_uses_cache(video_id):
    transcribe_video(video_id, engine=FakeEngine())
    engine = FakeEngine()
    result = transcribe_video(video_id, engine=engine)
    assert result.from_cache
    assert engine.starts == []  # the model was not run again


def test_resume_after_crash(video_id):
    with pytest.raises(RuntimeError):
        transcribe_video(video_id, engine=FakeEngine(fail_after=2))
    with session_scope() as session:
        assert session.query(Job).one().status == JobStatus.FAILED

    engine = FakeEngine()
    result = transcribe_video(video_id, engine=engine)
    assert engine.starts == [4.0]  # continued after the 2 saved segments
    assert result.resumed_from == 4.0
    assert len(result.transcript.sentences) == 3
