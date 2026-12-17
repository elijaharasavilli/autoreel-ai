"""Cloud server: the laptop hands posts over, the server posts them, the laptop syncs."""

import json
from datetime import UTC, datetime, timedelta

import pytest

from autoreel.database import session_scope
from autoreel.models import (
    Clip,
    PostedComment,
    PostStatus,
    RelayJob,
    ScheduledPost,
    SeriesComment,
    StoryPost,
)
from autoreel.publish.account import Account, save_account
from autoreel.publish.publisher import due_posts, publish_post
from autoreel.publish.scheduler import schedule_clips
from autoreel.publish.tunnel import local_urls_for
from autoreel.relay.handover import (
    handover,
    posts_on_server,
    push_config,
    relay_status_line,
    sync_results,
)
from autoreel.relay.server import RelayServer
from autoreel.relay.transport import LocalTransport, RelayError
from tests.test_publish import FakeInstagram
from tests.test_series import make_series_video


class ServerInstagram(FakeInstagram):
    def __init__(self, fail_titles=()):
        super().__init__()
        self.counter = 0
        self.comments = []
        self.deleted = []

    def publish(self, ig_id, container_id):
        self.counter += 1
        self.published.append(container_id)
        return f"media-{self.counter}"

    def comment(self, media_id, message):
        self.comments.append((media_id, message))
        return f"comment-{len(self.comments)}"


class Messages:
    def __init__(self):
        self.sent = []

    def send(self, text):
        self.sent.append(text)


@pytest.fixture
def cloud(app_env, tmp_path, monkeypatch):
    """A series of scheduled parts, a fake server folder and fake files."""
    monkeypatch.setenv("AUTOREEL_RELAY_HOST", "ubuntu@test")
    from autoreel.config import get_settings

    get_settings.cache_clear()
    settings = get_settings()
    save_account(
        Account("1784", "story.reels", "TOKEN", datetime.now(UTC), key="english", label="English")
    )
    vid = make_series_video(settings, "Sand Falling")
    posts = [o.post_id for o in schedule_clips(vid) if o.post_id]
    # all parts due within the hand-over window, a minute apart
    start = datetime.now(UTC) + timedelta(hours=1)
    with session_scope() as session:
        for i, pid in enumerate(posts):
            session.get(ScheduledPost, pid).scheduled_at = start + timedelta(minutes=i)

    def files_for(post_id, _settings):
        folder = tmp_path / "renders" / post_id
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "v.mp4").write_bytes(b"video" * 500)
        (folder / "c.jpg").write_bytes(b"jpeg")
        (folder / "s.mp4").write_bytes(b"story" * 100)
        return {"video": folder / "v.mp4", "cover": folder / "c.jpg", "story": folder / "s.mp4"}

    server_dir = tmp_path / "server"
    transport = LocalTransport(server_dir)
    instagram = ServerInstagram()
    messages = Messages()
    server = RelayServer(
        server_dir,
        client_factory=lambda account: instagram,
        url_provider=local_urls_for,
        telegram=messages,
        sleep=lambda s: None,
        poll_seconds=0,
    )
    push_config(settings, transport)
    return {
        "settings": settings,
        "posts": posts,
        "transport": transport,
        "server": server,
        "instagram": instagram,
        "messages": messages,
        "files_for": files_for,
        "start": start,
        "vid": vid,
    }


def _hand(cloud, **kw):
    return handover(cloud["settings"], cloud["transport"], files_for=cloud["files_for"], **kw)


def test_server_posts_in_order_and_laptop_syncs(cloud):
    posts = cloud["posts"]
    result = _hand(cloud)
    assert len(result.sent) == len(posts) and not result.errors
    assert posts_on_server() == set(posts)
    assert due_posts(now=datetime.now(UTC) + timedelta(days=1)) == []  # laptop leaves them
    assert "Cloud server: " in relay_status_line(cloud["settings"])

    # a second round sends nothing new
    assert _hand(cloud).sent == []

    server = cloud["server"]
    assert server.run_once() == []  # not due yet
    tried = server.run_once(now=cloud["start"] + timedelta(hours=1))
    assert len(tried) == len(posts)
    instagram = cloud["instagram"]
    assert len(instagram.comments) == len(posts) - 1
    assert instagram.comments[0][0] == "media-1"  # Part 2's comment goes on Part 1
    assert "Part 2 is out now!" in instagram.comments[0][1]
    assert any(m.startswith("Posted: Sand Falling") for m in cloud["messages"].sent)

    synced = sync_results(cloud["settings"], cloud["transport"])
    assert len(synced.published) == len(posts)
    with session_scope() as session:
        first = session.get(ScheduledPost, posts[0])
        assert first.status == PostStatus.PUBLISHED and first.media_id == "media-1"
        assert first.permalink.startswith("https://")
        assert session.query(StoryPost).filter_by(status="published").count() == len(posts)
        assert session.query(PostedComment).count() == len(posts) - 1
        assert session.query(SeriesComment).count() == len(posts) - 1
    assert posts_on_server() == set()


