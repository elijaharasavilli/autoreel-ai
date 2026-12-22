"""Small helpers split out of bigger functions: they keep the old behaviour."""

from autoreel.publish import worker
from autoreel.publish.tunnel import byte_range


def test_byte_range_reads_every_kind_of_range_header():
    assert byte_range("", 100) is None
    assert byte_range("bytes=-", 100) is None
    assert byte_range("bytes=10-19", 100) == (10, 19)
    assert byte_range("bytes=90-", 100) == (90, 99)
    assert byte_range("bytes=-30", 100) == (70, 99)  # the last 30 bytes
    assert byte_range("bytes=-300", 100) == (0, 99)
    assert byte_range("bytes=50-500", 100) == (50, 99)  # never past the end


class _Account:
    def __init__(self, name, is_youtube):
        self.name, self.is_youtube = name, is_youtube


def test_worker_sends_each_account_to_its_own_platform(monkeypatch):
    seen = []
    accounts = [_Account("en", False), _Account("yt", True)]
    monkeypatch.setattr(worker, "list_accounts", lambda: accounts)
    monkeypatch.setattr(worker, "_post_instagram", lambda a, p: seen.append(("ig", a.name)))
    monkeypatch.setattr(worker, "_post_youtube", lambda a, p: seen.append(("yt", a.name)))
    worker.worker_loop(once=True, printer=lambda *a: None)
    assert seen == [("ig", "en"), ("yt", "yt")]


def test_worker_waits_politely_when_nothing_is_connected(monkeypatch):
    printed = []
    monkeypatch.setattr(worker, "list_accounts", lambda: [])
    worker.worker_loop(once=True, printer=printed.append)
    assert printed[-1] == "[WAIT] Instagram is not connected. Run: ig-connect"
