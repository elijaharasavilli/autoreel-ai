# ruff: noqa: F811, E501  (pytest fixtures imported from other tests)
"""The limit of 4 a day, the Telegram menu, approvals with previews, and best clips."""

import json
import os
import threading
import time
from collections import Counter
from datetime import UTC, datetime, timedelta
from datetime import time as dtime
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from autoreel.automation import control, download
from autoreel.automation.pipeline import (
    BEST_CLIPS_FOLDER,
    find_new_videos,
    process_video_file,
    video_mode,
)
from autoreel.automation.state import load_state, update_state
from autoreel.automation.telegram import TelegramBot, TelegramError
from autoreel.database import session_scope
from autoreel.models import (
    Clip,
    ClipStatus,
    PostStatus,
    ProcessingMode,
    RelayJob,
    ScheduledPost,
    Video,
)
from autoreel.publish.account import get_account, save_account, set_video_account
from autoreel.publish.limits import laptop_posts, posted_today, room_today
from autoreel.publish.publisher import run_due
from autoreel.publish.scheduler import (
    as_local,
    local_now,
    post_next_now,
    rearrange_waiting,
    schedule_clips,
)
from autoreel.relay.handover import push_config, push_config_if_changed
from autoreel.relay.server import RelayServer
from tests.conftest import make_test_video, needs_ffmpeg
from tests.test_automation import _fake_transcribe
from tests.test_relay import ServerInstagram, _hand, cloud  # noqa: F401
from tests.test_series import make_series_video
from tests.test_telegram_upload import (  # noqa: F401
    OWNER,
    channels,
    labels,
    pilot,
    say,
    video_message,
)


def tap(p, data, message_id=None):
    message = {"chat": {"id": OWNER}}
    if message_id:
        message["message_id"] = message_id
    p.handle_update(
        {"update_id": 1, "callback_query": {"id": "cb", "data": data, "message": message}}
    )


def datas(buttons):
    return [data for row in buttons or [] for _, data in row]


def story(app, name, key="hindi"):
    vid = make_series_video(app, name)
    set_video_account(vid, key)
    return vid


def publish(post_id, when=None):
    with session_scope() as session:
        post = session.get(ScheduledPost, post_id)
        post.status, post.published_at = PostStatus.PUBLISHED, when or datetime.now(UTC)
        post.media_id = f"m-{post_id[:6]}"


def set_times(key, times, per_day=0, per_story=0):
    account = get_account(key)
    account.publish_times, account.max_per_day = times, per_day
    account.per_series_per_day = per_story
    save_account(account)


def all_due(posts):
    start = datetime.now(UTC) - timedelta(minutes=len(posts) + 1)
    with session_scope() as session:
        for i, pid in enumerate(posts):
            session.get(ScheduledPost, pid).scheduled_at = start + timedelta(minutes=i)


# ------------------------------------------------------------------ 4 a day
def test_a_channel_can_never_be_set_above_four(channels):
    set_times("hindi", "10:00,12:00,14:00,16:00,18:00,20:00", per_day=9)
    assert get_account("hindi").daily_max(channels) == 4


def test_late_parts_stop_at_the_limit_and_move_to_tomorrow(channels, monkeypatch):
    set_times("hindi", "18:00,20:00", per_day=2, per_story=2)
    vid = story(channels, "Long Story")
    posts = [o.post_id for o in schedule_clips(vid) if o.post_id]
    assert len(posts) >= 3
    all_due(posts)

    def fake_publish(post_id, *a, **k):
        from autoreel.publish.publisher import PublishResult

        publish(post_id)
        return PublishResult(post_id, "", "published")

    monkeypatch.setattr("autoreel.publish.publisher.publish_post", fake_publish)
    results = run_due(None, "3", account_key="hindi")
    assert [r.status for r in results] == ["published", "published", "held"]
    assert "limit of 2 a day" in results[-1].message
    assert posted_today("hindi") == 2 and room_today("hindi") == 0
    with session_scope() as session:
        left = session.query(ScheduledPost).filter_by(status=PostStatus.SCHEDULED).all()
        assert left and all(as_local(p.scheduled_at).date() > local_now().date() for p in left)
    assert run_due(None, "3", account_key="hindi") == []  # said once, not every minute
    post, message = post_next_now()
    assert post is None and "limit" in message


