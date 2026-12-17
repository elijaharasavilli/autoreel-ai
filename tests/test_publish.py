import io
import json
import urllib.error
import urllib.request
from datetime import UTC, datetime, time, timedelta
from pathlib import Path

import pytest

from autoreel.captions.service import generate_captions
from autoreel.database import session_scope
from autoreel.models import (
    Clip,
    ClipStatus,
    Job,
    PostStatus,
    ProcessingMode,
    Render,
    ScheduledPost,
    Video,
)
from autoreel.planning.embeddings import TfidfEmbedder
from autoreel.planning.schema import DurationRules
from autoreel.planning.service import plan_clips
from autoreel.publish import publisher
from autoreel.publish.account import connect, get_client, load_account, save_account
from autoreel.publish.instagram import InstagramClient, InstagramError
from autoreel.publish.publisher import dry_run_report, publish_post, recover_stale, run_due
from autoreel.publish.scheduler import (
    ScheduleError,
    cancel_post,
    free_slots,
    list_queue,
    reschedule_post,
    schedule_clips,
)
from autoreel.publish.tunnel import SingleFileServer, local_urls_for
from tests.planning_helpers import COOKING, CRICKET, make_sentences, make_transcript

IST = datetime(2026, 11, 27, 9, 0).astimezone().tzinfo


# ------------------------------------------------------------------ helpers
class FakeInstagram:
    """Behaves like Instagram: downloads the video from the URL, then publishes."""

    def __init__(self, statuses=("IN_PROGRESS", "FINISHED"), fail=None, used=0):
        self.statuses = list(statuses)
        self.fail = fail
        self.used = used
        self.downloaded = []
        self.published = []
        self.captions = []
        self.cover_urls = []
        self.thumb_offsets = []

    def publishing_limit(self, ig_id):
        return self.used, 100

    def create_reel(
        self, ig_id, video_url, caption, share_to_feed, cover_url=None, thumb_offset_ms=None
    ):
        self.cover_urls.append(cover_url)
        self.thumb_offsets.append(thumb_offset_ms)
        if self.fail:
            raise self.fail
        with urllib.request.urlopen(video_url, timeout=10) as response:
            self.downloaded.append(len(response.read()))
        self.captions.append(caption)
        return "container-1"

    def create_story(self, ig_id, video_url):
        if getattr(self, "story_fail", None):
            raise self.story_fail
        self.story_urls = getattr(self, "story_urls", []) + [video_url]
        return "story-container"

    def container_status(self, container_id):
        code = self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]
        return code, ""

    def publish(self, ig_id, container_id):
        self.published.append(container_id)
        return "media-1"

    def media_info(self, media_id):
        return {"permalink": "https://www.instagram.com/reel/abc/"}


@pytest.fixture
def ready_video(app_env, tmp_path):
    with session_scope() as session:
        video = Video(original_filename="talk.mp4", stored_path="talk.mp4", has_audio=True)
        video.jobs.append(Job(mode=ProcessingMode.SEQUENTIAL))
        session.add(video)
        session.flush()
        vid = video.id
    transcript = make_transcript(vid, make_sentences(COOKING + CRICKET))
    folder = app_env.work_dir / vid
    folder.mkdir(parents=True)
    (folder / "transcript.json").write_text(transcript.model_dump_json(), encoding="utf-8")
    plan_clips(
        vid,
        ProcessingMode.SEQUENTIAL,
        rules=DurationRules(min_seconds=10, preferred_seconds=25, max_seconds=40),
        use_llm=False,
        use_scenes=False,
        embedder=TfidfEmbedder(),
    )
    with session_scope() as session:
        for i, clip in enumerate(session.query(Clip).all()):
            clip.status = ClipStatus.APPROVED
            mp4 = tmp_path / f"clip{i}.mp4"
            mp4.write_bytes(b"fake video bytes " * 1000)
            session.add(
                Render(
                    clip_id=clip.id,
                    video_id=vid,
                    output_path=str(mp4),
                    settings_hash="x",
                    status="done",
                )
            )
    generate_captions(vid, use_llm=False)
    return vid


def _one_post(video_id):
    outcomes = schedule_clips(video_id, start_at=datetime.now().astimezone() - timedelta(hours=1))
    return outcomes[0].post_id


