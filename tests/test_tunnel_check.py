"""The public link check: patient with new tunnel names, and failed posts can be retried."""

from datetime import UTC, datetime, timedelta

import pytest

from autoreel.publish import tunnel
from autoreel.publish.tunnel import TunnelError, wait_until_reachable


def test_waits_until_the_name_appears(monkeypatch):
    monkeypatch.setattr(tunnel.time, "sleep", lambda s: None)
    answers = iter([OSError("Name or service not known")] * 3 + [123])

    def check(url):
        a = next(answers)
        if isinstance(a, Exception):
            raise a
        return a

    wait_until_reachable("https://x.trycloudflare.com/f.mp4", 123, timeout=60, check=check)


def test_gives_up_with_the_last_reason(monkeypatch):
    clock = iter(range(0, 1000, 10))
    monkeypatch.setattr(tunnel.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(tunnel.time, "sleep", lambda s: None)

    def check(url):
        raise OSError("the new link is not in public DNS yet")

    with pytest.raises(TunnelError, match="not in public DNS yet"):
        wait_until_reachable("https://x.trycloudflare.com/f.mp4", 1, timeout=50, check=check)


def test_wrong_size_keeps_waiting(monkeypatch):
    clock = iter(range(0, 1000, 10))
    monkeypatch.setattr(tunnel.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(tunnel.time, "sleep", lambda s: None)
    with pytest.raises(TunnelError, match="wrong file size"):
        wait_until_reachable("https://x.trycloudflare.com/f.mp4", 5, timeout=30, check=lambda u: 4)


def test_public_dns_answer_is_read(monkeypatch):
    class Reply:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return (
                b'{"Status":0,"Answer":[{"type":5,"data":"alias."},{"type":1,"data":"104.16.1.2"}]}'
            )

    monkeypatch.setattr(tunnel.urllib.request, "urlopen", lambda req, timeout: Reply())
    assert tunnel.fresh_addresses("x.trycloudflare.com") == ["104.16.1.2"]


def test_no_answer_yet_means_not_ready(monkeypatch):
    monkeypatch.setattr(tunnel, "fresh_addresses", lambda host: [])
    with pytest.raises(OSError, match="not in public DNS yet"):
        tunnel.check_once("https://x.trycloudflare.com/f.mp4")


def test_falls_back_when_public_dns_is_blocked(monkeypatch):
    def blocked(host):
        raise OSError("public DNS is not reachable")

    monkeypatch.setattr(tunnel, "fresh_addresses", blocked)
    monkeypatch.setattr(tunnel, "_head_normal", lambda url: 77)
    assert tunnel.check_once("https://x.trycloudflare.com/f.mp4") == 77


def test_tunnel_errors_get_more_tries():
    from autoreel.publish import publisher
    from autoreel.relay import server

    assert publisher.TUNNEL_ATTEMPTS > publisher.MAX_ATTEMPTS
    assert server.TUNNEL_ATTEMPTS > server.MAX_ATTEMPTS


def test_retry_failed_puts_failed_posts_back(app_env):
    from autoreel.database import session_scope
    from autoreel.models import PostStatus, ScheduledPost
    from autoreel.publish.queue_fix import retry_failed
    from tests.test_rearrange import _series

    _series("v1", "F-Rank Trash", datetime.now(UTC) - timedelta(days=3), parts=4, published=2)
    with session_scope() as session:
        post = session.query(ScheduledPost).filter(ScheduledPost.title.like("%Part 3")).one()
        post.status, post.attempts, post.last_error = PostStatus.FAILED, 3, "link failed"
    now = datetime.now(UTC)
    assert retry_failed(now) == ["F-Rank Trash \u2022 Part 3"]
    with session_scope() as session:
        post = session.query(ScheduledPost).filter(ScheduledPost.title.like("%Part 3")).one()
        assert post.status == PostStatus.SCHEDULED
        assert post.attempts == 0
        part4 = session.query(ScheduledPost).filter(ScheduledPost.title.like("%Part 4")).one()
        assert part4.status == PostStatus.SCHEDULED  # untouched, still waits its turn
    assert retry_failed(now) == []


def test_restart_channel_starts_again_from_part_1(app_env, tmp_path, monkeypatch):
    from autoreel.database import session_scope
    from autoreel.models import PostStatus, ScheduledPost, Video
    from autoreel.publish import account
    from autoreel.publish.queue_fix import restart_channel
    from tests.test_rearrange import _series

    created = datetime.now(UTC) - timedelta(days=3)
    _series("hin", "Love Ki Century", created, parts=4, published=3)
    _series("tel", "Other Story", created, parts=3, published=1)
    source = tmp_path / "hin.mp4"
    source.write_bytes(b"video")
    with session_scope() as session:
        session.get(Video, "hin").stored_path = str(source)
        before = {p.title: p.scheduled_at for p in session.query(ScheduledPost).all()}
    monkeypatch.setattr(
        account, "account_key_for_video", lambda vid, settings=None: {"hin": "hindi"}.get(vid, "x")
    )
    now = datetime.now(UTC)
    times, missing = restart_channel("hindi", now=now)
    assert missing == []
    titles = [t for t, _ in sorted(times, key=lambda r: r[1])]
    assert titles == [f"Love Ki Century \u2022 Part {n}" for n in range(1, 5)]
    assert all(when > now for _, when in times)
    with session_scope() as session:
        posts = {p.title: p for p in session.query(ScheduledPost).all()}
        part1 = posts["Love Ki Century \u2022 Part 1"]
        assert part1.status == PostStatus.SCHEDULED
        assert part1.media_id is None and part1.video_path == ""
        other = posts["Other Story \u2022 Part 1"]
        assert other.status == PostStatus.PUBLISHED  # the other channel is not touched
        part2 = "Other Story \u2022 Part 2"
        assert posts[part2].scheduled_at == before[part2]


def test_restart_channel_keeps_parts_whose_video_is_gone(app_env, monkeypatch):
    from autoreel.publish import account
    from autoreel.publish.queue_fix import restart_channel
    from tests.test_rearrange import _series

    _series("hin", "Gone Story", datetime.now(UTC) - timedelta(days=9), parts=2, published=2)
    monkeypatch.setattr(account, "account_key_for_video", lambda vid, settings=None: "hindi")
    times, missing = restart_channel("hindi")
    assert times == []
    assert missing == ["Gone Story \u2022 Part 1", "Gone Story \u2022 Part 2"]


def test_old_failed_result_does_not_undo_a_retry(app_env):
    import json

    from autoreel.database import session_scope
    from autoreel.models import PostStatus, RelayJob, ScheduledPost
    from autoreel.publish.queue_fix import retry_failed
    from autoreel.relay.handover import sync_results
    from tests.test_rearrange import _series

    _series("v1", "F-Rank Trash", datetime.now(UTC) - timedelta(days=3), parts=3, published=1)
    with session_scope() as session:
        post = session.query(ScheduledPost).filter(ScheduledPost.title.like("%Part 2")).one()
        post.status = PostStatus.FAILED
        session.add(RelayJob(post_id=post.id, job_id="old", remote_status="failed"))
        post_id = post.id

    class Server:
        def get_text(self, name):
            return json.dumps({"jobs": {"old": {"status": "failed", "message": "link"}}})

    retry_failed()
    sync_results(transport=Server())
    with session_scope() as session:
        assert session.get(ScheduledPost, post_id).status == PostStatus.SCHEDULED


def _plan_setup(monkeypatch, times="18:00,21:00", per_story=1):
    from autoreel.publish import account, scheduler

    monkeypatch.setattr(account, "account_key_for_video", lambda vid, settings=None: "telugu")
    monkeypatch.setattr(account, "post_account_keys", lambda settings=None: {})
    monkeypatch.setattr(
        scheduler,
        "account_limits",
        lambda vid, settings: (
            "telugu",
            [datetime.strptime(t, "%H:%M").time() for t in times.split(",")],
            4,
            per_story,
        ),
    )


def test_daily_plan_one_a_day_per_story_first_tonight(app_env, monkeypatch):
    from datetime import time as dtime

    from autoreel.publish.scheduler import daily_plan
    from tests.test_rearrange import _series

    _plan_setup(monkeypatch)
    created = datetime.now(UTC) - timedelta(days=1)
    _series("a", "Mutton Lo Mayajalam", created, parts=4, published=0)
    _series("b", "Annanu Mosam", created + timedelta(minutes=1), parts=3, published=0)
    now = datetime(2026, 12, 21, 21, 20, tzinfo=UTC).astimezone()
    _, plan = daily_plan("telugu", first_today=dtime(22, 0), now=now)
    by_story: dict[str, list] = {}
    for title, when in plan:
        by_story.setdefault(title.split(" \u2022 ")[0], []).append(when)
    for name, whens in by_story.items():
        days = [w.date() for w in whens]
        assert days == sorted(days)
        assert len(days) == len(set(days)), f"{name}: more than one a day"
        assert days[0] == now.date(), f"{name}: first part not today"
    tonight = sorted(w for w in (v[0] for v in by_story.values()))
    assert (tonight[1] - tonight[0]) == timedelta(minutes=30)


def test_daily_plan_without_tonight_starts_from_now(app_env, monkeypatch):
    from autoreel.publish.scheduler import daily_plan
    from tests.test_rearrange import _series

    _plan_setup(monkeypatch)
    _series("h", "Love Ki Century", datetime.now(UTC) - timedelta(days=2), parts=5, published=1)
    now = datetime.now(UTC)
    _, plan = daily_plan("telugu", now=now)
    days = [w.date() for _, w in plan]
    assert len(plan) == 4
    assert len(days) == len(set(days))  # one a day
    assert all(w > now for _, w in plan)
