"""Put posts back in the queue: one you deleted on Instagram, failed ones, or a whole channel."""

from datetime import UTC, datetime
from pathlib import Path

from autoreel.database import session_scope
from autoreel.models import PostStatus, ScheduledPost
from autoreel.publish.instagram import InstagramError


def _clear_post(post: ScheduledPost) -> None:
    """Forget where it was posted, so it is rendered and posted again."""
    post.media_id = None
    post.permalink = None
    post.published_at = None
    post.container_id = None
    post.video_path = ""  # render again with the current settings


def repost(post_id: str) -> None:
    """Put a published post back in the queue (e.g. you deleted it on Instagram)."""
    with session_scope() as session:
        post = session.get(ScheduledPost, post_id)
        if post is None:
            raise InstagramError(f"No post {post_id}")
        _clear_post(post)
        post.status = PostStatus.SCHEDULED
        post.scheduled_at = datetime.now(UTC)
        post.attempts = 0
        post.last_error = None


def retry_failed(now: datetime | None = None) -> list[str]:
    """Put every failed post back in the queue, due now, with a fresh count of tries.

    Parts still go out in order, so a series that was stuck behind a failed part moves again.
    """
    now = now or datetime.now(UTC)
    titles = []
    with session_scope() as session:
        for post in session.query(ScheduledPost).filter_by(status=PostStatus.FAILED).all():
            post.status = PostStatus.SCHEDULED
            post.scheduled_at = now
            post.attempts = 0
            post.last_error = "Trying again after it failed earlier."
            titles.append(post.title)
    return sorted(titles)


def restart_channel(account_key: str, now: datetime | None = None):
    """Post a whole channel again from Part 1 (you deleted its Reels on Instagram).

    Every part of every video on this channel goes back in the queue, in story order,
    at the channel's usual times from now on. Other channels are not touched.
    Returns (new times [(title, when)], titles whose original video file is gone).
    """
    from autoreel.models import Video
    from autoreel.publish.account import account_key_for_video
    from autoreel.publish.scheduler import rearrange_waiting

    now = now or datetime.now(UTC)
    missing: list[str] = []
    with session_scope() as session:
        posts = (
            session.query(ScheduledPost)
            .filter(
                ScheduledPost.status.in_(
                    [PostStatus.PUBLISHED, PostStatus.SCHEDULED, PostStatus.FAILED]
                )
            )
            .all()
        )
        for post in posts:
            if account_key_for_video(post.video_id) != account_key:
                continue
            video = session.get(Video, post.video_id)
            if post.status == PostStatus.PUBLISHED:
                if video is None or not Path(video.stored_path).exists():
                    missing.append(post.title)  # cannot be made again: leave it as posted
                    continue
                _clear_post(post)
            post.status = PostStatus.SCHEDULED
            post.attempts = 0
            post.last_error = "Channel restarted from Part 1."
    times = rearrange_waiting(start_at=now, only_account=account_key)
    return times, sorted(missing)
