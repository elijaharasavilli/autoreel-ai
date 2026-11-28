from datetime import UTC, datetime, timedelta

import pytest

from autoreel.captions.service import final_caption, generate_captions, get_post
from autoreel.database import session_scope
from autoreel.models import (
    Clip,
    ClipStatus,
    FileCleanup,
    Job,
    PostStatus,
    ProcessingMode,
    ScheduledPost,
    SeriesComment,
    Video,
)
from autoreel.planning.embeddings import TfidfEmbedder
from autoreel.planning.schema import DurationRules
from autoreel.planning.service import plan_clips
from autoreel.publish import publisher as pub
from autoreel.publish.maintenance import cleanup_posted, render_upcoming
from autoreel.publish.publisher import publish_post, run_due
from autoreel.publish.scheduler import as_local, schedule_clips
from autoreel.publish.tunnel import local_urls_for
from autoreel.series.service import get_series, hashtag_for, name_from_filename, set_series
from tests.planning_helpers import COOKING, CRICKET, make_sentences, make_transcript
from tests.test_publish import FakeInstagram

RULES = DurationRules(min_seconds=10, preferred_seconds=15, max_seconds=22)


def make_series_video(app_env, name, texts=None):
    with session_scope() as session:
        video = Video(original_filename=f"{name}.mp4", stored_path="x.mp4", has_audio=True)
        video.jobs.append(Job(mode=ProcessingMode.SEQUENTIAL))
        session.add(video)
        session.flush()
        vid = video.id
    transcript = make_transcript(vid, make_sentences(texts or COOKING + CRICKET))
    folder = app_env.work_dir / vid
    folder.mkdir(parents=True)
    (folder / "transcript.json").write_text(transcript.model_dump_json(), encoding="utf-8")
    set_series(vid, name)
    plan_clips(
        vid,
        ProcessingMode.SEQUENTIAL,
        rules=RULES,
        use_llm=False,
        use_scenes=False,
        embedder=TfidfEmbedder(),
    )
    with session_scope() as session:
        for clip in session.query(Clip).filter_by(video_id=vid).all():
            clip.status = ClipStatus.APPROVED
    generate_captions(vid, use_llm=False)
    return vid


# ------------------------------------------------------------------ names
@pytest.mark.parametrize(
    ("filename", "expected"),
    [
        ("Sand Falling.mp4", "Sand Falling"),
        ("water_falling.mov", "Water Falling"),
        ("2_5210975630010660509.mp4", None),
        ("VID_20261127_123456.mp4", None),
    ],
)
def test_series_name_from_file(filename, expected):
    assert name_from_filename(filename) == expected


def test_hashtag_and_colors(app_env):
    assert hashtag_for("Sand falling!") == "SandFalling"
    with session_scope() as session:
        a = Video(original_filename="a", stored_path="a")
        b = Video(original_filename="b", stored_path="b")
        session.add_all([a, b])
        session.flush()
        ids = a.id, b.id
    assert set_series(ids[0], "Sand Falling").color != set_series(ids[1], "Water Falling").color


# ------------------------------------------------------------------ captions
def test_caption_has_series_line_hashtag_and_next_part(app_env):
    vid = make_series_video(app_env, "Sand Falling")
    with session_scope() as session:
        parts = sorted(
            session.query(Clip).filter_by(video_id=vid, kind="sequential").all(),
            key=lambda c: c.part_number,
        )
        ids = [(c.id, c.part_number) for c in parts]
    first = final_caption(get_post(ids[0][0]))
    assert first.startswith("Sand Falling \u2022 Part 1\n")
    assert "Follow for Part 2" in first
    assert first.split("\n")[-1].startswith("#SandFalling")
    last = final_caption(get_post(ids[-1][0]))
    assert "The end!" in last


# ------------------------------------------------------------------ scheduling
def test_two_series_take_turns_two_posts_each_per_day(app_env):
    sand = make_series_video(app_env, "Sand Falling")
    water = make_series_video(app_env, "Water Falling")
    a = [o.when for o in schedule_clips(sand) if o.post_id]
    b = [o.when for o in schedule_clips(water) if o.post_id]
    assert {w.strftime("%H:%M") for w in a} == {"10:00", "18:00"}
    assert {w.strftime("%H:%M") for w in b} == {"13:00", "21:00"}
    per_day = {}
    for w in a:
        per_day[w.date()] = per_day.get(w.date(), 0) + 1
    assert max(per_day.values()) <= 2
    with session_scope() as session:
        titles = [p.title for p in session.query(ScheduledPost).all()]
    assert "Water Falling \u2022 Part 1" in titles