# ------------------------------------------------------------------ scheduling
def test_free_slots_respect_times_and_daily_limit():
    start = datetime(2026, 11, 27, 11, 0, tzinfo=IST)
    times = [time(10, 0), time(18, 0), time(21, 0)]
    slots = free_slots(start, times, max_per_day=2, taken=[])
    first = [next(slots) for _ in range(4)]
    assert [(s.day, s.hour) for s in first] == [(27, 18), (27, 21), (28, 10), (28, 18)]


def test_free_slots_skip_taken_times():
    start = datetime(2026, 11, 27, 8, 0, tzinfo=IST)
    taken = [datetime(2026, 11, 27, 10, 0, tzinfo=IST)]
    slots = free_slots(start, [time(10, 0), time(18, 0)], 2, taken)
    assert next(slots).hour == 18
    assert next(slots).day == 28


def test_schedule_queues_parts_in_order_and_never_twice(ready_video):
    outcomes = schedule_clips(ready_video)
    queued = [o for o in outcomes if o.post_id]
    assert len(queued) >= 2
    assert [o.when for o in queued] == sorted(o.when for o in queued)
    again = schedule_clips(ready_video)
    assert all(o.post_id is None and "already" in o.skipped_reason for o in again)


def test_overlapping_footage_is_not_posted_twice(ready_video):
    with session_scope() as session:
        a, b = session.query(Clip).order_by(Clip.part_number).limit(2).all()
        b.overlaps = [a.id]
        a_id, b_id = a.id, b.id
    schedule_clips(ready_video, clip_ids=[a_id])
    outcome = schedule_clips(ready_video, clip_ids=[b_id])[0]
    assert outcome.post_id is None and "same footage" in outcome.skipped_reason


def test_nothing_ready_gives_clear_error(app_env):
    with pytest.raises(ScheduleError, match="approved \\+ caption"):
        schedule_clips("missing-video")


def test_cancel_and_reschedule(ready_video):
    post_id = schedule_clips(ready_video)[0].post_id
    cancel_post(post_id)
    assert list_queue()[0].status == PostStatus.CANCELLED
    reschedule_post(post_id, datetime(2026, 12, 1, 18, 0).astimezone())
    assert [p.status for p in list_queue() if p.id == post_id] == [PostStatus.SCHEDULED]


# ------------------------------------------------------------------ publishing
def test_publish_downloads_video_and_saves_permalink(ready_video):
    post_id = _one_post(ready_video)
    fake = FakeInstagram()
    result = publish_post(post_id, fake, "ig1", local_urls_for, sleep=lambda s: None)

    assert result.status == "published"
    assert fake.downloaded == [len(b"fake video bytes " * 1000)]
    assert "Follow for more!" in fake.captions[0]
    with session_scope() as session:
        post = session.get(ScheduledPost, post_id)
        assert post.status == PostStatus.PUBLISHED
        assert post.permalink.startswith("https://www.instagram.com/")
        assert post.caption == fake.captions[0]


def test_post_is_never_published_twice(ready_video):
    post_id = _one_post(ready_video)
    publish_post(post_id, FakeInstagram(), "ig1", local_urls_for, sleep=lambda s: None)
    fake = FakeInstagram()
    result = publish_post(post_id, fake, "ig1", local_urls_for, sleep=lambda s: None)
    assert result.status == "skipped" and fake.published == []


def test_temporary_problem_retries_then_gives_up(ready_video):
    post_id = _one_post(ready_video)
    boom = InstagramError("server busy", transient=True)
    for expected in ["retry", "retry", "failed"]:
        with session_scope() as session:
            session.get(ScheduledPost, post_id).scheduled_at = datetime.now(UTC)
        result = publish_post(post_id, FakeInstagram(fail=boom), "ig1", local_urls_for)
        assert result.status == expected
    with session_scope() as session:
        assert session.get(ScheduledPost, post_id).attempts == 3


def _fresh_render(monkeypatch, post_id):
    """Stand-in for making the clip again (the test video has no real source file)."""
    with session_scope() as session:
        path = session.get(ScheduledPost, post_id).video_path
    remade = []
    monkeypatch.setattr(
        "autoreel.render.service.render_clip_now",
        lambda clip_id, settings=None: remade.append(clip_id) or Path(path),
    )
    return remade


