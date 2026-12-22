import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from autoreel.database import session_scope
from autoreel.media.burned_captions import detect_burned_captions
from autoreel.models import (
    Clip,
    ClipStatus,
    PostMetadata,
    PostMetrics,
    PostStatus,
    ScheduledPost,
    Video,
    VideoOptions,
)
from autoreel.render.settings import RenderSettings
from autoreel.render.subtitles import build_ass, clip_words
from tests.conftest import needs_ffmpeg
from tests.planning_helpers import make_sentences

TEXTS = [
    "They called him trash in front of the whole academy.",
    "Nobody knew what was hidden inside his weak body.",
    "The master laughed and pushed him off the stage.",
    "Then the sky turned red over the old temple.",
    "A cold voice whispered his true name at midnight.",
    "Every rank above him started to tremble with fear.",
]


def _video(tmp_path: Path, name: str, ass_text: str | None) -> Path:
    out = tmp_path / f"{name}.mp4"
    args = [
        "ffmpeg",
        "-y",
        "-v",
        "error",
        "-f",
        "lavfi",
        "-i",
        "testsrc2=size=480x270:rate=5",
        "-t",
        "28",
    ]
    if ass_text:
        (tmp_path / "s.ass").write_text(ass_text, encoding="utf-8")
        args += ["-vf", "subtitles=s.ass"]
    args += ["-c:v", "libx264", "-preset", "ultrafast", str(out)]
    subprocess.run(args, check=True, cwd=tmp_path)
    return out


@needs_ffmpeg
def test_detects_subtitles_in_the_picture(tmp_path):
    sentences = make_sentences(TEXTS, seconds=3.0, gap=1.5)
    words = [w for s in sentences for w in s.words]
    rs = RenderSettings(width=480, height=270, theme="bold", show_hook=False, cta_text="")
    with_subs = _video(tmp_path, "subs", build_ass(clip_words(words, 0, 28), 28, rs))
    without = _video(tmp_path, "plain", None)
    assert detect_burned_captions(with_subs, sentences).has_captions
    assert not detect_burned_captions(without, sentences).has_captions


@needs_ffmpeg
def test_a_static_logo_is_not_mistaken_for_subtitles(tmp_path):
    sentences = make_sentences(TEXTS, seconds=3.0, gap=1.5)
    rs = RenderSettings(
        width=480, height=270, theme="none", show_hook=True, hook_seconds=28, cta_text=""
    )
    logo = build_ass([], 28, rs, hook="MY CHANNEL LOGO TEXT")  # same text the whole time
    assert not detect_burned_captions(_video(tmp_path, "logo", logo), sentences).has_captions


# ---------------------------------------------------------------- render without our subtitles
@needs_ffmpeg
def test_render_skips_our_subtitles_when_video_has_its_own(planned, app_env):
    from autoreel.media.video_options import set_own_subtitles
    from autoreel.render.service import render_clips

    set_own_subtitles(planned, True)
    rs = RenderSettings(width=270, height=480, preset="ultrafast", crf=32)
    results = render_clips(planned, rs, include_all=True)
    assert all(r.status == "done" for r in results)
    ass_files = list((app_env.work_dir / planned / "render").rglob("subs.ass"))
    assert ass_files and all(",Caption," not in f.read_text(encoding="utf-8") for f in ass_files)


@pytest.fixture
def planned(app_env, tmp_path):
    from tests.test_render import planned as planned_fixture  # reuse the render fixture

    return planned_fixture.__wrapped__(app_env, tmp_path)


# ---------------------------------------------------------------- repost + publishing callbacks
def _published_post(video_id="v", days_ago=1, with_metrics=None, caption="Text"):
    with session_scope() as session:
        video = session.get(Video, video_id) or Video(
            id=video_id, original_filename="v.mp4", stored_path="v.mp4"
        )
        session.merge(video)
        session.flush()
        from autoreel.models import ClipPlan, ProcessingMode

        plan = session.query(ClipPlan).filter_by(video_id=video_id).first()
        if plan is None:
            plan = ClipPlan(video_id=video_id, mode=ProcessingMode.SEQUENTIAL, embedder="tfidf")
            session.add(plan)
            session.flush()
        n = session.query(Clip).filter_by(plan_id=plan.id).count() + 1
        clip = Clip(
            plan_id=plan.id,
            video_id=video_id,
            kind="sequential",
            part_number=n,
            start=0,
            end=100,
            duration=100,
            status=ClipStatus.APPROVED,
        )
        session.add(clip)
        session.flush()
        when = datetime.now(UTC) - timedelta(days=days_ago)
        post = ScheduledPost(
            clip_id=clip.id,
            video_id=video_id,
            title=f"Part {n}",
            scheduled_at=when,
            published_at=when,
            status=PostStatus.PUBLISHED,
            media_id=f"m{n}",
            permalink="https://x",
            video_path="old.mp4",
        )
        session.add(post)
        session.add(PostMetadata(clip_id=clip.id, caption=caption, hashtags=["a"] * 3))
        session.flush()
        if with_metrics:
            session.add(
                PostMetrics(
                    post_id=post.id,
                    media_id=f"m{n}",
                    collected_at=datetime.now(UTC),
                    **with_metrics,
                )
            )
        return post.id


