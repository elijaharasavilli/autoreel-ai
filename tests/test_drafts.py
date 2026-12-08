from datetime import UTC, datetime, timedelta

import pytest

from autoreel.database import session_scope
from autoreel.models import PostedComment, PostStatus, ScheduledPost, StoryPost
from autoreel.publish.instagram import InstagramError
from autoreel.publish.publisher import run_due, waiting_for_part
from autoreel.publish.tunnel import local_urls_for
from tests.test_series import CommentingInstagram, _make_due, series_posts  # noqa: F401


class DeletingInstagram(CommentingInstagram):
    def __init__(self, refuse=False):
        super().__init__()
        self.deleted = []
        self.refuse = refuse

    def delete(self, object_id):
        if self.refuse:
            raise InstagramError("(#10) Application does not have permission for this action")
        self.deleted.append(object_id)


@pytest.fixture
def live(series_posts):  # noqa: F811
    _, post_ids = series_posts
    fake = DeletingInstagram()
    _make_due(post_ids[:2])
    results = run_due(fake, "ig1", local_urls_for, sleep=lambda s: None)
    assert [r.status for r in results] == ["published", "published"]
    return post_ids, fake


def test_take_down_keeps_a_draft_and_removes_story_and_comment(live):
    from autoreel.publish.drafts import take_down

    post_ids, fake = live
    with session_scope() as session:
        part2 = session.get(ScheduledPost, post_ids[1])
        reel = part2.media_id
        stories = [s.media_id for s in session.query(StoryPost).filter_by(post_id=post_ids[1])]
        assert session.query(PostedComment).filter_by(post_id=post_ids[1]).count() == 1
    outcome = take_down(fake, post_ids[1])
    assert fake.deleted[0] == reel
    assert "c1" in fake.deleted and all(s in fake.deleted for s in stories if s)
    assert outcome.title.endswith("Part 2")
    with session_scope() as session:
        part2 = session.get(ScheduledPost, post_ids[1])
        assert part2.status == PostStatus.DRAFT and part2.media_id is None
        assert session.query(PostedComment).filter_by(post_id=post_ids[1]).count() == 0


def test_later_parts_wait_for_a_draft_until_posted_or_dropped(live):
    from autoreel.publish.drafts import drop_draft, post_draft, take_down

    post_ids, fake = live
    if len(post_ids) < 3:
        pytest.skip("needs three parts")
    take_down(fake, post_ids[1])
    assert "Part 2" in (waiting_for_part(post_ids[2]) or "")
    post_draft(post_ids[1])
    with session_scope() as session:
        assert session.get(ScheduledPost, post_ids[1]).status == PostStatus.SCHEDULED
    with session_scope() as session:
        session.get(ScheduledPost, post_ids[1]).status = PostStatus.DRAFT
    drop_draft(post_ids[1])
    assert waiting_for_part(post_ids[2]) is None


def test_failed_delete_changes_nothing(live):
    from autoreel.publish.drafts import take_down

    post_ids, _ = live
    with pytest.raises(InstagramError):
        take_down(DeletingInstagram(refuse=True), post_ids[1])
    with session_scope() as session:
        assert session.get(ScheduledPost, post_ids[1]).status == PostStatus.PUBLISHED


def test_telegram_delete_needs_confirm_and_reposts(live, app_env, monkeypatch):
    from autoreel.automation.autopilot import handle_command
    from autoreel.automation.state import update_state
    from autoreel.publish import account

    post_ids, fake = live
    monkeypatch.setattr(account, "get_client", lambda settings=None, **kw: (fake, None))

    assert "Nothing to confirm" in handle_command("/confirm", app_env)
    ask = handle_command("/delete sand 2", app_env)
    assert "Part 2" in ask and "/confirm" in ask
    assert handle_command("/cancel", app_env) == "OK, nothing deleted."
    assert "Nothing to confirm" in handle_command("/confirm", app_env)

    handle_command("/delete last", app_env)
    done = handle_command("/confirm", app_env)
    assert "saved as a draft" in done
    assert "Part 2" in handle_command("/drafts", app_env)
    assert "goes back on Instagram" in handle_command("/postdraft", app_env)
    with session_scope() as session:
        assert session.get(ScheduledPost, post_ids[1]).status == PostStatus.SCHEDULED

    handle_command("/delete sand 1", app_env)
    update_state(
        app_env,
        pending_delete={
            "post_id": post_ids[0],
            "expires": (datetime.now(UTC) - timedelta(seconds=1)).isoformat(),
        },
    )
    assert "Too late" in handle_command("/confirm", app_env)
    assert "No posted Reel matches" in handle_command("/delete xyz 9", app_env)


def test_missing_permission_is_explained(live, app_env, monkeypatch):
    from autoreel.automation.autopilot import handle_command
    from autoreel.publish import account

    monkeypatch.setattr(
        account, "get_client", lambda settings=None, **kw: (DeletingInstagram(refuse=True), None)
    )
    handle_command("/delete last", app_env)
    assert "doesn't have the permission" in handle_command("/confirm", app_env)