def test_instagram_processing_error_retries_once_with_a_fresh_video(ready_video, monkeypatch):
    post_id = _one_post(ready_video)
    remade = _fresh_render(monkeypatch, post_id)
    result = publish_post(
        post_id, FakeInstagram(statuses=["ERROR"]), "ig1", local_urls_for, sleep=lambda s: None
    )
    assert result.status == "retry"  # e.g. "error code 2207077": often a hiccup at Instagram
    assert "could not process" in result.message and "freshly made" in result.message
    with session_scope() as session:
        post = session.get(ScheduledPost, post_id)
        assert post.video_path == ""  # made again before the next try
        post.scheduled_at = datetime.now(UTC)
    again = publish_post(
        post_id, FakeInstagram(statuses=["ERROR"]), "ig1", local_urls_for, sleep=lambda s: None
    )
    assert again.status == "failed"  # twice: it needs a human look
    assert len(remade) == 1


def test_processing_error_then_success(ready_video, monkeypatch):
    post_id = _one_post(ready_video)
    _fresh_render(monkeypatch, post_id)
    publish_post(
        post_id, FakeInstagram(statuses=["ERROR"]), "ig1", local_urls_for, sleep=lambda s: None
    )
    with session_scope() as session:
        session.get(ScheduledPost, post_id).scheduled_at = datetime.now(UTC)
    result = publish_post(post_id, FakeInstagram(), "ig1", local_urls_for, sleep=lambda s: None)
    assert result.status == "published"


def test_daily_limit_waits_instead_of_failing(ready_video):
    post_id = _one_post(ready_video)
    result = publish_post(post_id, FakeInstagram(used=100), "ig1", local_urls_for)
    assert result.status == "retry"


def test_run_due_publishes_only_due_posts(ready_video):
    outcomes = schedule_clips(ready_video)  # future slots
    assert run_due(FakeInstagram(), "ig1", local_urls_for, sleep=lambda s: None) == []
    with session_scope() as session:
        session.get(ScheduledPost, outcomes[0].post_id).scheduled_at = datetime.now(UTC)
    results = run_due(FakeInstagram(), "ig1", local_urls_for, sleep=lambda s: None)
    assert [r.status for r in results] == ["published"]


def test_stuck_posts_are_recovered(ready_video):
    post_id = _one_post(ready_video)
    with session_scope() as session:
        post = session.get(ScheduledPost, post_id)
        post.status = PostStatus.PUBLISHING
        post.scheduled_at = datetime.now(UTC) - timedelta(hours=2)
    assert recover_stale() == 1
    assert [p.status for p in list_queue()][0] == PostStatus.SCHEDULED


def test_dry_run_changes_nothing(ready_video):
    post_id = _one_post(ready_video)
    report = dry_run_report()
    assert report and report[0].status == "dry-run"
    with session_scope() as session:
        assert session.get(ScheduledPost, post_id).status == PostStatus.SCHEDULED


# ------------------------------------------------------------------ account + client
class FakeClient:
    refreshed = 0
    pages = [{"id": "1789", "username": "the.story.loop"}]

    def __init__(self, token, version, host="graph.facebook.com"):
        self.token = token
        self.host = host

    @property
    def uses_instagram_login(self):
        return self.host == "graph.instagram.com"

    def me(self):
        return {"user_id": "1789", "username": "the.story.loop"}

    def account_info(self, ig_id):
        return {"id": ig_id, "username": "the.story.loop"}

    def find_instagram_accounts(self):
        return FakeClient.pages

    def refresh_token(self):
        FakeClient.refreshed += 1
        return {"access_token": "new-token"}


def test_unified_login_with_account_id(app_env):
    account = connect("EAA-token", "1789", client_cls=FakeClient)
    assert (account.user_id, account.username) == ("1789", "the.story.loop")
    assert load_account().host == "graph.facebook.com"


def test_unified_login_finds_account_automatically(app_env):
    assert connect("EAA-token", client_cls=FakeClient).user_id == "1789"
    FakeClient.pages = []
    try:
        with pytest.raises(InstagramError, match="AUTOREEL_INSTAGRAM_ACCOUNT_ID"):
            connect("EAA-token", client_cls=FakeClient)
    finally:
        FakeClient.pages = [{"id": "1789", "username": "the.story.loop"}]


