from datetime import datetime, timedelta

import pytest

from autoreel.analytics.collector import collect_metrics
from autoreel.analytics.report import MIN_POSTS, build_report
from autoreel.database import session_scope
from autoreel.models import (
    Clip,
    ClipPlan,
    PostMetrics,
    PostStatus,
    ProcessingMode,
    ScheduledPost,
    Video,
)
from autoreel.publish.instagram import InstagramError, media_insights


class FakeInsightsClient:
    """Rejects the full metric list (like Meta can), then answers metric by metric."""

    def __init__(self, views=100, unsupported=("ig_reels_video_view_total_time",)):
        self.views = views
        self.unsupported = set(unsupported)
        self.calls = 0

    def _call(self, method, path, params):
        self.calls += 1
        metrics = params["metric"].split(",")
        if len(metrics) > 1:
            raise InstagramError("Invalid metric in list", code=100)
        name = metrics[0]
        if name in self.unsupported:
            raise InstagramError("Unsupported metric", code=100)
        value = {
            "views": self.views,
            "reach": self.views // 2,
            "likes": 10,
            "ig_reels_avg_watch_time": 12000,
        }.get(name, 3)
        return {"data": [{"name": name, "values": [{"value": value}]}]}


def make_published(n, app_env, views=None, hours=None, durations=None):
    with session_scope() as session:
        video = Video(original_filename="v.mp4", stored_path="v.mp4", has_audio=True)
        session.add(video)
        session.flush()
        plan = ClipPlan(video_id=video.id, mode=ProcessingMode.HIGHLIGHTS, embedder="tfidf")
        session.add(plan)
        session.flush()
        ids = []
        for i in range(n):
            duration = (durations or [30] * n)[i]
            clip = Clip(
                plan_id=plan.id,
                video_id=video.id,
                kind="highlight",
                rank=i + 1,
                start=0,
                end=duration,
                duration=duration,
                engagement_score=40 + i * 5,
            )
            session.add(clip)
            session.flush()
            hour = (hours or [10] * n)[i]
            when = datetime(2026, 11, 20, hour, 0).astimezone() + timedelta(days=i)
            post = ScheduledPost(
                clip_id=clip.id,
                video_id=video.id,
                title=f"Clip {i}",
                scheduled_at=when,
                published_at=when,
                status=PostStatus.PUBLISHED,
                media_id=f"m{i}",
            )
            session.add(post)
            session.flush()
            ids.append(post.id)
            if views is not None:
                session.add(
                    PostMetrics(
                        post_id=post.id,
                        media_id=f"m{i}",
                        views=views[i],
                        reach=views[i] // 2,
                        likes=5,
                        comments=1,
                        saved=1,
                        shares=1,
                        avg_watch_ms=duration * 300,
                    )
                )
    return ids


def test_insights_fall_back_to_one_metric_at_a_time():
    result = media_insights(FakeInsightsClient(), "m1")
    assert result["views"] == 100 and result["ig_reels_avg_watch_time"] == 12000
    assert "ig_reels_video_view_total_time" not in result


def test_collector_saves_snapshots_and_respects_interval(app_env):
    make_published(2, app_env)
    client = FakeInsightsClient()
    first = collect_metrics(client)
    assert first.collected == 2
    second = collect_metrics(client)
    assert second.collected == 0 and second.skipped == 2
    assert collect_metrics(client, force=True).collected == 2
    with session_scope() as session:
        snap = session.query(PostMetrics).first()
        assert snap.views == 100 and snap.avg_watch_ms == 12000


def test_network_problems_are_reported_not_crashing(app_env):
    make_published(1, app_env)

    class Broken:
        def _call(self, *a):
            raise InstagramError("offline", transient=True)

    result = collect_metrics(Broken())
    assert result.collected == 0 and len(result.failed) == 1


def test_no_advice_with_too_few_posts(app_env):
    make_published(MIN_POSTS - 1, app_env, views=[100] * (MIN_POSTS - 1))
    report = build_report()
    assert report.advice == []
    assert any("Suggestions start after" in n for n in report.notes)


def test_advice_finds_better_posting_time_and_length(app_env):
    views = [900, 1000, 950, 100, 120, 110]
    hours = [19, 19, 20, 9, 9, 10]  # evening vs morning
    durations = [30, 35, 40, 85, 90, 95]  # short vs long
    make_published(6, app_env, views=views, hours=hours, durations=durations)
    report = build_report()
    titles = " ".join(a.title for a in report.advice)
    assert "posting time: evening" in titles
    assert "clip length: short" in titles
    assert all(a.based_on >= 5 for a in report.advice)
    assert report.totals["views"] == sum(views)
    assert report.table["engagement_rate"].notna().all()


def test_empty_report(app_env):
    assert build_report().table.empty


@pytest.mark.parametrize("page", ["Analytics"])
def test_analytics_page_loads(app_env, page):
    from streamlit.testing.v1 import AppTest

    from tests.test_dashboard import APP

    make_published(3, app_env, views=[10, 20, 30])
    at = AppTest.from_file(APP, default_timeout=60).run()
    at.sidebar.radio[0].set_value(page).run()
    assert not at.exception


def test_report_works_without_scipy(app_env, monkeypatch):
    import builtins

    real_import = builtins.__import__

    def no_scipy(name, *args, **kwargs):
        if name.startswith("scipy"):
            raise ModuleNotFoundError("No module named 'scipy'")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", no_scipy)
    make_published(6, app_env, views=[10, 20, 30, 40, 50, 60])
    report = build_report()
    assert any("AI clip score" in a.title for a in report.advice)
