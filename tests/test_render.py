import pytest

from autoreel.database import session_scope
from autoreel.ingest import ingest_video
from autoreel.media.probe import probe_video
from autoreel.models import Clip, ClipStatus, ProcessingMode, Render
from autoreel.planning.embeddings import TfidfEmbedder
from autoreel.planning.schema import DurationRules
from autoreel.planning.service import plan_clips
from autoreel.render.service import RenderError, render_clips
from autoreel.render.settings import RenderSettings
from tests.conftest import make_test_video, needs_ffmpeg
from tests.planning_helpers import make_sentences, make_transcript

pytestmark = needs_ffmpeg

SMALL = dict(width=270, height=480, preset="ultrafast", crf=30)


@pytest.fixture
def planned(app_env, tmp_path):
    source = make_test_video(tmp_path / "talk.mp4", seconds=13, size="320x240")
    video_id = ingest_video(source, mode=ProcessingMode.SEQUENTIAL).video_id
    texts = ["Welcome to the show.", "This is part one.", "Now the second topic.", "Thanks a lot."]
    transcript = make_transcript(video_id, make_sentences(texts, seconds=2.8))
    folder = app_env.work_dir / video_id
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "transcript.json").write_text(transcript.model_dump_json(), encoding="utf-8")
    plan_clips(
        video_id,
        ProcessingMode.SEQUENTIAL,
        rules=DurationRules(min_seconds=3, preferred_seconds=5, max_seconds=7),
        use_llm=False,
        use_scenes=False,
        embedder=TfidfEmbedder(),
    )
    return video_id


@pytest.mark.parametrize("layout", ["blur", "crop", "fit"])
def test_render_all_layouts(planned, layout):
    rs = RenderSettings(layout=layout, **SMALL)
    progress = []
    results = render_clips(planned, rs, include_all=True, on_progress=lambda *a: progress.append(a))

    assert results and all(r.status == "done" for r in results)
    assert progress
    for r in results:
        info = probe_video(r.output_path)
        assert (info.width, info.height) == (270, 480)
        assert info.has_audio and info.video_codec == "h264"
        assert r.checks == []
        assert r.output_path.name.startswith("part")


def test_second_run_skips_and_force_rerenders(planned):
    rs = RenderSettings(**SMALL)
    render_clips(planned, rs, include_all=True)
    assert all(r.status == "skipped" for r in render_clips(planned, rs, include_all=True))
    assert all(r.status == "done" for r in render_clips(planned, rs, include_all=True, force=True))
    changed = RenderSettings(**{**SMALL, "theme": "boxed"})
    assert all(r.status == "done" for r in render_clips(planned, changed, include_all=True))


def test_only_approved_clips_by_default(planned):
    rs = RenderSettings(**SMALL)
    with pytest.raises(RenderError, match="No approved clips"):
        render_clips(planned, rs)
    with session_scope() as session:
        clip = session.query(Clip).first()
        clip.status = ClipStatus.APPROVED
        chosen = clip.id
    results = render_clips(planned, rs)
    assert [r.clip_id for r in results] == [chosen]
    with session_scope() as session:
        assert session.query(Render).filter_by(clip_id=chosen, status="done").count() == 1


def test_render_also_makes_a_cover(planned):
    from PIL import Image

    results = render_clips(planned, RenderSettings(**SMALL), include_all=True)
    cover = results[0].output_path.with_suffix(".jpg")
    assert cover.exists()
    with Image.open(cover) as img:
        assert img.size == (270, 480)
        top = img.crop((0, 0, 270, 40)).convert("L")
        assert top.getextrema()[1] > 0  # not a blank image


def test_cover_text_drops_part_prefix():
    from types import SimpleNamespace

    from autoreel.render.cover import cover_text_for

    clip = SimpleNamespace(title="Part 2: Grandma's Cocoa", hook="Hook")
    assert cover_text_for(clip, None) == "Grandma's Cocoa"
    post = SimpleNamespace(thumbnail_text="Part 1: Sand Falls")
    assert cover_text_for(clip, post) == "Sand Falls"
