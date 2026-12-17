"""Several Instagram accounts: English, Telugu, Hindi channels from one AutoReel."""

import json
from datetime import UTC, datetime

import pytest

from autoreel.captions.generator import ClipText, generate_post
from autoreel.captions.service import final_caption, generate_captions, get_post
from autoreel.database import session_scope
from autoreel.models import Clip, ScheduledPost
from autoreel.publish import account as acc
from autoreel.publish.account import (
    Account,
    account_for_video,
    connect,
    get_account,
    list_accounts,
    save_account,
    set_video_account,
    speech_language,
)
from autoreel.publish.instagram import InstagramError
from autoreel.publish.publisher import due_posts, part_out_message
from autoreel.publish.scheduler import rearrange_waiting, schedule_clips
from tests.test_series import make_series_video


def add(key, language, user_id, times="", max_per_day=0, settings=None):
    account = Account(
        user_id, f"{key}.reels", "TOKEN", datetime.now(UTC),
        key=key, label=key.title(), language=language, publish_times=times,
        max_per_day=max_per_day,
    )  # fmt: skip
    save_account(account, settings)
    return account


@pytest.fixture
def three(app_env):
    add("english", "en", "1", "18:30,20:00,21:30,23:00")
    add("telugu", "te", "2", "19:00,22:00")
    add("hindi", "hi", "3", "20:30", max_per_day=1)
    return app_env


# ------------------------------------------------------------------ the registry
def test_old_single_account_moves_over_as_english(app_env):
    app_env.secrets_dir.mkdir(parents=True, exist_ok=True)
    (app_env.secrets_dir / "instagram.json").write_text(
        json.dumps(
            {
                "user_id": "1784",
                "username": "english.stories.demo",
                "access_token": "EAAx",
                "saved_at": datetime.now(UTC).isoformat(),
                "host": "graph.facebook.com",
            }
        )
    )
    accounts = list_accounts()
    assert [(a.key, a.language, a.username) for a in accounts] == [
        ("english", "en", "english.stories.demo")
    ]
    assert acc.load_account().user_id == "1784"
    assert (app_env.secrets_dir / "accounts.json").exists()


def test_default_account_is_first_and_names_are_checked(three):
    assert [a.key for a in list_accounts()] == ["english", "telugu", "hindi"]
    assert get_account("TELUGU").language == "te"
    with pytest.raises(InstagramError, match="small letters"):
        add("My Channel", "en", "9")
    with pytest.raises(InstagramError, match="Language"):
        add("tamil", "ta", "9")


def test_account_add_reuses_the_shared_token(app_env, monkeypatch):
    monkeypatch.setenv("AUTOREEL_INSTAGRAM_ACCESS_TOKEN", "SHARED")
    from autoreel.config import get_settings

    get_settings.cache_clear()
    seen = []

    class Client:
        uses_instagram_login = False

        def __init__(self, token, version, host):
            seen.append(token)

        def account_info(self, ig_id):
            return {"id": ig_id, "username": f"user{ig_id}"}

    connect(account_id="111", client_cls=Client)  # the default (english) account
    telugu = connect(
        account_id="222", client_cls=Client, key="telugu", label="Telugu", language="te",
        publish_times="19:00,22:00",
    )  # fmt: skip
    assert seen == ["SHARED", "SHARED"]
    assert telugu.username == "user222" and telugu.publish_times == "19:00,22:00"
    assert [a.key for a in list_accounts()] == ["english", "telugu"]


def test_videos_belong_to_accounts(three):
    vid = make_series_video(three, "Sand Falling")
    assert account_for_video(vid).key == "english"  # default
    assert speech_language(vid) is None  # not chosen: Whisper detects the language
    set_video_account(vid, "telugu")
    assert account_for_video(vid).key == "telugu"
    assert speech_language(vid) == "te"
    with pytest.raises(InstagramError, match="No account"):
        set_video_account(vid, "tamil")


