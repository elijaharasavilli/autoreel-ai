import os
import time
from datetime import UTC, datetime, timedelta

import pytest

from autoreel.automation.autopilot import Autopilot, handle_command, weekly_report_due
from autoreel.automation.pipeline import find_new_videos, process_video_file
from autoreel.automation.state import is_paused, load_state, update_state
from autoreel.automation.telegram import Notifier
from autoreel.automation.weekly import build_weekly_text, latest_weekly_report, save_weekly_report
from autoreel.database import session_scope
from autoreel.models import Clip, ClipStatus, ScheduledPost
from autoreel.planning.embeddings import TfidfEmbedder
from autoreel.planning.schema import DurationRules
from autoreel.planning.service import plan_clips
from autoreel.render.service import render_clips
from autoreel.render.settings import RenderSettings
from tests.conftest import make_test_video, needs_ffmpeg
from tests.planning_helpers import COOKING, CRICKET, make_sentences, make_transcript
from tests.test_analytics import make_published


def test_weekly_report_timing(app_env):
    sunday_evening = datetime(2026, 11, 29, 20, 30).astimezone()  # a Sunday
    assert weekly_report_due(sunday_evening, None, app_env)
    assert not weekly_report_due(sunday_evening, "2026-11-29", app_env)  # already sent today
    assert not weekly_report_due(sunday_evening - timedelta(hours=2), None, app_env)
    assert not weekly_report_due(sunday_evening + timedelta(days=1), None, app_env)


def test_pause_and_resume_commands(app_env):
    assert "Paused" in handle_command("/pause", app_env)
    assert is_paused()
    assert "Running" in handle_command("/resume", app_env)
    assert not is_paused()
    assert "AutoReel commands" in handle_command("hello", app_env)
    assert "Autopilot: running" in handle_command("/status", app_env)
    assert "Nothing scheduled" in handle_command("/queue", app_env)


def test_weekly_report_contents(app_env):
    make_published(2, app_env, views=[300, 50])
    with session_scope() as session:
        for post in session.query(ScheduledPost).all():
            post.published_at = datetime.now(UTC) - timedelta(days=1)
            post.permalink = "https://www.instagram.com/reel/x/"
    text = build_weekly_text(settings=app_env)
    assert "Posted this week: 2" in text
    assert text.index("(300 views)") < text.index("(50 views)")  # best first
    assert "Total views of this week's Reels: 350" in text
    assert "Free disk space" in text
    path = save_weekly_report(text, app_env)
    assert latest_weekly_report(app_env) == (path, text)


def test_only_finished_copies_are_picked_up(app_env):
    app_env.ensure_dirs()
    done = app_env.inbox_dir / "done.mp4"
    copying = app_env.inbox_dir / "copying.mp4"
    notes = app_env.inbox_dir / "notes.txt"
    for path in (done, copying, notes):
        path.write_bytes(b"x")
    old = time.time() - 120
    os.utime(done, (old, old))
    os.utime(notes, (old, old))
    assert find_new_videos(app_env) == [done]


class FakeBot:
    def __init__(self, messages):
        self.messages = messages
        self.sent = []

    def updates(self, offset, wait):
        return self.messages if offset is None else []

    def send(self, chat_id, text):
        self.sent.append((chat_id, text))


def test_telegram_answers_only_the_owner(app_env):
    bot = FakeBot(
        [
            {"update_id": 1, "message": {"chat": {"id": 999}, "text": "/pause"}},
            {"update_id": 2, "message": {"chat": {"id": 42}, "text": "/status"}},
        ]
    )
    pilot = Autopilot(app_env, printer=lambda m: None)
    pilot.notify = Notifier(bot, "42")
    pilot.poll_telegram(wait=0)
    assert not is_paused()  # the stranger's /pause was ignored
    assert len(bot.sent) == 1 and "AutoReel status" in bot.sent[0][1]
    assert load_state()["telegram_offset"] == 3


def test_notifier_is_silent_without_setup(app_env):
    notifier = Notifier.from_settings(app_env)
    assert not notifier.enabled
    notifier.send("hello")  # no error


# ---------------------------------------------------------------- inbox pipeline
def _fake_transcribe(app_env):
    def transcribe(video_id):
        transcript = make_transcript(video_id, make_sentences(COOKING + CRICKET, seconds=2.0))
        folder = app_env.work_dir / video_id
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "transcript.json").write_text(transcript.model_dump_json(), encoding="utf-8")

    return transcribe


def _steps(app_env):
    return {
        "transcribe": _fake_transcribe(app_env),
        "plan": lambda vid, mode: plan_clips(
            vid,
            mode,
            rules=DurationRules(min_seconds=4, preferred_seconds=8, max_seconds=12),
            use_llm=False,
            use_scenes=False,
            embedder=TfidfEmbedder(),
        ),
        "render": lambda vid, rs: render_clips(
            vid, RenderSettings(width=270, height=480, preset="ultrafast", crf=32)
        ),
    }


@needs_ffmpeg
def test_review_mode_stops_for_approval(app_env, tmp_path):
    source = make_test_video(app_env.inbox_dir / "talk.mp4", seconds=26)
    result = process_video_file(source, app_env, steps=_steps(app_env))
    assert result.ok, result.message
    assert result.clips_planned > 0 and result.posts_scheduled == 0
    assert not source.exists()  # moved out of the inbox
    assert (app_env.data_dir / "originals" / "talk.mp4").exists()  # original kept
    with session_scope() as session:
        assert session.query(Clip).filter_by(status=ClipStatus.APPROVED).count() == 0


@needs_ffmpeg
def test_full_mode_schedules_every_part_of_the_series(app_env, monkeypatch):
    from autoreel.config import get_settings
    from autoreel.series.service import get_series

    monkeypatch.setenv("AUTOREEL_AUTOPILOT_MODE", "full")
    get_settings.cache_clear()
    settings = get_settings()
    source = make_test_video(settings.inbox_dir / "Sand Falling.mp4", seconds=26)
    result = process_video_file(source, settings, steps=_steps(settings))
    assert result.ok, result.message
    assert get_series(result.video_id).name == "Sand Falling"
    with session_scope() as session:
        parts = session.query(Clip).filter_by(kind="sequential").count()
        posts = session.query(ScheduledPost).order_by(ScheduledPost.scheduled_at).all()
        titles = [p.title for p in posts]
        paths = {p.video_path for p in posts}
    assert result.clips_approved == parts == result.posts_scheduled
    assert titles[0] == "Sand Falling \u2022 Part 1"
    assert paths == {""}  # rendered later, shortly before posting
    get_settings.cache_clear()


@needs_ffmpeg
def test_broken_video_is_reported_not_crashing(app_env):
    app_env.ensure_dirs()
    broken = app_env.inbox_dir / "broken.mp4"
    broken.write_bytes(b"not a video" * 100)
    result = process_video_file(broken, app_env)
    assert not result.ok and result.message


def test_dashboard_overview_shows_autopilot(app_env):
    from streamlit.testing.v1 import AppTest

    from tests.test_dashboard import APP

    update_state(paused=True)
    at = AppTest.from_file(APP, default_timeout=60).run()
    at.sidebar.radio[0].set_value("Overview").run()
    assert not at.exception
    assert any("Paused" in w.value for w in at.warning)


@pytest.mark.parametrize("command", ["/stats", "/report"])
def test_report_commands_work_with_no_data(app_env, command):
    assert handle_command(command, app_env)