def test_new_times_never_put_more_than_the_limit_on_one_day(channels):
    set_times("hindi", "10:00,13:00,16:00,19:00,22:00", per_day=4, per_story=4)
    for name in ("Story A", "Story B", "Story C", "Story D"):
        schedule_clips(story(channels, name))
    first = rearrange_waiting(only_account="hindi")
    per_day = Counter(when.date() for _, when in first)
    assert max(per_day.values()) <= 4 and sum(per_day.values()) == len(first)


def test_reels_already_posted_today_count_when_new_times_are_given(channels):
    set_times("hindi", "00:01,23:58,23:59", per_day=2, per_story=2)
    vid = story(channels, "Story A")
    posts = [o.post_id for o in schedule_clips(vid) if o.post_id]
    publish(posts[0])
    noon = datetime.combine(local_now().date(), dtime(0, 0)).astimezone()
    times = rearrange_waiting(only_account="hindi", start_at=noon)
    today = [w for _, w in times if w.date() == local_now().date()]
    assert len(today) == 1  # one is out already, the limit is 2


def test_server_keeps_the_limit_and_counts_the_laptops_posts(cloud, monkeypatch):
    account = get_account("english")
    account.max_per_day = 2
    save_account(account)
    elsewhere = {"english": [datetime.now(UTC).isoformat()]}
    monkeypatch.setattr("autoreel.publish.limits.laptop_posts", lambda s: elsewhere)
    push_config(cloud["settings"], cloud["transport"])
    _hand(cloud)
    with session_scope() as session:  # due a moment ago, so "today" is really today
        jobs = [r.job_id for r in session.query(RelayJob).all()]
    server = cloud["server"]
    server.take_incoming(state := server.load_state())
    base = datetime.now(UTC) - timedelta(minutes=5)
    order = sorted(jobs, key=lambda j: state["jobs"][j]["scheduled_at"])
    for i, job in enumerate(order):
        state["jobs"][job]["scheduled_at"] = (base + timedelta(seconds=i)).isoformat()
    server.save(state)
    assert len(server.run_once()) == 1  # 1 on the laptop + 1 here = 2
    state = server.load_state()
    held = state["jobs"][order[1]]
    assert held["status"] == "waiting" and "limit" not in state["jobs"][order[0]]["message"]
    assert server.run_once() == []
    tomorrow = datetime.now(UTC) + timedelta(days=1)
    assert len(server.run_once(now=tomorrow)) >= 1  # goes on the next day


def test_new_time_from_the_laptop_ends_the_servers_hold(tmp_path):
    server = RelayServer(tmp_path / "s", client_factory=lambda a: ServerInstagram())
    old = {"scheduled_at": "2026-12-29T10:00:00+00:00", "status": "waiting", "revision": 0,
           "held_until": "2026-12-30T10:00:00+00:00", "next_try": "2026-12-30T11:00:00+00:00"}  # fmt: skip
    state = {"jobs": {"j": old}}
    new = {"job_id": "j", "revision": 1, "state": "active",
           "scheduled_at": "2026-12-29T12:00:00+00:00"}  # fmt: skip
    (server.folder / "incoming" / "j.r1.json").write_text(json.dumps(new))
    server.take_incoming(state)
    due = server.due_jobs(state, datetime(2026, 12, 29, 12, 1, tzinfo=UTC))
    assert [job_id for job_id, _ in due] == ["j"]


def test_paused_channel_stops_on_the_server_and_changes_are_sent_once(cloud):
    settings, transport = cloud["settings"], cloud["transport"]
    assert not push_config_if_changed(settings, transport)  # nothing new
    _hand(cloud)
    account = get_account("english")
    account.extra = {"paused": True}
    save_account(account)
    assert push_config_if_changed(settings, transport)
    assert cloud["server"].run_once(now=cloud["start"] + timedelta(hours=1)) == []


def test_laptop_posts_leaves_out_what_the_server_posted(channels):
    vid = story(channels, "Story A")
    posts = [o.post_id for o in schedule_clips(vid) if o.post_id]
    publish(posts[0])
    publish(posts[1])
    with session_scope() as session:
        session.add(RelayJob(post_id=posts[1], job_id="x", remote_status="published"))
    assert len(laptop_posts(channels)["hindi"]) == 1


