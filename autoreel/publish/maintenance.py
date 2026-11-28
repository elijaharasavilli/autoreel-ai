"""Background housekeeping:

- render scheduled parts shortly before they are posted (saves disk space)
- delete posted clip files a few days after posting (the full video is kept)
"""

import logging
import shutil
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from autoreel.config import Settings, get_settings
from autoreel.database import session_scope
from autoreel.media.tools import MediaError
from autoreel.models import FileCleanup, PostStatus, ScheduledPost
from autoreel.publish.scheduler import as_utc

log = logging.getLogger(__name__)


def render_upcoming(settings: Settings | None = None, now: datetime | None = None) -> list[str]:
    """Render parts that will be posted within render_ahead_hours. Returns rendered titles."""
    from autoreel.render.service import render_clip_now

    settings = settings or get_settings()
    now = now or datetime.now(UTC)
    limit = now + timedelta(hours=settings.render_ahead_hours)
    with session_scope() as session:
        upcoming = [
            (p.id, p.clip_id, p.title, p.video_path)
            for p in session.query(ScheduledPost)
            .filter(ScheduledPost.status == PostStatus.SCHEDULED)
            .order_by(ScheduledPost.scheduled_at)
            .all()
            if as_utc(p.scheduled_at) <= limit
        ]
    done = []
    for post_id, clip_id, title, video_path in upcoming:
        if video_path and Path(video_path).is_file():
            continue
        try:
            path = render_clip_now(clip_id, settings)
        except (MediaError, OSError) as exc:
            log.warning("Could not render %s ahead of time: %s", title, exc)
            continue
        with session_scope() as session:
            session.get(ScheduledPost, post_id).video_path = str(path)
        done.append(title)
    return done


@dataclass
class CleanupResult:
    posts: int
    freed_bytes: int


def _files_for(post: ScheduledPost, settings: Settings) -> list[Path]:
    files = []
    if post.video_path:
        video = Path(post.video_path)
        files += [video, video.with_suffix(".jpg"), video.with_name(video.stem + ".story.mp4")]
    return files


def cleanup_posted(settings: Settings | None = None, now: datetime | None = None) -> CleanupResult:
    """Delete clip files of posts published at least cleanup_after_days ago."""
    settings = settings or get_settings()
    if settings.cleanup_after_days < 0:
        return CleanupResult(0, 0)
    now = now or datetime.now(UTC)
    cutoff = now - timedelta(days=settings.cleanup_after_days)
    with session_scope() as session:
        cleaned = {c.post_id for c in session.query(FileCleanup).all()}
        posts = [
            p
            for p in session.query(ScheduledPost).filter_by(status=PostStatus.PUBLISHED).all()
            if p.id not in cleaned and p.published_at and as_utc(p.published_at) <= cutoff
        ]
        session.expunge_all()

    total_posts, total_bytes = 0, 0
    for post in posts:
        freed = 0
        for path in _files_for(post, settings):
            if path.is_file():
                freed += path.stat().st_size
                path.unlink(missing_ok=True)
        work = settings.work_dir / post.video_id / "render" / post.clip_id
        if work.is_dir():
            shutil.rmtree(work, ignore_errors=True)
        with session_scope() as session:
            session.add(FileCleanup(post_id=post.id, freed_bytes=freed))
        total_posts += 1
        total_bytes += freed
    return CleanupResult(total_posts, total_bytes)