def test_system_user_token_is_never_refreshed(app_env):
    account = connect("EAA-token", "1789", client_cls=FakeClient)
    account.saved_at = datetime.now(UTC) - timedelta(days=90)
    save_account(account)
    before = FakeClient.refreshed
    client, same = get_client(client_cls=FakeClient)
    assert FakeClient.refreshed == before and same.access_token == "EAA-token"


def test_instagram_login_token_is_refreshed_when_old(app_env, monkeypatch):
    from autoreel.config import get_settings

    monkeypatch.setenv("AUTOREEL_INSTAGRAM_API_HOST", "graph.instagram.com")
    get_settings.cache_clear()
    account = connect("IG-token", client_cls=FakeClient)
    assert account.host == "graph.instagram.com"
    account.saved_at = datetime.now(UTC) - timedelta(days=8)
    save_account(account)
    client, refreshed = get_client(client_cls=FakeClient)
    assert refreshed.access_token == "new-token" and client.token == "new-token"
    get_settings.cache_clear()


def test_client_uses_the_right_host():
    assert InstagramClient("t").host == "graph.facebook.com"
    assert InstagramClient("t", host="https://graph.instagram.com/").uses_instagram_login


def test_instagram_errors_are_classified():
    def http_error(status, body):
        return urllib.error.HTTPError("u", status, "x", {}, io.BytesIO(json.dumps(body).encode()))

    busy = InstagramClient._error_from(http_error(500, {"error": {"code": 2, "message": "Busy"}}))
    assert busy.transient
    bad = InstagramClient._error_from(
        http_error(400, {"error": {"code": 190, "message": "Invalid token"}})
    )
    assert not bad.transient and "Invalid token" in str(bad)


def test_missing_token_is_explained():
    with pytest.raises(InstagramError, match="Connect your account"):
        InstagramClient("")


# ------------------------------------------------------------------ file server
def test_file_server_serves_only_the_secret_path_and_supports_ranges(tmp_path):
    video = tmp_path / "clip.mp4"
    video.write_bytes(bytes(range(256)) * 10)
    server = SingleFileServer(video)
    port = server.start()
    try:
        base = f"http://127.0.0.1:{port}"
        with urllib.request.urlopen(base + server.url_path) as r:
            assert r.read() == video.read_bytes()
        req = urllib.request.Request(base + server.url_path, headers={"Range": "bytes=10-19"})
        with urllib.request.urlopen(req) as r:
            assert r.status == 206 and r.read() == video.read_bytes()[10:20]
        with pytest.raises(urllib.error.HTTPError):
            urllib.request.urlopen(base + "/clip.mp4")
    finally:
        server.stop()


def test_publisher_module_constants_are_sane():
    assert publisher.MAX_ATTEMPTS >= 2


def test_chosen_time_is_used_exactly_even_with_seconds(ready_video):
    chosen = datetime.now().astimezone().replace(second=47) - timedelta(minutes=5)
    outcomes = schedule_clips(ready_video, start_at=chosen)
    assert outcomes[0].when == chosen.replace(second=0, microsecond=0)
    assert outcomes[1].when > outcomes[0].when  # the rest go to the next free slots


def test_clip_with_empty_caption_is_not_ready(ready_video):
    from autoreel.models import PostMetadata

    with session_scope() as session:
        for post in session.query(PostMetadata).all():
            post.caption = ""
    with pytest.raises(ScheduleError, match="No clips ready"):
        schedule_clips(ready_video)


def test_cover_is_sent_with_the_reel(ready_video, monkeypatch, tmp_path):
    from PIL import Image

    from autoreel.publish import publisher as pub

    cover = tmp_path / "cover.jpg"
    Image.new("RGB", (108, 192), "purple").save(cover)
    monkeypatch.setattr(pub, "make_cover", lambda clip_id, settings=None: cover)
    post_id = _one_post(ready_video)
    fake = FakeInstagram()
    assert (
        publish_post(post_id, fake, "ig1", local_urls_for, sleep=lambda s: None).status
        == "published"
    )
    assert fake.cover_urls[0] and fake.cover_urls[0].endswith("cover.jpg")
    assert fake.downloaded  # the video was fetched through the same temporary link