# ------------------------------------------------------------------ videos in line
def test_waiting_shows_all_and_old_ones_can_be_removed(pilot):
    p, bot = pilot
    for i in (7, 8, 9):
        p.handle_update({"update_id": i, "message": video_message(i, name=f"Film {i}.mp4")})
    say(p, "/waiting")
    text, buttons = bot.sent[-1]
    assert "3 video(s)" in text and "Film 8.mp4" in text
    tap(p, "m:wx:7")
    assert [d["message_id"] for d in load_state()["drops"]] == [8, 9]
    tap(p, "m:wq:9")  # answer the newest first
    assert "Film 9.mp4" in bot.sent[-1][0] and "Which channel" in bot.sent[-1][0]
    tap(p, "m:wall")
    assert load_state()["drops"]  # asks first
    tap(p, "m:wallyes")
    assert load_state()["drops"] == []


def test_an_old_button_only_touches_its_own_video(pilot):
    p, bot = pilot
    for i in (7, 8):
        p.handle_update({"update_id": i, "message": video_message(i)})
    tap(p, "dc#8")
    assert [d["message_id"] for d in load_state()["drops"]] == [7]
    tap(p, "dc#8")  # tapped twice: video 7 must stay
    assert [d["message_id"] for d in load_state()["drops"]] == [7]
    assert "Which channel" in bot.sent[-1][0]


def test_same_file_as_in_the_folder_is_noticed(pilot, channels):
    folder = channels.inbox_dir / "hindi"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "King Evolution.mp4").write_bytes(b"x" * 1234)
    p, bot = pilot
    p.handle_update({"update_id": 1, "message": video_message(size=1234)})
    assert "already added: King Evolution.mp4" in bot.sent[-1][0]


# ------------------------------------------------------------------ menu and settings
def test_menu_and_channel_settings(pilot, channels):
    p, bot = pilot
    say(p, "/menu")
    assert "Hindi Stories: 0 of 4 posted today" in bot.sent[-1][0]
    tap(p, "m:cs")
    assert "m:c:hindi" in datas(bot.sent[-1][1])
    tap(p, "m:d:hindi:2")
    assert get_account("hindi").daily_max(channels) == 2
    assert "● 2/day" in labels(bot.sent[-1][1]) and "at most 2" in bot.sent[-1][0]
    tap(p, "m:d:hindi:40")
    assert get_account("hindi").daily_max(channels) == 4
    tap(p, "m:s:hindi:1")
    assert get_account("hindi").series_daily_max(channels) == 1
    assert get_account("telugu").max_per_day == 0  # other channels stay as they were
    tap(p, "m:a:hindi")
    assert get_account("hindi").approval(channels) == "auto"
    tap(p, "m:y:hindi")
    assert get_account("hindi").style == "clips"
    say(p, "/help")
    assert "/approvals" in bot.sent[-1][0]


def test_every_menu_button_answers(pilot):
    p, bot = pilot
    seen, todo = set(), ["m:home", "m:c:hindi"]
    while todo:
        data = todo.pop()
        if data in seen:
            continue
        seen.add(data)
        assert len(data.encode()) <= 64
        before = len(bot.sent)
        tap(p, data)
        assert len(bot.sent) > before, data
        todo += [d for d in datas(bot.sent[-1][1]) if d.startswith("m:")]
    assert len(seen) > 30


def test_typed_times(pilot, channels):
    p, bot = pilot
    tap(p, "m:t:hindi")
    say(p, "evening")
    assert "don't understand" in bot.sent[-1][0]
    say(p, "9pm, 18:00, 7.30 pm")
    assert get_account("hindi").publish_times == "18:00,19:30,21:00"
    assert "4 a day needs 4 times" in bot.sent[-1][0]
    say(p, "10:00")  # not asked any more: a normal message
    assert get_account("hindi").publish_times == "18:00,19:30,21:00"
    tap(p, "m:t:hindi")
    p.handle_update({"update_id": 1, "message": video_message()})  # a video ends the question
    assert not load_state().get("asking")


@pytest.mark.parametrize("text", ["25:00", "6", "13pm", "18:75", "", "a:b"])
def test_wrong_times_are_refused(text):
    with pytest.raises(ValueError):
        control.parse_clock_times(text)


def test_12_oclock():
    assert control.parse_clock_times("12am, 12:30 pm") == [dtime(0, 0), dtime(12, 30)]


def test_pause_one_channel_and_resume_without_a_burst(pilot, channels):
    set_times("hindi", "00:01,23:59", per_day=4, per_story=4)
    posts = [o.post_id for o in schedule_clips(story(channels, "Story A")) if o.post_id]
    all_due(posts)
    p, bot = pilot
    tap(p, "m:p:hindi")
    assert get_account("hindi").is_paused and "PAUSED" in bot.sent[-1][0]
    assert run_due(None, "3", account_key="hindi") == []
    p.warn_late()
    assert "Late" not in bot.sent[-1][0]
    tap(p, "m:p:hindi")
    assert not get_account("hindi").is_paused
    with session_scope() as session:
        assert all(
            session.get(ScheduledPost, pid).scheduled_at > datetime.now(UTC) for pid in posts
        )