# ------------------------------------------------------------------ publishing order + comment
@pytest.fixture
def series_posts(app_env, monkeypatch, tmp_path):
    vid = make_series_video(app_env, "Sand Falling")
    video = tmp_path / "part.mp4"
    video.write_bytes(b"video" * 1000)
    monkeypatch.setattr(
        "autoreel.render.service.render_clip_now", lambda clip_id, settings=None: video
    )
    monkeypatch.setattr(pub, "make_cover", lambda *a, **k: None)
    monkeypatch.setattr(pub, "prepare_story_video", lambda path: path)
    outcomes = schedule_clips(vid)
    return vid, [o.post_id for o in outcomes if o.post_id]


class CommentingInstagram(FakeInstagram):
    def __init__(self):
        super().__init__()
        self.comments = []
        self.counter = 0

    def publish(self, ig_id, container_id):
        self.counter += 1
        return f"media-{self.counter}"

    def comment(self, media_id, message):
        self.comments.append((media_id, message))
        return "c1"


def _make_due(post_ids):
    with session_scope() as session:
        for pid in post_ids:
            session.get(ScheduledPost, pid).scheduled_at = datetime.now(UTC) - timedelta(minutes=1)


def test_part_waits_for_earlier_part_and_comment_links_them(series_posts):
    _, post_ids = series_posts
    fake = CommentingInstagram()
    with session_scope() as session:
        session.get(ScheduledPost, post_ids[0]).status = PostStatus.FAILED
    _make_due(post_ids[1:2])
    assert run_due(fake, "ig1", local_urls_for, sleep=lambda s: None) == []  # Part 2 waits
    with session_scope() as session:
        assert "Waiting for Part 1" in session.get(ScheduledPost, post_ids[1]).last_error
        session.get(ScheduledPost, post_ids[0]).status = PostStatus.SCHEDULED
    _make_due(post_ids[:2])
    results = run_due(fake, "ig1", local_urls_for, sleep=lambda s: None)
    assert [r.status for r in results] == ["published", "published"]
    assert len(fake.comments) == 1
    media_id, message = fake.comments[0]
    with session_scope() as session:
        part1 = session.get(ScheduledPost, post_ids[0])
        assert media_id == part1.media_id
        assert session.query(SeriesComment).one().status == "posted"
    assert "Sand Falling \u2022 Part 2 is out now!" in message and "#SandFalling" in message


def test_part_is_rendered_just_before_posting(series_posts):
    _, post_ids = series_posts
    with session_scope() as session:
        assert session.get(ScheduledPost, post_ids[0]).video_path == ""
    result = publish_post(
        post_ids[0], CommentingInstagram(), "ig1", local_urls_for, sleep=lambda s: None
    )
    assert result.status == "published"
    with session_scope() as session:
        assert session.get(ScheduledPost, post_ids[0]).video_path.endswith("part.mp4")


def test_render_ahead_only_renders_parts_due_soon(series_posts):
    _, post_ids = series_posts
    with session_scope() as session:
        posts = sorted(session.query(ScheduledPost).all(), key=lambda p: p.scheduled_at)
        soon = [
            p.title
            for p in posts
            if as_local(p.scheduled_at) <= as_local(datetime.now(UTC)) + timedelta(hours=48)
        ]
    assert render_upcoming() == soon
    assert render_upcoming() == []  # already rendered


# ------------------------------------------------------------------ cleanup
def test_posted_clips_are_deleted_after_three_days(series_posts, tmp_path):
    _, post_ids = series_posts
    files = []
    with session_scope() as session:
        for days, pid in zip((4, 1), post_ids[:2], strict=True):
            video = tmp_path / f"clip{days}.mp4"
            video.write_bytes(b"x" * 2048)
            video.with_suffix(".jpg").write_bytes(b"y" * 100)
            files.append(video)
            post = session.get(ScheduledPost, pid)
            post.status = PostStatus.PUBLISHED
            post.published_at = datetime.now(UTC) - timedelta(days=days)
            post.video_path = str(video)
    result = cleanup_posted()
    assert result.posts == 1 and result.freed_bytes == 2048 + 100
    assert not files[0].exists() and not files[0].with_suffix(".jpg").exists()
    assert files[1].exists()  # posted only 1 day ago: kept
    assert cleanup_posted().posts == 0  # never twice
    with session_scope() as session:
        assert session.query(FileCleanup).count() == 1


def test_cover_uses_series_name_and_color():
    from PIL import Image

    from autoreel.render.cover import draw_cover

    frame = Image.new("RGB", (540, 960), (40, 40, 40))
    cover = draw_cover(frame, "Sand Falling", "Part 3", "#FF7A00")
    assert cover.size == (540, 960)
    assert cover.getpixel((270, 5))[:3] == (255, 122, 0)  # series color bar
    middle = cover.crop((0, 360, 540, 600)).convert("L")
    assert middle.getextrema()[1] > 200  # bright title text in the grid-safe middle


def test_get_series_none_without_name(app_env):
    assert get_series("nope") is None