def test_without_cover_a_later_frame_is_used(ready_video):
    post_id = _one_post(ready_video)  # fake source video: cover cannot be made
    fake = FakeInstagram()
    publish_post(post_id, fake, "ig1", local_urls_for, sleep=lambda s: None)
    assert fake.cover_urls == [None]
    assert fake.thumb_offsets == [1500]


# ------------------------------------------------------------------ stories
def _story_rows():
    from autoreel.models import StoryPost

    with session_scope() as session:
        return [(r.status, r.media_id, r.error) for r in session.query(StoryPost).all()]


def test_reel_is_also_posted_as_story(ready_video, monkeypatch):
    from autoreel.publish import publisher as pub

    monkeypatch.setattr(pub, "prepare_story_video", lambda path: path)
    post_id = _one_post(ready_video)
    fake = FakeInstagram()
    result = publish_post(post_id, fake, "ig1", local_urls_for, sleep=lambda s: None)
    assert result.status == "published" and result.story == "posted"
    assert len(fake.published) == 2  # the Reel, then the Story
    assert fake.story_urls[0].split("/")[-1] == fake.story_urls[0].split("/")[-1]
    assert _story_rows() == [("published", "media-1", None)]


def test_story_problem_never_stops_the_reel(ready_video, monkeypatch):
    from autoreel.publish import publisher as pub

    monkeypatch.setattr(pub, "prepare_story_video", lambda path: path)
    post_id = _one_post(ready_video)
    fake = FakeInstagram()
    fake.story_fail = InstagramError("Stories not allowed")
    result = publish_post(post_id, fake, "ig1", local_urls_for, sleep=lambda s: None)
    assert result.status == "published"
    assert result.story.startswith("not posted")
    assert _story_rows()[0][0] == "failed"


def test_story_can_be_turned_off(ready_video, monkeypatch):
    from autoreel.config import get_settings
    from autoreel.publish import publisher as pub

    monkeypatch.setenv("AUTOREEL_PUBLISH_ALSO_STORY", "false")
    get_settings.cache_clear()
    monkeypatch.setattr(pub, "prepare_story_video", lambda path: path)
    post_id = _one_post(ready_video)
    fake = FakeInstagram()
    result = publish_post(post_id, fake, "ig1", local_urls_for, sleep=lambda s: None)
    assert result.story is None and len(fake.published) == 1
    get_settings.cache_clear()


# ------------------------------------------------------------------ stuck or busy
def _claimed(post_id, pid, claimed_ago):
    from autoreel.models import PostClaim

    with session_scope() as session:
        post = session.get(ScheduledPost, post_id)
        post.status = PostStatus.PUBLISHING
        post.scheduled_at = datetime.now(UTC) - timedelta(hours=2)  # it was due long ago
        session.merge(
            PostClaim(post_id=post_id, pid=pid, claimed_at=datetime.now(UTC) - claimed_ago)
        )


def test_post_another_program_is_uploading_is_left_alone(ready_video):
    """Autopilot and the dashboard's worker both running: the second one must not put a
    late post that the first is uploading right now back in the queue (it would post twice)."""
    import os

    post_id = _one_post(ready_video)
    _claimed(post_id, os.getppid(), timedelta(minutes=40))  # a program that is still running
    assert recover_stale() == 0
    assert [p.status for p in list_queue()][0] == PostStatus.PUBLISHING


def test_post_of_a_closed_program_goes_back_to_the_queue(ready_video, monkeypatch):
    from autoreel.media import locks

    post_id = _one_post(ready_video)
    _claimed(post_id, 999_999, timedelta(minutes=1))
    monkeypatch.setattr(locks, "pid_alive", lambda pid: False)
    assert recover_stale() == 1
    assert [p.status for p in list_queue()][0] == PostStatus.SCHEDULED


def test_post_busy_for_hours_counts_as_stuck(ready_video):
    import os

    post_id = _one_post(ready_video)
    _claimed(post_id, os.getppid(), timedelta(hours=4))
    assert recover_stale() == 1


def test_publishing_records_who_claimed_the_post(ready_video):
    import os

    from autoreel.models import PostClaim

    post_id = _one_post(ready_video)
    result = publish_post(post_id, FakeInstagram(), "ig1", local_urls_for, sleep=lambda s: None)
    assert result.status == "published"
    with session_scope() as session:
        claim = session.get(PostClaim, post_id)
        assert claim is not None and claim.pid == os.getpid()
