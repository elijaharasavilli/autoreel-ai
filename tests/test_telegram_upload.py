"""Send a video to the bot: channel → series name → confirm → download into the inbox."""

import os
import time

import pytest

from autoreel.automation import download, upload
from autoreel.automation.autopilot import Autopilot
from autoreel.automation.pipeline import _series_name_for, find_new_videos
from autoreel.automation.state import load_state
from autoreel.automation.telegram import Notifier, TelegramError
from autoreel.publish.account import set_video_account
from tests.test_account_swap import add
from tests.test_series import make_series_video

OWNER = 42


class ChatBot:
    """A fake bot that records everything (texts with their buttons)."""

    def __init__(self):
        self.sent = []  # (text, buttons)
        self.edits = []
        self.answered = []
        self.next_id = 100
        self.files = {}

    def updates(self, offset, wait):
        return []

    def send(self, chat_id, text):
        self.sent.append((text, None))

    def send_message(self, chat_id, text, buttons=None):
        self.sent.append((text, buttons))
        self.next_id += 1
        return self.next_id

    def edit_message(self, chat_id, message_id, text, buttons=None):
        self.edits.append(text)

    def answer_callback(self, callback_id, text=""):
        self.answered.append(callback_id)

    def get_file_path(self, file_id):
        return f"videos/{file_id}.mp4"

    def download_file(self, file_path, target, on_progress=None):
        data = self.files.get(file_path, b"video bytes")
        open(target, "wb").write(data)
        if on_progress:
            on_progress(len(data), len(data))


@pytest.fixture
def channels(app_env):
    add("english", "en", "1", "english.stories.demo", "English Stories", "18:30")
    add("telugu", "te", "2", "telugu.stories.demo", "Telugu Stories", "19:00")
    add("hindi", "hi", "3", "hindi.stories.demo", "Hindi Stories", "18:00")
    return app_env


@pytest.fixture
def pilot(channels):
    bot = ChatBot()
    pilot = Autopilot(channels, printer=lambda m: None)
    pilot.notify = Notifier(bot, str(OWNER))
    pilot.downloader = download.Downloader(channels, bot, str(OWNER), printer=lambda m: None)
    return pilot, bot


def video_message(message_id=7, size=5_000_000, name="VID_2026.mp4", chat=OWNER, as_file=True):
    media = {"file_id": f"FILE{message_id}", "file_size": size, "file_name": name}
    if as_file:
        media["mime_type"] = "video/mp4"
        return {"message_id": message_id, "chat": {"id": chat}, "document": media}
    return {"message_id": message_id, "chat": {"id": chat}, "video": media}


def tap(pilot, data, chat=OWNER):
    pilot.handle_update(
        {"update_id": 1, "callback_query": {"id": "cb", "data": data,
                                            "message": {"chat": {"id": chat}}}}
    )  # fmt: skip


def say(pilot, text, chat=OWNER):
    pilot.handle_update({"update_id": 1, "message": {"chat": {"id": chat}, "text": text}})


def labels(buttons):
    return [label for row in buttons or [] for label, _ in row]


def test_whole_flow_lands_the_video_in_the_right_inbox(pilot, channels):
    p, bot = pilot
    p.handle_update({"update_id": 1, "message": video_message()})
    text, buttons = bot.sent[-1]
    assert "Which channel" in text and "4.8 MB" in text
    assert "Hindi Stories (Hindi)" in labels(buttons)
    tap(p, "ch:hindi")
    assert "series name" in bot.sent[-1][0]
    say(p, "love ki century")
    card, buttons = bot.sent[-1]
    assert "Hindi Stories (@hindi.stories.demo), Hindi" in card
    assert "a new series, starting at Part 1" in card
    assert labels(buttons)[0] == "✅ Start"
    tap(p, "go")
    assert "Downloading love ki century" in bot.sent[-1][0]
    job = load_state()["downloads"][0]
    assert p.downloader.run_one(job)
    saved = channels.inbox_dir / "hindi" / "love ki century.mp4"
    assert saved.read_bytes() == b"video bytes"
    assert download.read_series_sidecar(saved) == "love ki century"
    assert load_state()["downloads"] == [] and load_state()["drops"] == []
    assert "Saved love ki century in the hindi inbox" in bot.edits[-1]
    # Autopilot picks it up with the typed name (not the file name)
    old = time.time() - 120
    os.utime(saved, (old, old))
    assert saved in find_new_videos(channels)
    assert _series_name_for(saved) == ("love ki century", True)