def test_menu_changes_in_place(pilot):
    p, bot = pilot
    tap(p, "m:home", message_id=55)
    assert bot.sent == [] and "AutoReel: running" in bot.edits[-1]

    def refuse(*a, **k):
        raise TelegramError("there is no text in the message to edit")

    bot.edit_message = refuse
    tap(p, "m:home", message_id=55)
    assert "AutoReel: running" in bot.sent[-1][0]


# ------------------------------------------------------------------ approvals
def propose(video_id):
    with session_scope() as session:
        clips = session.query(Clip).filter_by(video_id=video_id).all()
        for clip in clips:
            clip.status = ClipStatus.PROPOSED
        return len(clips)


def test_approve_puts_every_part_in_the_queue(pilot, channels):
    vid = story(channels, "King Evolution")
    count = propose(vid)
    p, bot = pilot
    say(p, "/approvals")
    assert f"King Evolution ({count})" in labels(bot.sent[-1][1])
    tap(p, f"m:ap:{vid}")
    assert "waiting for your yes" in bot.sent[-1][0] and "Hindi Stories" in bot.sent[-1][0]
    tap(p, f"m:ok:{vid}")
    assert f"{count} in the queue" in bot.sent[-1][0]
    tap(p, f"m:ok:{vid}")  # a second tap changes nothing
    assert "already" in bot.sent[-1][0]
    with session_scope() as session:
        assert session.query(ScheduledPost).count() == count


def test_reject_asks_first(pilot, channels):
    vid = story(channels, "King Evolution")
    propose(vid)
    p, bot = pilot
    tap(p, f"m:no:{vid}")
    assert control.waiting_clips(vid)
    tap(p, f"m:noyes:{vid}")
    assert not control.waiting_clips(vid)


def test_videos_still_being_made_are_not_offered(channels):
    vid = story(channels, "King Evolution")
    propose(vid)
    update_state(channels, pending_videos={vid: {}})
    assert control.videos_to_approve(channels) == []


@needs_ffmpeg
def test_preview_is_cut_and_sent(pilot, channels, tmp_path):
    from autoreel.media.probe import probe_video

    vid = story(channels, "King Evolution")
    propose(vid)
    source = make_test_video(tmp_path / "full.mp4", seconds=60, size="1280x720")
    with session_scope() as session:
        session.get(Video, vid).stored_path = str(source)
    p, bot = pilot
    got = []

    def send_video(chat, path, caption, buttons):
        got.append((probe_video(path), caption, datas(buttons)))

    bot.send_video = send_video
    p.send_preview(vid, 1)
    info, caption, buttons = got[0]
    clip = control.waiting_clips(vid)[1]
    assert abs(info.duration_seconds - clip.duration) < 0.5 and info.width == 640
    assert "Part 2" in caption and f"m:pv:{vid}:0" in buttons and f"m:ok:{vid}" in buttons
    assert not list((channels.work_dir / "previews").glob("*.mp4"))  # cleaned up
    source.unlink()
    p.send_preview(vid, 0)
    assert "not on the laptop any more" in bot.sent[-1][0]


def test_send_video_really_uploads_the_file(tmp_path):
    seen = {}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            seen.update(path=self.path, type=self.headers["Content-Type"], body=body)
            answer = b'{"ok": true, "result": {}}'
            self.send_response(200)
            self.send_header("Content-Length", str(len(answer)))
            self.end_headers()
            self.wfile.write(answer)

        def log_message(self, *a):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        bot = TelegramBot("1:x")
        bot.base = f"http://127.0.0.1:{server.server_port}/bot1:x"
        video = tmp_path / "p.mp4"
        video.write_bytes(bytes(range(256)) * 10)
        bot.send_video(42, video, "Part 1 • வணக்கம்", [[("Next", "m:pv:x:1")]])
    finally:
        server.shutdown()
        server.server_close()
    from email.parser import BytesParser

    raw = b"Content-Type: " + seen["type"].encode() + b"\r\n\r\n" + seen["body"]
    parts = {
        part.get_param("name", header="content-disposition"): part.get_payload(decode=True)
        for part in BytesParser().parsebytes(raw).get_payload()
    }
    assert seen["path"].endswith("/sendVideo") and parts["chat_id"] == b"42"
    assert parts["video"] == bytes(range(256)) * 10
    assert parts["caption"].decode() == "Part 1 • வணக்கம்"
    assert json.loads(parts["reply_markup"])["inline_keyboard"][0][0]["text"] == "Next"