def test_later_part_waits_when_earlier_part_fails_on_server(cloud):
    _hand(cloud)
    server = cloud["server"]
    from autoreel.publish.instagram import InstagramError

    cloud["instagram"].fail = InstagramError("The video format is not supported")
    server.run_once(now=cloud["start"] + timedelta(hours=1))
    state = server.load_state()["jobs"]
    statuses = sorted(j["status"] for j in state.values())
    assert statuses.count("failed") == 1
    assert all(s in ("failed", "waiting") for s in statuses)
    assert any("to be posted first" in (j.get("message") or "") for j in state.values())
    assert any(m.startswith("Could not post") for m in cloud["messages"].sent)

    synced = sync_results(cloud["settings"], cloud["transport"])
    assert len(synced.failed) == 1
    with session_scope() as session:
        failed = session.get(ScheduledPost, cloud["posts"][0])
        assert failed.status == PostStatus.FAILED and "Cloud server" in failed.last_error


def test_changes_on_the_laptop_reach_the_server(cloud):
    posts = cloud["posts"]
    _hand(cloud)
    later = cloud["start"] + timedelta(days=1)
    with session_scope() as session:
        session.get(ScheduledPost, posts[-1]).scheduled_at = later
        session.get(ScheduledPost, posts[-2]).status = PostStatus.CANCELLED
    result = _hand(cloud)
    assert len(result.updated) == 1 and len(result.cancelled) == 1
    server = cloud["server"]
    server.run_once(now=cloud["start"] + timedelta(hours=2))
    jobs = server.load_state()["jobs"]
    with session_scope() as session:
        job_of = {r.post_id: r.job_id for r in session.query(RelayJob).all()}
    assert jobs[job_of[posts[-2]]]["status"] == "cancelled"
    assert jobs[job_of[posts[-1]]]["scheduled_at"].startswith(later.date().isoformat())


def test_not_due_soon_is_kept_on_the_laptop(cloud):
    far = datetime.now(UTC) + timedelta(days=30)
    with session_scope() as session:
        for pid in cloud["posts"]:
            session.get(ScheduledPost, pid).scheduled_at = far
    result = _hand(cloud)
    assert result.sent == []
    assert posts_on_server() == set()


def test_failed_upload_leaves_the_post_to_the_laptop(cloud):
    class Broken(LocalTransport):
        def put(self, local, remote):
            raise RelayError("connection lost")

    result = handover(
        cloud["settings"], Broken(cloud["transport"].root), files_for=cloud["files_for"]
    )
    assert result.errors and result.sent == []
    assert posts_on_server() == set()
    with session_scope() as session:
        assert (
            "Not sent to the cloud server"
            in session.get(ScheduledPost, cloud["posts"][0]).last_error
        )


def test_laptop_never_posts_a_post_the_server_owns(cloud):
    _hand(cloud)
    result = publish_post(cloud["posts"][0], FakeInstagram(), "1784", local_urls_for)
    assert result.status == "skipped" and "cloud server" in result.message
    with session_scope() as session:
        assert session.get(ScheduledPost, cloud["posts"][0]).status == PostStatus.SCHEDULED


def test_config_on_server_has_accounts_and_is_private(cloud):
    config = json.loads(cloud["transport"].get_text("config.json"))
    assert config["accounts"]["english"]["user_id"] == "1784"
    assert config["accounts"]["english"]["access_token"] == "TOKEN"
    assert config["paused"] is False