def test_next_part_of_an_existing_series_is_offered_and_continues(pilot, channels):
    vid = make_series_video(channels, "Love Ki Century")
    set_video_account(vid, "hindi")
    p, bot = pilot
    p.handle_update({"update_id": 1, "message": video_message()})
    tap(p, "ch:hindi")
    assert labels(bot.sent[-1][1])[0] == "Love Ki Century"
    tap(p, "nm:0")
    assert "goes on after Part" in bot.sent[-1][0]
    tap(p, "go")
    job = load_state()["downloads"][0]
    p.downloader.run_one(job)
    assert (channels.inbox_dir / "hindi" / "Love Ki Century.mp4").exists()


def test_cancel_and_strangers(pilot, channels):
    p, bot = pilot
    p.handle_update({"update_id": 1, "message": video_message(chat=999)})
    assert bot.sent == []  # a stranger's video is ignored
    p.handle_update({"update_id": 1, "message": video_message()})
    tap(p, "dc", chat=999)
    assert load_state()["drops"]  # a stranger can't cancel either
    tap(p, "dc")
    assert "cancelled" in bot.sent[-1][0] and load_state()["drops"] == []


def test_two_videos_are_asked_about_one_after_the_other(pilot):
    p, bot = pilot
    p.handle_update({"update_id": 1, "message": video_message(7)})
    p.handle_update({"update_id": 2, "message": video_message(8)})
    assert "after the 1 before it" in bot.sent[-2][0]
    assert "Which channel" in bot.sent[-1][0]  # the open question is shown again
    tap(p, "ch:telugu")
    say(p, "Story One")
    tap(p, "go")
    assert "Which channel" in bot.sent[-1][0]  # now the second video
    assert len(load_state()["drops"]) == 1


def test_commands_still_work_while_a_question_is_open(pilot):
    p, bot = pilot
    p.handle_update({"update_id": 1, "message": video_message()})
    say(p, "/status")
    assert "AutoReel status" in bot.sent[-1][0]


def test_big_video_waits_for_the_setup(pilot, channels):
    p, bot = pilot
    p.handle_update({"update_id": 1, "message": video_message(size=1_900_000_000)})
    assert "1.8 GB" in bot.sent[-1][0]
    tap(p, "ch:telugu")
    say(p, "Big Movie")
    tap(p, "go")
    assert "one-time setup" in bot.sent[-1][0] or "one-time setup" in bot.sent[-2][0]
    job = load_state()["downloads"][0]
    assert not p.downloader.run_one(job)
    assert load_state()["downloads"] == [job]  # kept for after the setup


def test_big_video_uses_the_full_connection(pilot, channels, monkeypatch):
    monkeypatch.setenv("AUTOREEL_TELEGRAM_API_ID", "123")
    monkeypatch.setenv("AUTOREEL_TELEGRAM_API_HASH", "abc")
    from autoreel.config import get_settings

    get_settings.cache_clear()
    p, bot = pilot
    p.settings = p.downloader.settings = get_settings()
    fetched = []

    def fake_big(job, settings, part, on_progress):
        fetched.append(job["message_id"])
        part.write_bytes(b"big")
        on_progress(5, 10)
        on_progress(10, 10)

    monkeypatch.setattr(download, "download_big", fake_big)
    job = {"message_id": 9, "file_id": "F9", "suffix": ".mkv", "size": 1_900_000_000,
           "account": "telugu", "series": 'Bad: name?'}  # fmt: skip
    assert p.downloader.run_one(job)
    assert fetched == [9]
    assert (channels.inbox_dir / "telugu" / "Bad name.mkv").read_bytes() == b"big"
    assert any("50%" in e for e in bot.edits)