# ------------------------------------------------------------------ best clips
def fast_plan(monkeypatch, seen):
    from autoreel.automation import pipeline
    from autoreel.planning.embeddings import TfidfEmbedder
    from autoreel.planning.schema import DurationRules

    real = pipeline.plan_clips

    def plan(vid, mode, rules=None):
        seen.append((mode, rules))
        short = DurationRules(min_seconds=4, preferred_seconds=8, max_seconds=12)
        return real(vid, mode, rules=short, use_llm=False, use_scenes=False,
                    embedder=TfidfEmbedder())  # fmt: skip

    monkeypatch.setattr(pipeline, "plan_clips", plan)


@needs_ffmpeg
def test_best_clips_folder_end_to_end(pilot, channels, monkeypatch):
    from autoreel.planning.service import latest_plan_clips
    from autoreel.series.service import get_series

    find_new_videos(channels)  # makes the folders
    source = channels.inbox_dir / "hindi" / BEST_CLIPS_FOLDER / "Big Podcast.mp4"
    make_test_video(source, seconds=26)
    old = time.time() - 120
    os.utime(source, (old, old))
    assert find_new_videos(channels) == [source]
    seen = []
    fast_plan(monkeypatch, seen)
    result = process_video_file(source, channels, steps={"transcribe": _fake_transcribe(channels)})
    assert result.ok, result.message
    mode, rules = seen[0]
    assert mode == ProcessingMode.HIGHLIGHTS and (rules.min_seconds, rules.max_seconds) == (20, 60)
    assert get_series(result.video_id).name == "Big Podcast Best Clips"
    assert "best clips are ready" in result.message
    _, clips = latest_plan_clips(result.video_id)
    assert clips and all(c.kind == "highlight" for c in clips)

    p, bot = pilot
    p._offer_approval(result)
    assert "score" in bot.sent[-1][0]
    count = len(clips)
    first = control.waiting_clips(result.video_id)[0]
    monkeypatch.setattr(p, "send_preview", lambda *a: None)
    tap(p, f"m:sk:{first.id}:0")
    tap(p, f"m:ok:{result.video_id}")
    with session_scope() as session:
        posts = session.query(ScheduledPost).order_by(ScheduledPost.scheduled_at).all()
        assert len(posts) == count - 1 and all("Part" not in q.title for q in posts)
        ranks = [session.get(Clip, q.clip_id).rank for q in posts]
        assert ranks == sorted(ranks)  # best score first
    # a restart half-way goes on as best clips too
    assert video_mode(result.video_id, channels) == ProcessingMode.HIGHLIGHTS


@needs_ffmpeg
def test_auto_approval_for_one_channel_only(channels, monkeypatch):
    account = get_account("hindi")
    account.extra = {"approval": "auto"}
    save_account(account)
    seen = []
    fast_plan(monkeypatch, seen)
    done = {}
    for key in ("hindi", "telugu"):
        source = channels.inbox_dir / key / f"Tale {key}.mp4"
        source.parent.mkdir(parents=True, exist_ok=True)
        make_test_video(source, seconds=26)
        done[key] = process_video_file(
            source, channels, steps={"transcribe": _fake_transcribe(channels)}
        )
    assert done["hindi"].posts_scheduled > 0 and done["telugu"].posts_scheduled == 0
    assert seen[0] == (ProcessingMode.SEQUENTIAL, None)


def test_style_chosen_on_telegram_wins(pilot, channels):
    from autoreel.automation.pipeline import wants_best_clips

    p, bot = pilot
    p.handle_update({"update_id": 1, "message": video_message(name="Talk.mp4")})
    tap(p, "ch:hindi#7")
    say(p, "Big Podcast")
    assert "Style: Story parts" in bot.sent[-1][0]
    tap(p, "st:clips#7")
    assert "Style: Best clips" in bot.sent[-1][0]
    tap(p, "go#7")
    p.downloader.run_one(load_state()["downloads"][0])
    saved = channels.inbox_dir / "hindi" / "Big Podcast.mp4"
    assert download.read_series_sidecar(saved) == "Big Podcast"
    assert wants_best_clips(saved, "hindi", channels)