def test_server_pause_and_missing_account(cloud):
    _hand(cloud)
    server = cloud["server"]
    config_path = server.folder / "config.json"
    config = json.loads(config_path.read_text())
    config["paused"] = True
    config_path.write_text(json.dumps(config))
    assert server.run_once(now=cloud["start"] + timedelta(hours=1)) == []
    config["paused"] = False
    config["accounts"] = {}
    config_path.write_text(json.dumps(config))
    server.run_once(now=cloud["start"] + timedelta(hours=1))
    jobs = server.load_state()["jobs"].values()
    assert any("not set up on the server" in (j.get("message") or "") for j in jobs)


def test_local_transport_refuses_paths_outside_its_folder(tmp_path):
    transport = LocalTransport(tmp_path / "server")
    with pytest.raises(RelayError):
        transport.put_text("x", "../escape.txt")


def test_server_files_are_cleaned_up_after_posting(cloud):
    _hand(cloud)
    server = cloud["server"]
    server.run_once(now=cloud["start"] + timedelta(hours=1))
    assert any((server.folder / "files").iterdir())
    server.run_once(now=datetime.now(UTC) + timedelta(days=5))
    assert not any((server.folder / "files").iterdir())


def test_previous_part_on_laptop_blocks_handover(cloud):
    posts = cloud["posts"]
    with session_scope() as session:
        session.get(ScheduledPost, posts[0]).status = PostStatus.FAILED
        parts = {
            p.id: session.get(Clip, p.clip_id).part_number for p in session.query(ScheduledPost)
        }
    result = _hand(cloud)
    assert result.sent == []  # Part 1 failed here: the rest must wait for it
    assert any("previous part" in w for w in result.waiting)
    assert parts[posts[0]] == 1


def test_ssh_transport_builds_safe_commands(monkeypatch, tmp_path):
    import subprocess

    from autoreel.relay import transport as tr

    monkeypatch.setattr(tr.shutil, "which", lambda name: f"/usr/bin/{name}")
    calls = []

    class Done:
        returncode, stdout, stderr = 0, "ok", ""

    def fake_run(args, **kwargs):
        calls.append(args)
        return Done()

    monkeypatch.setattr(subprocess, "run", fake_run)
    ssh = tr.SshTransport("ubuntu@1.2.3.4", key=str(tmp_path / "k.key"))
    video = tmp_path / "part 1.mp4"
    video.write_bytes(b"x")
    ssh.put(video, "files/job1/video.mp4")
    flat = [" ".join(map(str, c)) for c in calls]
    assert any("BatchMode=yes" in c and "-i" in c for c in flat)
    assert any(
        c.startswith("/usr/bin/scp") and "ubuntu@1.2.3.4:autoreel-relay/files/job1/" in c
        for c in flat
    )
    assert any("mv -f autoreel-relay/files/job1/.video.mp4.part" in c for c in flat)
    ssh.put_text("{}", "config.json", private=True)
    assert "umask 077" in " ".join(map(str, calls[-1]))
    with pytest.raises(RelayError, match="No server"):
        tr.SshTransport("")


def test_pause_still_works_when_the_server_is_unreachable(cloud, monkeypatch):
    from autoreel.automation.autopilot import handle_command
    from autoreel.relay import transport as tr

    def unreachable(settings):
        raise RelayError("connection timed out")

    monkeypatch.setattr(tr, "transport_from_settings", unreachable)
    reply = handle_command("/pause", cloud["settings"])
    assert reply.startswith("Paused.") and "Could not reach the cloud server" in reply


def test_server_runs_one_round_from_the_command_line(tmp_path):
    from autoreel.relay.server import main

    assert main(["--dir", str(tmp_path / "relay"), "--once"]) == 0
    assert (tmp_path / "relay" / "results.json").exists()


def test_server_tries_once_more_when_instagram_cannot_process(cloud):
    _hand(cloud)
    server = cloud["server"]
    cloud["instagram"].statuses = ["ERROR"]
    server.run_once(now=cloud["start"] + timedelta(hours=1))
    jobs = server.load_state()["jobs"]
    first = min(jobs.values(), key=lambda j: j.get("part") or 0)
    assert first["status"] == "pending" and "try again" in first["message"]
    server.run_once(now=cloud["start"] + timedelta(hours=3))
    jobs = server.load_state()["jobs"]
    first = min(jobs.values(), key=lambda j: j.get("part") or 0)
    assert first["status"] == "failed"  # the second refusal needs a human look
