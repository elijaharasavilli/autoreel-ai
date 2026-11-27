"""Publish due posts: the background worker runs this every minute."""

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from autoreel.captions.service import final_caption, get_post
from autoreel.config import Settings, get_settings
from autoreel.database import session_scope
from autoreel.models import PostStatus, ScheduledPost
from autoreel.publish.instagram import InstagramError
from autoreel.publish.tunnel import public_url_for

log = logging.getLogger(__name__)

MAX_ATTEMPTS = 3
RETRY_DELAY = timedelta(minutes=15)
POLL_SECONDS = 30
MAX_WAIT_SECONDS = 15 * 60
STALE_AFTER = timedelta(minutes=30)


@dataclass
class PublishResult:
    post_id: str
    title: str
    status: str  # published, retry, failed, dry-run
    message: str = ""
    permalink: str | None = None


def _update(post_id: str, **fields) -> None:
    with session_scope() as session:
        post = session.get(ScheduledPost, post_id)
        for name, value in fields.items():
            setattr(post, name, value)


def _wait_until_ready(client, container_id: str, sleep, poll_seconds, max_wait) -> None:
    waited = 0.0
    while True:
        code, detail = client.container_status(container_id)
        if code in ("FINISHED", "PUBLISHED"):
            return
        if code in ("ERROR", "EXPIRED"):
            raise InstagramError(f"Instagram could not process the video ({code}: {detail})")
        if waited >= max_wait:
            raise InstagramError("Instagram is still processing the video.", transient=True)
        sleep(poll_seconds)
        waited += poll_seconds


def publish_post(
    post_id: str,
    client,
    ig_id: str,
    url_provider: Callable = public_url_for,
    settings: Settings | None = None,
    sleep=time.sleep,
    poll_seconds: float = POLL_SECONDS,
    max_wait: float = MAX_WAIT_SECONDS,
) -> PublishResult:
    settings = settings or get_settings()
    with session_scope() as session:
        # Claim the post in one step: if another worker already took it, do nothing.
        claimed = (
            session.query(ScheduledPost)
            .filter_by(id=post_id, status=PostStatus.SCHEDULED)
            .update(
                {
                    ScheduledPost.status: PostStatus.PUBLISHING,
                    ScheduledPost.attempts: ScheduledPost.attempts + 1,
                },
                synchronize_session=False,
            )
        )
        post = session.get(ScheduledPost, post_id)
        title = post.title if post else ""
        if not claimed:
            return PublishResult(post_id, title, "skipped", "already being handled")
        session.refresh(post)
        clip_id, path, attempts = post.clip_id, Path(post.video_path), post.attempts - 1

    try:
        if not path.exists():
            raise InstagramError(f"Video file is missing: {path}")
        meta = get_post(clip_id)
        if meta is None or not meta.caption.strip():
            raise InstagramError("This clip has no caption text. Write one before posting.")
        caption = final_caption(meta)
        used, total = client.publishing_limit(ig_id)
        if used >= total:
            raise InstagramError(f"Daily Instagram limit reached ({used}/{total}).", transient=True)

        provider_kwargs = (
            {"cloudflared": settings.cloudflared_path} if url_provider is public_url_for else {}
        )
        with url_provider(path, **provider_kwargs) as video_url:
            container_id = client.create_reel(
                ig_id, video_url, caption, settings.publish_share_to_feed
            )
            _update(post_id, container_id=container_id, caption=caption)
            _wait_until_ready(client, container_id, sleep, poll_seconds, max_wait)
        media_id = client.publish(ig_id, container_id)
        try:
            permalink = client.media_info(media_id).get("permalink")
        except InstagramError:
            permalink = None
        _update(
            post_id,
            status=PostStatus.PUBLISHED,
            media_id=media_id,
            permalink=permalink,
            published_at=datetime.now(UTC),
            last_error=None,
        )
        return PublishResult(post_id, title, "published", "Posted!", permalink)
    except Exception as exc:  # decide: try again later, or give up
        transient = getattr(exc, "transient", False) or not isinstance(exc, InstagramError)
        message = str(exc)[:1000]
        if transient and attempts + 1 < MAX_ATTEMPTS:
            _update(
                post_id,
                status=PostStatus.SCHEDULED,
                scheduled_at=datetime.now(UTC) + RETRY_DELAY * (attempts + 1),
                last_error=message,
            )
            return PublishResult(post_id, title, "retry", message)
        _update(post_id, status=PostStatus.FAILED, last_error=message)
        return PublishResult(post_id, title, "failed", message)


def due_posts(now: datetime | None = None) -> list[str]:
    now = now or datetime.now(UTC)
    with session_scope() as session:
        return [
            p.id
            for p in session.query(ScheduledPost)
            .filter(ScheduledPost.status == PostStatus.SCHEDULED, ScheduledPost.scheduled_at <= now)
            .order_by(ScheduledPost.scheduled_at)
            .all()
        ]


def recover_stale(now: datetime | None = None) -> int:
    """Posts stuck in 'publishing' (laptop closed mid-way) go back to the queue."""
    now = now or datetime.now(UTC)
    count = 0
    with session_scope() as session:
        for post in session.query(ScheduledPost).filter_by(status=PostStatus.PUBLISHING).all():
            created = (
                post.scheduled_at
                if post.scheduled_at.tzinfo
                else post.scheduled_at.replace(tzinfo=UTC)
            )
            if now - created > STALE_AFTER:
                post.status = PostStatus.SCHEDULED
                post.scheduled_at = now
                post.last_error = "Interrupted earlier; trying again."
                count += 1
    return count


def run_due(
    client, ig_id: str, url_provider: Callable = public_url_for, **kwargs
) -> list[PublishResult]:
    """Publish every post whose time has come, one at a time."""
    recover_stale()
    return [publish_post(pid, client, ig_id, url_provider, **kwargs) for pid in due_posts()]


def dry_run_report(now: datetime | None = None) -> list[PublishResult]:
    """Check due posts without contacting Instagram or changing anything."""
    results = []
    with session_scope() as session:
        posts = (
            session.query(ScheduledPost)
            .filter(
                ScheduledPost.status == PostStatus.SCHEDULED,
                ScheduledPost.scheduled_at <= (now or datetime.now(UTC)),
            )
            .all()
        )
        session.expunge_all()
    for post in posts:
        problems = []
        if not Path(post.video_path).exists():
            problems.append("video file missing")
        meta = get_post(post.clip_id)
        if meta is None:
            problems.append("no caption")
        elif len(final_caption(meta)) > 2200:
            problems.append("caption too long")
        status = "failed" if problems else "dry-run"
        results.append(
            PublishResult(post.id, post.title, status, "; ".join(problems) or "would be posted now")
        )
    return results
