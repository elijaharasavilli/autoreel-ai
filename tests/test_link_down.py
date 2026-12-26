"""Cloudflare is slow or down: wait longer, then send the file straight to Instagram."""

import io
import json
from contextlib import contextmanager
from datetime import timedelta

import pytest

from autoreel.publish import tunnel
from autoreel.publish.instagram import InstagramClient, InstagramError
from autoreel.publish.publisher import publish_post
from autoreel.publish.tunnel import TunnelError, wait_until_reachable
from tests.test_publish import FakeInstagram, _one_post, ready_video  # noqa: F401
from tests.test_relay import ServerInstagram, _hand, cloud  # noqa: F401


@contextmanager
def broken_link(files, **_kw):
    raise TunnelError("The public link did not work in time (not in public DNS yet).")
    yield


class DirectMixin:
    can_upload_files = True
    direct_fail = None

    def create_upload(
        self, ig_id, media_type, caption=None, share_to_feed=None, thumb_offset_ms=None
    ):
        self.made = [*getattr(self, "made", []), (media_type, caption, thumb_offset_ms)]
        return f"direct-{media_type}"

    def upload_file(self, container_id, path):
        if self.direct_fail:
            raise self.direct_fail
        self.sent = [*getattr(self, "sent", []), (container_id, path.stat().st_size)]


class DirectInstagram(DirectMixin, FakeInstagram):
    pass


class DirectServerInstagram(DirectMixin, ServerInstagram):
    pass


class Clock:
    def __init__(self, monkeypatch):
        self.now = 0.0
        monkeypatch.setattr(tunnel.time, "monotonic", lambda: self.now)
        monkeypatch.setattr(tunnel.time, "sleep", self.sleep)

    def sleep(self, seconds):
        self.now += seconds


def test_a_name_that_needs_eight_minutes_still_works(monkeypatch):
    clock = Clock(monkeypatch)

    def check(url):
        if clock.now < 8 * 60:
            raise OSError("the new link is not in public DNS yet")
        return 5

    wait_until_reachable("https://x.trycloudflare.com/f.mp4", 5, check=check)
    assert 480 <= clock.now < 500


def test_no_waiting_when_the_tunnel_program_stopped(monkeypatch):
    clock = Clock(monkeypatch)

    def check(url):
        raise OSError("no")

    with pytest.raises(TunnelError, match="stopped by itself"):
        wait_until_reachable("https://x", 5, check=check, alive=lambda: False)
    assert clock.now < 5


def test_second_dns_service_is_asked_when_the_first_has_no_answer(monkeypatch):
    def urlopen(request, timeout):
        first = "1.1.1.1" in request.full_url
        answer = {"Status": 3} if first else {"Answer": [{"type": 1, "data": "104.16.1.9"}]}
        return io.BytesIO(json.dumps(answer).encode())

    monkeypatch.setattr(tunnel.urllib.request, "urlopen", urlopen)
    assert tunnel.fresh_addresses("x.trycloudflare.com") == ["104.16.1.9"]


def test_laptop_sends_the_file_directly(ready_video):  # noqa: F811
    fake = DirectInstagram()
    post_id = _one_post(ready_video)
    result = publish_post(post_id, fake, "ig1", broken_link, sleep=lambda s: None)
    assert result.status == "published"
    assert "sent directly" in result.note
    assert fake.made[0][0] == "REELS" and "Follow for more!" in fake.made[0][1]
    assert fake.sent[0] == ("direct-REELS", len(b"fake video bytes " * 1000))
    assert fake.published[0] == "direct-REELS"


def test_link_error_is_tried_again_when_direct_fails_too(ready_video):  # noqa: F811
    fake = DirectInstagram()
    fake.direct_fail = InstagramError("not allowed")  # a final error by itself
    post_id = _one_post(ready_video)
    result = publish_post(post_id, fake, "ig1", broken_link, sleep=lambda s: None)
    assert result.status == "retry"
    assert "public link" in result.message and "not allowed" in result.message
    assert fake.published == []


def test_instagram_login_keeps_the_old_way(ready_video):  # noqa: F811
    fake = DirectInstagram()
    fake.can_upload_files = False
    post_id = _one_post(ready_video)
    result = publish_post(post_id, fake, "ig1", broken_link, sleep=lambda s: None)
    assert result.status == "retry" and not hasattr(fake, "made")
    assert InstagramClient("t").can_upload_files
    assert not InstagramClient("t", host="graph.instagram.com").can_upload_files


def test_cloud_server_sends_the_file_directly(cloud):  # noqa: F811
    server = cloud["server"]
    fake = DirectServerInstagram()
    server.client_factory = lambda account: fake
    server.url_provider = broken_link
    _hand(cloud)
    server.run_once(now=cloud["start"] + timedelta(hours=1))
    jobs = server.load_state()["jobs"].values()
    assert all(job["status"] == "published" for job in jobs)
    assert [m[0] for m in fake.made[:2]] == ["REELS", "STORIES"]
    assert any("sent directly" in m for m in cloud["messages"].sent)


def test_upload_request_is_what_meta_asks_for(monkeypatch, tmp_path):
    video = tmp_path / "v.mp4"
    video.write_bytes(b"12345")
    seen = {}

    def urlopen(request, timeout):
        seen.update(url=request.full_url, body=request.data.read(), headers=request.headers)
        return io.BytesIO(b'{"success": true}')

    monkeypatch.setattr("autoreel.publish.instagram.urllib.request.urlopen", urlopen)
    InstagramClient("TOKEN").upload_file("77", video)
    assert seen["url"] == "https://rupload.facebook.com/ig-api-upload/v25.0/77"
    assert seen["body"] == b"12345"
    assert seen["headers"]["Authorization"] == "OAuth TOKEN"
    assert seen["headers"]["Offset"] == "0" and seen["headers"]["File_size"] == "5"
    monkeypatch.setattr(
        "autoreel.publish.instagram.urllib.request.urlopen",
        lambda request, timeout: io.BytesIO(b'{"success": false}'),
    )
    with pytest.raises(InstagramError, match="did not take"):
        InstagramClient("TOKEN").upload_file("77", video)
