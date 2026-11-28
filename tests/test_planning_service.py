import json

import pytest

from autoreel.database import session_scope
from autoreel.models import Clip, ClipPlan, Job, ProcessingMode, Video
from autoreel.planning.embeddings import TfidfEmbedder
from autoreel.planning.schema import DurationRules, PlanningError
from autoreel.planning.service import latest_plan_clips, plan_clips
from tests.planning_helpers import COOKING, CRICKET, make_sentences, make_transcript

RULES = DurationRules(min_seconds=10, preferred_seconds=25, max_seconds=40)


@pytest.fixture
def video_id(app_env):
    with session_scope() as session:
        video = Video(original_filename="talk.mp4", stored_path="talk.mp4", has_audio=True)
        video.jobs.append(Job(mode=ProcessingMode.HYBRID))
        session.add(video)
        session.flush()
        vid = video.id
    transcript = make_transcript(vid, make_sentences(COOKING + CRICKET))
    folder = app_env.work_dir / vid
    folder.mkdir(parents=True)
    (folder / "transcript.json").write_text(transcript.model_dump_json(), encoding="utf-8")
    return vid


def run(video_id, mode, **kw):
    return plan_clips(
        video_id,
        mode,
        rules=RULES,
        use_scenes=False,
        use_llm=False,
        embedder=TfidfEmbedder(),
        **kw,
    )


def test_hybrid_plan_is_saved(video_id, app_env):
    result = run(video_id, ProcessingMode.HYBRID, max_clips=2)
    kinds = {c.kind for c in result.clips}
    assert kinds == {"sequential", "highlight"}
    assert all(c.title for c in result.clips)
    assert all(c.title.startswith("Part ") for c in result.clips if c.kind == "sequential")
    assert any("reuses_footage" in c.quality_flags for c in result.clips)

    plan, clips = latest_plan_clips(video_id)
    assert plan.mode == ProcessingMode.HYBRID
    assert len(clips) == len(result.clips)
    saved = json.loads((app_env.work_dir / video_id / "clip_plan.json").read_text())
    assert saved["plan_id"] == result.plan_id

    with session_scope() as session:
        assert session.query(Job).one().current_stage == "planned"


def test_every_clip_uses_real_timestamps(video_id):
    result = run(video_id, ProcessingMode.HIGHLIGHTS, max_clips=3)
    sentences = make_sentences(COOKING + CRICKET)
    for clip in result.clips:
        first, last = sentences[clip.first_sentence], sentences[clip.last_sentence]
        assert first.start - 0.25 <= clip.start <= first.start
        assert last.end <= clip.end <= last.end + 0.4
        assert first.text in clip.text and last.text in clip.text


def test_replanning_keeps_history(video_id):
    run(video_id, ProcessingMode.SEQUENTIAL)
    run(video_id, ProcessingMode.HIGHLIGHTS, max_clips=2)
    with session_scope() as session:
        assert session.query(ClipPlan).count() == 2
        assert session.query(Clip).count() >= 3
    plan, _ = latest_plan_clips(video_id)
    assert plan.mode == ProcessingMode.HIGHLIGHTS


def test_plan_without_transcript_fails_clearly(app_env):
    with session_scope() as session:
        video = Video(original_filename="x.mp4", stored_path="x.mp4", has_audio=True)
        session.add(video)
        session.flush()
        vid = video.id
    with pytest.raises(PlanningError, match="No transcript"):
        run(vid, ProcessingMode.HYBRID)


def test_suspense_plan_explains_cliffhanger(video_id):
    result = plan_clips(
        video_id,
        ProcessingMode.SEQUENTIAL,
        rules=RULES,
        use_scenes=False,
        use_llm=False,
        embedder=TfidfEmbedder(),
        split_style="suspense",
    )
    parts = [c for c in result.clips if c.kind == "sequential"]
    assert len(parts) >= 2
    assert any(line.startswith("Ends with suspense") for line in parts[0].explanation)
    _, saved = latest_plan_clips(video_id)
    from autoreel.database import session_scope
    from autoreel.models import ClipPlan

    with session_scope() as session:
        assert session.query(ClipPlan).first().rules["split_style"] == "suspense"