def test_failed_download_says_so_and_forgets_the_job(pilot, channels):
    p, bot = pilot

    def broken(*a, **k):
        raise TelegramError("Download from Telegram failed: timed out")

    bot.download_file = broken
    job = {"message_id": 1, "file_id": "F1", "suffix": ".mp4", "size": 10, "account": "hindi",
           "series": "X"}  # fmt: skip
    assert not p.downloader.run_one(job)
    assert "Could not download X" in bot.sent[-1][0]
    assert not list((channels.inbox_dir / "hindi").glob("*.mp4"))


def test_names_never_overwrite_a_waiting_video(channels):
    job = {"account": "hindi", "series": "Same", "suffix": ".mp4"}
    first = download.target_path(job, channels)
    first.write_bytes(b"1")
    assert download.target_path(job, channels).name == "Same (2).mp4"


def test_not_a_video_is_ignored():
    pdf = {"document": {"file_name": "notes.pdf", "mime_type": "application/pdf"}}
    assert upload.video_in(pdf) is None
    assert upload.video_in(video_message(as_file=False))["suffix"] == ".mp4"


def test_full_connection_download_is_wired_right(app_env, tmp_path, monkeypatch):
    """download_big with a stand-in for Telethon: logs in as the bot, finds the message by
    its ID (no chat needed), downloads with progress, and always disconnects."""
    import telethon

    calls = []

    class FakeMessage:
        media = object()

    class FakeClient:
        def __init__(self, session, api_id, api_hash, receive_updates=True):
            calls.append(("init", api_id, api_hash, receive_updates))

        async def start(self, bot_token):
            calls.append(("start", bot_token))

        async def get_messages(self, entity, ids):
            calls.append(("get", entity, ids))
            return [FakeMessage()]

        async def download_media(self, message, file, progress_callback):
            progress_callback(1, 2)
            open(file, "wb").write(b"movie")
            calls.append(("download", file))

        async def disconnect(self):
            calls.append(("bye",))

    monkeypatch.setattr(telethon, "TelegramClient", FakeClient)
    monkeypatch.setenv("AUTOREEL_TELEGRAM_BOT_TOKEN", "123:abc")
    monkeypatch.setenv("AUTOREEL_TELEGRAM_API_ID", "77")
    monkeypatch.setenv("AUTOREEL_TELEGRAM_API_HASH", "hash")
    from autoreel.config import get_settings

    get_settings.cache_clear()
    part = tmp_path / "x.part"
    seen = []
    download.download_big({"message_id": 5}, get_settings(), part, lambda d, t: seen.append(d))
    assert part.read_bytes() == b"movie" and seen == [1]
    assert calls[0] == ("init", 77, "hash", False)  # no update stream: the bot keeps its messages
    assert ("start", "123:abc") in calls and ("get", None, [5]) in calls
    assert calls[-1] == ("bye",)


def test_empty_api_lines_in_env_are_fine(app_env, monkeypatch):
    monkeypatch.setenv("AUTOREEL_TELEGRAM_API_ID", "")
    monkeypatch.setenv("AUTOREEL_TELEGRAM_API_HASH", "")
    from autoreel.config import get_settings

    get_settings.cache_clear()
    assert not download.big_files_ready(get_settings())
    monkeypatch.setenv("AUTOREEL_TELEGRAM_API_ID", "12a")
    monkeypatch.setenv("AUTOREEL_TELEGRAM_BOT_TOKEN", "1:x")
    get_settings.cache_clear()
    ok, message = download.check_big_files(get_settings())
    assert not ok and "only digits" in message