# ------------------------------------------------------------------ inbox folders
def test_inbox_folder_decides_the_account(three, monkeypatch):
    from autoreel.automation import pipeline

    telugu_file = three.inbox_dir / "telugu" / "Raju Katha.mp4"
    folders = pipeline.inbox_folders(three)
    assert (three.inbox_dir / "telugu", "telugu") in folders
    telugu_file.write_bytes(b"x")
    assert pipeline.account_key_for_inbox_file(telugu_file, three) == "telugu"
    root_file = three.inbox_dir / "story.mp4"
    root_file.write_bytes(b"x")
    assert pipeline.account_key_for_inbox_file(root_file, three) == "english"
    found = pipeline.find_new_videos(three, now=10**10)
    assert telugu_file in found and root_file in found


# ------------------------------------------------------------------ language of captions
def test_telugu_captions_use_telugu_lines_and_tags(three):
    vid = make_series_video(three, "Raju Katha")
    set_video_account(vid, "telugu")
    generate_captions(vid, use_llm=False, force=True)
    with session_scope() as session:
        first = session.query(Clip).filter_by(video_id=vid, kind="sequential", part_number=1).one()
        first_id = first.id
    text = final_caption(get_post(first_id))
    assert "Part 2 కోసం" in text  # "Follow for Part 2" in Telugu
    assert "#RajuKatha" in text and "#telugu" in text


def test_ai_is_told_to_write_in_hindi():
    seen = {}

    class LLM:
        model = "fake"

        def chat_json(self, system, prompt, schema):
            seen["system"] = system
            return {"caption": "कहानी", "hashtags": ["hindistory"]}

    draft = generate_post(
        ClipText(transcript="t", title="T", hook="h", topic="x", summary="s", language="hi"),
        llm=LLM(),
    )
    assert "Hindi" in seen["system"]
    assert "hindistory" in [t.lower() for t in draft.hashtags]


def test_part_out_comment_is_in_the_account_language(three):
    vid = make_series_video(three, "Raju Katha")
    assert "is out now" in part_out_message(vid, 3)
    set_video_account(vid, "hindi")
    message = part_out_message(vid, 3)
    assert "Part 3 आ गया" in message and "@hindi.reels" in message


# ------------------------------------------------------------------ scheduling per account
def test_each_account_has_its_own_times_and_limit(three):
    english = make_series_video(three, "Sand Falling")
    telugu = make_series_video(three, "Raju Katha")
    hindi = make_series_video(three, "Veer Ki Kahani")
    set_video_account(telugu, "telugu")
    set_video_account(hindi, "hindi")
    times = {}
    for vid in (english, telugu, hindi):
        outs = [o for o in schedule_clips(vid) if o.post_id]
        times[vid] = [o.when for o in outs]
    assert {w.strftime("%H:%M") for w in times[telugu]} <= {"19:00", "22:00"}
    assert {w.strftime("%H:%M") for w in times[hindi]} == {"20:30"}
    hindi_days = [w.date() for w in times[hindi]]
    assert len(hindi_days) == len(set(hindi_days))  # max 1 a day
    # English gets the first lane of its own times: other accounts never take its slots
    assert {w.strftime("%H:%M") for w in times[english]} <= {"18:30", "21:30", "20:00", "23:00"}

    results = rearrange_waiting()
    assert len(results) == sum(len(v) for v in times.values())


def test_due_posts_are_split_by_account(three):
    english = make_series_video(three, "Sand Falling")
    telugu = make_series_video(three, "Raju Katha")
    set_video_account(telugu, "telugu")
    schedule_clips(english)
    schedule_clips(telugu)
    with session_scope() as session:
        for post in session.query(ScheduledPost).all():
            post.scheduled_at = datetime(2020, 1, 1, tzinfo=UTC)
        by_video = {p.id: p.video_id for p in session.query(ScheduledPost).all()}
    assert {by_video[p] for p in due_posts(account_key="telugu")} == {telugu}
    assert {by_video[p] for p in due_posts(account_key="english")} == {english}
    assert len(due_posts()) == len(by_video)
