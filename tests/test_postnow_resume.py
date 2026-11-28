import os
from datetime import UTC, datetime, timedelta

import pytest

from autoreel.database import session_scope
from autoreel.models import PostStatus, ScheduledPost, Video
from tests.conftest import make_test_video, needs_ffmpeg
from tests.test_automation import _steps


# ---------------------------------------------------------------- one job per video
def test_pid_alive():
    from autoreel.media.locks import pid_alive

    assert pid_alive(os.getpid())
    assert not pid_alive(999_999_99)


def test_second_program_cannot_take_a_busy_video(app_env, monkeypatch):
    from autoreel.media import locks

    lock = app_env.work_dir / "vid" / ".busy"
    lock.parent.mkdir(parents=True)
    lock.write_text("4242")
    monkeypatch.setattr(locks, "pid_alive", lambda pid: pid == 4242)
    with pytest.raises(locks.VideoBusyError, match="already being processed"):
        with locks.video_lock("vid", app_env):
            pass

    monkeypatch.setattr(locks, "pid_alive", lambda pid: False)  # that program is gone
    with locks.video_lock("vid", app_env):
        assert lock.read_text() == str(os.getpid())
    assert not lock.exists()


# ---------------------------------------------------------------- /postnow
def _queue(app_env):
    from autoreel.models import Clip, ClipPlan, ClipStatus, ProcessingMode

    now = datetime.now(UTC)
    with session_scope() as session:
        session.add(Video(id="v", original_filename="v.mp4", stored_path="v.mp4"))
        session.flush()
        plan = ClipPlan(video_id="v", mode=ProcessingMode.SEQUENTIAL, embedder="tfidf")
        session.add(plan)
        session.flush()
        items = [
            ("F-Rank Trash \u2022 Part 2", 3),
            ("They Call Him Weak \u2022 Part 1", 4),
            ("F-Rank Trash \u2022 Part 3", 5),
            ("They Call Him Weak \u2022 Part 2", 6),
        ]
        for n, (title, hours) in enumerate(items, 1):
            clip = Clip(
                plan_id=plan.id,
                video_id="v",
                kind="sequential",
                part_number=n,
                start=0,
                end=100,
                duration=100,
                status=ClipStatus.APPROVED,
            )
            session.add(clip)
            session.flush()
            session.add(
                ScheduledPost(
                    clip_id=clip.id,
                    video_id="v",
                    title=title,
                    scheduled_at=now + timedelta(hours=hours),
                    status=PostStatus.SCHEDULED,
                    video_path="",
                )
            )
    return now


def _times(app_env):
    with session_scope() as session:
        return {p.title: p.scheduled_at for p in session.query(ScheduledPost).all()}


def test_postnow_moves_only_the_next_part(app_env, monkeypatch):
    from autoreel.publish.scheduler import post_next_now

    _queue(app_env)
    before = _times(app_env)
    post, message = post_next_now()
    assert post.title == "F-Rank Trash \u2022 Part 2" and "keeps its usual time" in message
    after = _times(app_env)
    assert after["F-Rank Trash \u2022 Part 2"] < before["F-Rank Trash \u2022 Part 2"]
    for title in before:
        if title != "F-Rank Trash \u2022 Part 2":
            assert after[title] == before[title]  # everything else unchanged


@pytest.mark.parametrize(
    ("word", "expected"),
    [
        ("weak", "They Call Him Weak \u2022 Part 1"),
        ("frank", "F-Rank Trash \u2022 Part 2"),
        ("F-RANK trash", "F-Rank Trash \u2022 Part 2"),
    ],
)
def test_postnow_by_series_name(app_env, word, expected):
    from autoreel.publish.scheduler import post_next_now

    _queue(app_env)
    post, _ = post_next_now(word)
    assert post.title == expected


def test_postnow_telegram_command(app_env):
    from autoreel.automation.autopilot import handle_command
    from autoreel.automation.state import update_state

    _queue(app_env)
    assert "They Call Him Weak" in handle_command("/postnow weak", app_env)
    assert "No waiting posts matching 'xyz'" in handle_command("/postnow xyz", app_env)
    update_state(app_env, paused=True)
    assert "paused" in handle_command("/postnow", app_env)
    assert "/postnow" in handle_command("/help", app_env)


# ---------------------------------------------------------------- resume after restart
@needs_ffmpeg
def test_interrupted_video_continues_after_restart(app_env):
    from autoreel.automation.pipeline import (
        continue_video,
        interrupted_videos,
        process_video_file,
    )

    source = make_test_video(app_env.inbox_dir / "Long Story.mp4", seconds=26)
    steps = _steps(app_env)

    def killed(video_id):  # like Autopilot being stopped in the middle
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        process_video_file(source, app_env, steps={**steps, "transcribe": killed})
    pending = interrupted_videos(app_env)
    assert len(pending) == 1
    video_id, info = pending[0]
    assert info["file"] == "Long Story.mp4"

    result = continue_video(video_id, info["file"], info["note"], app_env, steps)
    assert result.ok and result.clips_planned > 0
    assert interrupted_videos(app_env) == []


# ---------------------------------------------------------------- telegram check
def test_telegram_check_explains_the_problem(app_env, monkeypatch):
    from autoreel.automation import telegram

    ok, msg = telegram.telegram_check(app_env)
    assert not ok and "own line" in msg
    s = app_env.model_copy(update={"telegram_bot_token": "abc"})
    assert "incomplete" in telegram.telegram_check(s)[1]
    s = app_env.model_copy(update={"telegram_bot_token": "123:ABC"})
    assert "/start" in telegram.telegram_check(s)[1]
    monkeypatch.setattr(telegram, "saved_chat_id", lambda settings=None: "55")
    sent = []
    monkeypatch.setattr(telegram.TelegramBot, "send", lambda self, chat, text: sent.append(chat))
    assert telegram.telegram_check(s) == (True, "Test message sent. Check your phone!")
    assert sent == ["55"]
