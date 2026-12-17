"""Late-post warnings, and the channel name shown with every waiting post."""

from datetime import UTC, datetime, timedelta

from autoreel.automation.autopilot import Autopilot, queue_text
from autoreel.automation.telegram import Notifier
from autoreel.database import session_scope
from autoreel.models import PostStatus, ScheduledPost
from autoreel.publish.account import set_video_account
from autoreel.publish.publisher import late_posts
from autoreel.publish.scheduler import schedule_clips
from tests.test_account_swap import add
from tests.test_automation import FakeBot
from tests.test_series import make_series_video


def _pilot(app_env):
    bot = FakeBot([])
    pilot = Autopilot(app_env, printer=lambda m: None)
    pilot.notify = Notifier(bot, "42")
    return pilot, bot


def test_late_post_is_reported_once_with_the_reason(app_env):
    add("english", "en", "1", "english.stories.demo", "English Stories", "18:30")
    add("hindi", "hi", "2", "hindi.stories.demo", "Hindi Stories", "19:00")
    vid = make_series_video(app_env, "F-Rank Trash")
    set_video_account(vid, "hindi")
    outcomes = schedule_clips(vid)
    with session_scope() as session:
        post = session.get(ScheduledPost, outcomes[1].post_id)
        post.scheduled_at = datetime.now(UTC) - timedelta(hours=2)
        post.last_error = "Waiting for Part 1 to be posted first"
    assert [x[0] for x in late_posts()] == [outcomes[1].post_id]
    pilot, bot = _pilot(app_env)
    pilot.warn_late()
    assert len(bot.sent) == 1
    text = bot.sent[0][1]
    assert text.startswith("Late: [Hindi Stories]") and "Waiting for Part 1" in text
    pilot.warn_late()
    assert len(bot.sent) == 1  # told once only
    with session_scope() as session:  # posted: forgotten, nothing more is sent
        session.get(ScheduledPost, outcomes[1].post_id).status = PostStatus.PUBLISHED
    pilot.warn_late()
    assert len(bot.sent) == 1


def test_on_time_posts_are_not_late(app_env):
    vid = make_series_video(app_env, "On Time")
    outcomes = schedule_clips(vid)
    with session_scope() as session:
        session.get(ScheduledPost, outcomes[0].post_id).scheduled_at = datetime.now(
            UTC
        ) - timedelta(minutes=5)
    assert late_posts() == []


def test_queue_shows_the_channel(app_env):
    add("english", "en", "1", "english.stories.demo", "English Stories", "18:30")
    add("hindi", "hi", "2", "hindi.stories.demo", "Hindi Stories", "19:00")
    vid = make_series_video(app_env, "Love Ki Century")
    set_video_account(vid, "hindi")
    schedule_clips(vid)
    assert "[Hindi Stories] Love Ki Century" in queue_text()


def test_publish_page_shows_the_channel_of_each_post(app_env):
    from streamlit.testing.v1 import AppTest

    from tests.test_dashboard import APP

    add("english", "en", "1", "english.stories.demo", "English Stories", "18:30")
    add("hindi", "hi", "2", "hindi.stories.demo", "Hindi Stories", "19:00")
    vid = make_series_video(app_env, "Love Ki Century")
    set_video_account(vid, "hindi")
    schedule_clips(vid)
    at = AppTest.from_file(APP, default_timeout=60).run()
    at.sidebar.radio[0].set_value("Publish").run()
    assert not at.exception
    assert any("channel: **Hindi Stories (@hindi.stories.demo)**" in m.value for m in at.markdown)
