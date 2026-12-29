"""YouTube channels: long parts (18-22 minutes), original shape, posted from the laptop
or from the cloud server."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from autoreel.database import session_scope
from autoreel.models import PostStatus, ScheduledPost
from autoreel.planning.service import rules_for_video
from autoreel.publish import youtube as yt
from autoreel.publish.account import (
    Account,
    connect_youtube,
    get_account,
    get_client,
    instagram_accounts,
    save_account,
    set_video_account,
    youtube_accounts,
)
from autoreel.publish.instagram import InstagramError
from autoreel.publish.scheduler import schedule_clips
from autoreel.publish.youtube_publisher import publish_youtube_post, run_due_youtube
from autoreel.relay.handover import handover, push_config, sync_results
from autoreel.relay.server import RelayServer
from autoreel.relay.transport import LocalTransport
from autoreel.render.service import original_size
from tests.test_series import make_series_video


# ------------------------------------------------------------------ helpers
class FakeYouTube:
    def __init__(self, fail: Exception | None = None, thumbnail_ok: bool = True):
        self.uploads, self.thumbnails = [], []
        self.fail, self.thumbnail_ok = fail, thumbnail_ok

    def upload(self, path, title, description="", tags=None, **kw):
        if self.fail:
            raise self.fail
        self.uploads.append({"path": Path(path), "title": title, "description": description,
                             "tags": tags or [], **kw})  # fmt: skip
        return f"vid{len(self.uploads)}"

    def set_thumbnail(self, video_id, image):
        self.thumbnails.append((video_id, Path(image).name))
        return self.thumbnail_ok


class Messages:
    def __init__(self):
        self.sent = []

    def send(self, text):
        self.sent.append(text)


def add_instagram(settings=None):
    save_account(
        Account("1784", "story.reels", "EAA", datetime.now(UTC), key="english", label="English"),
        settings,
    )


def add_youtube(key="yt-telugu", language="te", settings=None, **kw):
    account = Account(
        "UC123", "hindistoriesdemo", "REFRESH", datetime.now(UTC), host="youtube", key=key,
        label="Telugu YouTube", language=language, platform="youtube", publish_times="18:30",
        max_per_day=1, per_series_per_day=1, clip_min_seconds=1080, clip_preferred_seconds=1200,
        clip_max_seconds=1320, layout="original", **kw,
    )  # fmt: skip
    save_account(account, settings)
    return account


@pytest.fixture
def channel(app_env, tmp_path):
    """An Instagram account (the default) and a Telugu YouTube channel with a series."""
    add_instagram()
    account = add_youtube()
    vid = make_series_video(app_env, "They Call Him Weak")
    set_video_account(vid, account.key)
    posts = [o.post_id for o in schedule_clips(vid) if o.post_id]
    video = tmp_path / "part.mp4"
    video.write_bytes(b"x" * 1000)
    now = datetime.now(UTC) - timedelta(minutes=5)
    with session_scope() as session:
        for i, pid in enumerate(posts):
            post = session.get(ScheduledPost, pid)
            post.video_path = str(video)
            post.scheduled_at = now + timedelta(seconds=i)
    return {"settings": app_env, "vid": vid, "posts": posts, "account": account}


# ------------------------------------------------------------------ text rules
def test_titles_descriptions_and_tags_follow_youtube_rules():
    assert yt.video_title("Part 3 <The Night>") == "Part 3 The Night"
    long = yt.video_title("word " * 40)
    assert len(long) == yt.TITLE_LIMIT and long.endswith("…")
    assert yt.video_title("   ") == "Untitled"
    assert len(yt.video_description("a" * 6000).encode()) <= yt.DESCRIPTION_LIMIT + 3
    tags = yt.tags_from("Great #story #Part3 #story", ["They Call Him Weak"])
    assert tags == ["They Call Him Weak", "story", "Part3"]
    many = yt.tags_from(" ".join(f"#tag{i:03d}" for i in range(200)))
    assert sum(len(t) + 1 for t in many) <= yt.TAGS_LIMIT + 1
    assert yt.video_url("abc") == "https://youtu.be/abc"


def test_quota_and_expired_sign_in_errors_are_explained():
    quota = yt._error_from(403, b'{"error":{"errors":[{"reason":"quotaExceeded"}]}}')
    assert quota.transient and "daily limit" in str(quota)
    expired = yt._error_from(400, b'{"error":"invalid_grant"}')
    assert not expired.transient and "youtube-connect" in str(expired)
    busy = yt._error_from(503, b'{"error":{"message":"Backend Error"}}')
    assert busy.transient


# ------------------------------------------------------------------ resumable upload
def test_upload_goes_up_in_pieces_and_survives_a_dropped_connection(tmp_path, monkeypatch):
    video = tmp_path / "v.mp4"
    video.write_bytes(b"0123456789")
    client = yt.YouTubeClient("id", "secret", "refresh")
    monkeypatch.setattr(client, "access_token", lambda: "TOKEN")
    started = {}

    def start(size, metadata):
        started.update(size=size, metadata=metadata)
        return "https://www.googleapis.com/upload/session?upload_id=1"

    answers = iter(
        [
            (308, {"Range": "bytes=0-3"}, b""),  # first 4 bytes kept
            OSError("connection reset"),  # network drops
            (200, {}, b'{"id": "NEWVIDEO"}'),  # last piece: done
        ]
    )
    sent = []

    def send(url, headers, body=b""):
        sent.append(headers.get("Content-Range"))
        answer = next(answers)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(client, "_start_upload", start)
    monkeypatch.setattr(client, "_send", send)
    monkeypatch.setattr(client, "_uploaded_so_far", lambda url, size: 4)
    progress = []
    video_id = client.upload(
        video, "Title <1>", "About #story", ["story"], privacy="public", language="te",
        on_progress=progress.append, sleep=lambda s: None, chunk_bytes=4,
    )  # fmt: skip
    assert video_id == "NEWVIDEO"
    assert sent == ["bytes 0-3/10", "bytes 4-7/10", "bytes 4-7/10"]
    snippet = started["metadata"]["snippet"]
    assert snippet["title"] == "Title 1" and snippet["defaultAudioLanguage"] == "te"
    assert started["metadata"]["status"]["privacyStatus"] == "public"
    assert progress[-1] == 1.0


def test_upload_gives_up_on_a_real_error(tmp_path, monkeypatch):
    video = tmp_path / "v.mp4"
    video.write_bytes(b"abc")
    client = yt.YouTubeClient("id", "secret", "refresh")
    monkeypatch.setattr(client, "access_token", lambda: "TOKEN")
    monkeypatch.setattr(client, "_start_upload", lambda size, meta: "https://x/s")
    monkeypatch.setattr(
        client, "_send", lambda *a, **k: (400, {}, b'{"error":{"message":"Bad title"}}')
    )
    with pytest.raises(yt.YouTubeError, match="Bad title"):
        client.upload(video, "t", sleep=lambda s: None)


def test_client_needs_keys_and_a_sign_in():
    with pytest.raises(yt.YouTubeError, match="not connected"):
        yt.YouTubeClient("id", "secret", "")
    with pytest.raises(yt.YouTubeError, match="CLIENT_ID"):
        yt.YouTubeClient("", "", "refresh")


# ------------------------------------------------------------------ accounts
def test_connecting_a_channel_saves_long_parts_and_original_shape(app_env, monkeypatch):
    monkeypatch.setenv("AUTOREEL_YOUTUBE_CLIENT_ID", "cid")
    monkeypatch.setenv("AUTOREEL_YOUTUBE_CLIENT_SECRET", "csecret")
    from autoreel.config import get_settings

    get_settings.cache_clear()
    add_instagram()

    class Channel:
        def __init__(self, client_id, secret, refresh):
            assert (client_id, secret, refresh) == ("cid", "csecret", "R1")

        def my_channel(self):
            return {"id": "UCabc", "title": "Hindi Stories", "handle": "hindistoriesdemo"}

    account = connect_youtube(
        "yt-telugu", "Telugu YouTube", "te",
        authorize=lambda cid, secret: {"refresh_token": "R1"}, client_cls=Channel,
    )  # fmt: skip
    saved = get_account("yt-telugu")
    assert saved.is_youtube and saved.user_id == "UCabc" and saved.access_token == "R1"
    assert (saved.clip_min_seconds, saved.clip_max_seconds) == (1080, 1320)
    assert saved.layout == "original" and saved.max_per_day == 1
    assert account.extra["channel_title"] == "Hindi Stories"
    assert [a.key for a in instagram_accounts()] == ["english"]  # Instagram stays the default
    assert [a.key for a in youtube_accounts()] == ["yt-telugu"]
    with pytest.raises(InstagramError, match="YouTube channel"):
        get_client(account=saved)
    with pytest.raises(InstagramError, match="already an Instagram"):
        connect_youtube("english", authorize=lambda c, s: {"refresh_token": "R"},
                        client_cls=Channel)  # fmt: skip


def test_youtube_videos_plan_long_parts(app_env):
    add_instagram()
    add_youtube()
    vid = make_series_video(app_env, "Long Story")
    assert rules_for_video(vid, app_env).max_seconds == app_env.clip_max_seconds  # Instagram
    set_video_account(vid, "yt-telugu")
    rules = rules_for_video(vid, app_env)
    assert (rules.min_seconds, rules.preferred_seconds, rules.max_seconds) == (1080, 1200, 1320)


@pytest.mark.parametrize(
    ("size", "expected"),
    [((1080, 1920), (1080, 1920)), ((3840, 2160), (1920, 1080)), ((1281, 721), (1280, 720))],
)
def test_original_shape_is_kept_and_only_shrunk_when_huge(size, expected):
    assert original_size(*size, 1920) == expected


# ------------------------------------------------------------------ posting from the laptop
def test_laptop_uploads_parts_in_order_with_previous_part_links(channel):
    fake = FakeYouTube()
    account = channel["account"]
    account.max_per_day = 4
    save_account(account)
    results = run_due_youtube(fake, account, settings=channel["settings"])
    assert [r.status for r in results] == ["published"] * len(channel["posts"])
    first, second = fake.uploads[0], fake.uploads[1]
    assert "Part 1" in first["title"] and "Part 2" in second["title"]
    assert first["privacy"] == "private" and first["language"] == "te"
    assert "They Call Him Weak" in first["tags"]
    assert "Previous part: https://youtu.be/vid1" in second["description"]
    with session_scope() as session:
        post = session.get(ScheduledPost, channel["posts"][0])
        assert post.status == PostStatus.PUBLISHED
        assert post.permalink == "https://youtu.be/vid1" and post.media_id == "vid1"
    assert "uploaded as private" in results[0].story


def test_a_dropped_upload_is_tried_again_later(channel):
    fake = FakeYouTube(fail=yt.YouTubeError("busy", 503, transient=True))
    result = publish_youtube_post(channel["posts"][0], fake, channel["account"])
    assert result.status == "retry"
    with session_scope() as session:
        assert session.get(ScheduledPost, channel["posts"][0]).status == PostStatus.SCHEDULED


def test_an_expired_sign_in_fails_clearly(channel):
    fake = FakeYouTube(fail=yt.YouTubeError("Run youtube-connect again", 400))
    result = publish_youtube_post(channel["posts"][0], fake, channel["account"])
    assert result.status == "failed" and "youtube-connect" in result.message


# ------------------------------------------------------------------ posting from the cloud
def test_cloud_server_uploads_to_youtube_and_laptop_syncs(channel, tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOREEL_RELAY_HOST", "ubuntu@test")
    monkeypatch.setenv("AUTOREEL_YOUTUBE_CLIENT_ID", "cid")
    monkeypatch.setenv("AUTOREEL_YOUTUBE_CLIENT_SECRET", "csecret")
    from autoreel.config import get_settings

    get_settings.cache_clear()
    settings = get_settings()
    start = datetime.now(UTC) + timedelta(hours=1)
    with session_scope() as session:
        for i, pid in enumerate(channel["posts"]):
            session.get(ScheduledPost, pid).scheduled_at = start + timedelta(minutes=i)

    def files_for(post_id, _settings):
        folder = tmp_path / "renders" / post_id
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "v.mp4").write_bytes(b"video" * 500)
        (folder / "c.jpg").write_bytes(b"jpeg")
        return {"video": folder / "v.mp4", "cover": folder / "c.jpg"}

    server_dir = tmp_path / "server"
    transport = LocalTransport(server_dir)
    channel["account"].max_per_day = 4
    save_account(channel["account"])
    push_config(settings, transport)
    config = (server_dir / "config.json").read_text()
    assert '"platform": "youtube"' in config and '"client_id": "cid"' in config

    fake, messages = FakeYouTube(), Messages()
    seen = {}

    def factory(account, cfg):
        seen.update(account=account, keys=cfg["youtube"])
        return fake

    server = RelayServer(server_dir, youtube_factory=factory, telegram=messages,
                         sleep=lambda s: None)  # fmt: skip
    result = handover(settings, transport, files_for=files_for)
    assert len(result.sent) == len(channel["posts"]) and not result.errors
    server.run_once(now=start + timedelta(hours=1))
    assert len(fake.uploads) == len(channel["posts"])
    assert seen["account"]["access_token"] == "REFRESH" and seen["keys"]["client_id"] == "cid"
    assert "Previous part: https://youtu.be/vid1" in fake.uploads[1]["description"]
    assert fake.thumbnails[0] == ("vid1", "cover.jpg")
    assert any(m.startswith("[Telugu YouTube] Posted on YouTube") for m in messages.sent)

    synced = sync_results(settings, transport)
    assert len(synced.published) == len(channel["posts"])
    with session_scope() as session:
        post = session.get(ScheduledPost, channel["posts"][0])
        assert post.status == PostStatus.PUBLISHED and post.permalink == "https://youtu.be/vid1"


def test_sign_in_catches_googles_answer_in_the_local_server(monkeypatch):
    import threading
    import urllib.parse
    import urllib.request

    def press_allow(url):
        query = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        back = f"{query['redirect_uri'][0]}/?code=ONE-TIME&state={query['state'][0]}"
        direct = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # straight to this PC
        threading.Thread(target=lambda: direct.open(back, timeout=5).read()).start()

    sent = {}

    def token_answer(url, form):
        sent.update(form)
        return {"refresh_token": "KEEP", "access_token": "NOW"}

    monkeypatch.setattr(yt, "_post_form", token_answer)
    tokens = yt.authorize_in_browser("id", "secret", open_browser=press_allow, timeout=10,
                                     printer=lambda *a: None)  # fmt: skip
    assert tokens["refresh_token"] == "KEEP"
    assert sent["code"] == "ONE-TIME" and sent["code_verifier"]


def test_sign_in_stops_when_the_answer_is_not_ours(monkeypatch):
    import threading
    import urllib.parse
    import urllib.request

    def wrong_state(url):
        query = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        back = f"{query['redirect_uri'][0]}/?code=X&state=someone-else"
        direct = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # straight to this PC
        threading.Thread(target=lambda: direct.open(back, timeout=5).read()).start()

    with pytest.raises(yt.YouTubeError, match="did not match"):
        yt.authorize_in_browser("id", "secret", open_browser=wrong_state, timeout=10,
                                printer=lambda *a: None)  # fmt: skip