def test_repost_puts_a_deleted_reel_back_in_the_queue(app_env):
    from autoreel.publish.queue_fix import repost

    post_id = _published_post()
    repost(post_id)
    with session_scope() as session:
        post = session.get(ScheduledPost, post_id)
        assert post.status == PostStatus.SCHEDULED
        assert post.media_id is None and post.video_path == ""


def test_publishing_now_callback(app_env, monkeypatch):
    from autoreel.publish import publisher as pub
    from autoreel.publish.queue_fix import repost

    post_id = _published_post()
    repost(post_id)
    seen = []
    monkeypatch.setattr(
        pub, "publish_post", lambda *a, **k: pub.PublishResult(post_id, "t", "published")
    )
    pub.run_due(object(), "ig", on_start=seen.append)
    assert seen == ["Part 1"]


# ---------------------------------------------------------------- deleting videos
def test_delete_files_keeps_stats_and_everything_removes(app_env):
    from autoreel.media.deletion import DeleteError, delete_video

    app_env.ensure_dirs()
    source = app_env.uploads_dir / "full.mp4"
    source.write_bytes(b"x" * 5000)
    with session_scope() as session:
        session.add(Video(id="vid1", original_filename="full.mp4", stored_path=str(source)))
    _published_post("vid1")
    (app_env.work_dir / "vid1").mkdir(parents=True)
    (app_env.work_dir / "vid1" / "audio.wav").write_bytes(b"y" * 1000)

    result = delete_video("vid1")
    assert result.freed_bytes == 6000 and not source.exists()
    with session_scope() as session:
        assert session.get(Video, "vid1") is not None  # record kept for analytics
        assert session.get(VideoOptions, "vid1").source_deleted

    with session_scope() as session:
        post = session.query(ScheduledPost).first()
        post.status = PostStatus.SCHEDULED
    with pytest.raises(DeleteError, match="still waiting"):
        delete_video("vid1", everything=True)
    with session_scope() as session:
        session.query(ScheduledPost).first().status = PostStatus.PUBLISHED
    delete_video("vid1", everything=True)
    with session_scope() as session:
        assert session.get(Video, "vid1") is None
        assert session.query(ScheduledPost).count() == 0


def test_full_video_deleted_three_days_after_last_part(app_env):
    from autoreel.media.deletion import cleanup_finished_videos, finished_videos

    app_env.ensure_dirs()
    for vid, days in (("old", 4), ("new", 1)):
        path = app_env.uploads_dir / f"{vid}.mp4"
        path.write_bytes(b"z" * 100)
        with session_scope() as session:
            session.add(Video(id=vid, original_filename=f"{vid}.mp4", stored_path=str(path)))
        _published_post(vid, days_ago=days)
    assert finished_videos() == ["old"]
    assert [v for v, _ in cleanup_finished_videos()] == ["old"]
    assert not (app_env.uploads_dir / "old.mp4").exists()
    assert (app_env.uploads_dir / "new.mp4").exists()
    assert finished_videos() == []  # never twice


# ---------------------------------------------------------------- learning from analytics
def test_learning_needs_enough_posts_then_finds_lessons(app_env):
    from autoreel.analytics.learning import MIN_POSTS, caption_guidance, learn

    for _ in range(MIN_POSTS - 1):
        _published_post("lv", with_metrics={"views": 100, "comments": 1})
    assert not learn().ready and caption_guidance() == ""

    for i in range(4):
        _published_post(
            "lv",
            caption=f"Would you forgive him? Story {i}",
            with_metrics={"views": 900 + i, "comments": 30, "shares": 9},
        )
    lessons = learn()
    assert lessons.ready and len(lessons.examples) == 3
    assert all("forgive" in e for e in lessons.examples)
    assert any("WITH a question" in insight for insight in lessons.insights)
    assert "What worked best on this account" in caption_guidance()


def test_lessons_reach_the_caption_prompt():
    from autoreel.captions.generator import ClipText, build_prompt

    prompt = build_prompt(
        ClipText(
            transcript="t",
            title="T",
            hook="h",
            topic="x",
            summary="s",
            guidance="What worked best: questions",
        )
    )
    assert "What worked best: questions" in prompt
