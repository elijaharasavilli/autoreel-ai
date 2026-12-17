"""Two channels saved the wrong way round: swap them without moving any post."""

from datetime import UTC, datetime

import pytest

from autoreel.database import session_scope
from autoreel.models import ScheduledPost
from autoreel.publish.account import (
    Account,
    account_for_video,
    get_account,
    save_account,
    set_video_account,
    speech_language,
    swap_accounts,
)
from autoreel.publish.instagram import InstagramError
from autoreel.publish.publisher import due_posts
from autoreel.publish.scheduler import schedule_clips
from tests.test_series import make_series_video


def add(key, language, user_id, username, label, times):
    save_account(
        Account(
            user_id, username, f"TOKEN-{user_id}", datetime.now(UTC), key=key, label=label,
            language=language, publish_times=times,
        )
    )  # fmt: skip


@pytest.fixture
def swapped(app_env):
    """A real mix-up: Hindi Stories (really Hindi) saved as 'telugu', and the reverse."""
    add("english", "en", "1", "english.stories.demo", "English Stories", "18:30,20:00")
    add("telugu", "te", "2", "hindi.stories.demo", "Hindi Stories", "18:00,19:30")
    add("hindi", "hi", "3", "telugu.stories.demo", "Telugu Stories", "19:00,20:30")
    return app_env


def test_swap_keeps_folders_and_languages_and_moves_the_instagram_accounts(swapped):
    lines = swap_accounts("telugu", "hindi")
    hindi, telugu = get_account("hindi"), get_account("telugu")
    assert (hindi.username, hindi.language, hindi.user_id) == ("hindi.stories.demo", "hi", "2")
    assert (telugu.username, telugu.language, telugu.user_id) == ("telugu.stories.demo", "te", "3")
    assert hindi.access_token == "TOKEN-2" and hindi.publish_times == "18:00,19:30"
    assert get_account("english").username == "english.stories.demo"
    assert any("hindi.stories.demo" in line for line in lines)


def test_every_video_still_posts_to_the_same_real_account(swapped):
    hindi_movie = make_series_video(swapped, "Love Ki Century")
    set_video_account(hindi_movie, "telugu")  # how it was saved before the fix
    telugu_movie = make_series_video(swapped, "Telugu Story")
    set_video_account(telugu_movie, "hindi")
    schedule_clips(hindi_movie)
    assert account_for_video(hindi_movie).username == "hindi.stories.demo"
    swap_accounts("telugu", "hindi")
    assert account_for_video(hindi_movie).username == "hindi.stories.demo"
    assert account_for_video(telugu_movie).username == "telugu.stories.demo"
    assert speech_language(hindi_movie) == "hi"  # now heard as Hindi
    with session_scope() as session:
        post_ids = [p.id for p in session.query(ScheduledPost).all()]
        for post in session.query(ScheduledPost).all():
            post.scheduled_at = datetime(2020, 1, 1, tzinfo=UTC)
    assert set(due_posts(account_key="hindi")) == set(post_ids)  # posted by Hindi Stories


def test_waiting_inbox_files_follow_their_account(swapped):
    folder = swapped.inbox_dir
    (folder / "telugu").mkdir(parents=True, exist_ok=True)
    (folder / "hindi").mkdir(parents=True, exist_ok=True)
    (folder / "telugu" / "love ki century 2.mp4").write_bytes(b"x")
    (folder / "hindi" / "telugu movie.mp4").write_bytes(b"y")
    swap_accounts("hindi", "telugu")
    assert (folder / "hindi" / "love ki century 2.mp4").read_bytes() == b"x"
    assert (folder / "telugu" / "telugu movie.mp4").read_bytes() == b"y"
    assert not [p for p in folder.iterdir() if p.name.startswith(".swap")]


def test_swap_refuses_unknown_or_same(swapped):
    with pytest.raises(InstagramError):
        swap_accounts("telugu", "tamil")
    with pytest.raises(InstagramError):
        swap_accounts("hindi", "hindi")


def test_swap_command(swapped, capsys):
    from autoreel.cli import main

    assert main(["account-swap", "telugu", "hindi"]) == 0
    out = capsys.readouterr().out
    assert "hindi: now @hindi.stories.demo" in out


# ------------------------------------------------------------------ redo a video
def test_redo_video_cancels_waiting_parts_and_plans_again(swapped):
    from autoreel.automation.pipeline import find_videos, redo_video
    from autoreel.models import PostStatus
    from autoreel.planning.embeddings import TfidfEmbedder
    from autoreel.planning.service import plan_clips
    from tests.test_series import RULES

    vid = make_series_video(swapped, "Love Ki Century")
    set_video_account(vid, "telugu")
    schedule_clips(vid)
    swap_accounts("telugu", "hindi")
    heard = []
    steps = {
        "transcribe": lambda v: heard.append(speech_language(v)),
        "detect": lambda v: type("D", (), {"has_captions": False})(),
        "plan": lambda v, mode: plan_clips(
            v, mode, rules=RULES, use_llm=False, use_scenes=False, embedder=TfidfEmbedder()
        ),
    }
    assert find_videos("love")[0][0] == vid
    result = redo_video(vid, steps=steps)
    assert result.ok, result.message
    assert heard == ["hi"]  # heard again as Hindi
    with session_scope() as session:
        statuses = {p.status for p in session.query(ScheduledPost).filter_by(video_id=vid)}
    assert statuses == {PostStatus.CANCELLED}
    assert "cancelled" in result.message


def test_redo_video_refused_once_a_part_is_posted(swapped):
    from autoreel.automation.pipeline import redo_video
    from autoreel.models import PostStatus

    vid = make_series_video(swapped, "Posted Story")
    outcomes = schedule_clips(vid)
    with session_scope() as session:
        session.get(ScheduledPost, outcomes[0].post_id).status = PostStatus.PUBLISHED
    result = redo_video(vid)
    assert not result.ok and "already on Instagram" in result.message
