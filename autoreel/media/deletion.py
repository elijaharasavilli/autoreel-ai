"""Delete videos you no longer need, by hand or automatically.

"files" removes the big files (full video, work files, clips) but keeps the
record, so analytics of posted Reels still count. "everything" also removes it
from the app. Reels already on Instagram are never touched.
"""

import shutil
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from autoreel.config import Settings, get_settings
from autoreel.database import session_scope
from autoreel.models import (
    Clip,
    ClipPlan,
    ClipStatus,
    PostStatus,
    ScheduledPost,
    Video,
    VideoOptions,
)


class DeleteError(Exception):
    pass


@dataclass
class DeleteResult:
    freed_bytes: int
    removed_record: bool


def _size(path: Path) -> int:
    if path.is_file():
        return path.stat().st_size
    if path.is_dir():
        return sum(f.stat().st_size for f in path.rglob("*") if f.is_file())
    return 0


def _inside(path: Path, folder: Path) -> bool:
    try:
        path.resolve().relative_to(folder.resolve())
        return True
    except ValueError:
        return False


def _remove(path: Path) -> int:
    freed = _size(path)
    if path.is_dir():
        shutil.rmtree(path, ignore_errors=True)
    elif path.is_file():
        path.unlink(missing_ok=True)
    return freed


def delete_video(
    video_id: str, everything: bool = False, settings: Settings | None = None
) -> DeleteResult:
    settings = settings or get_settings()
    with session_scope() as session:
        video = session.get(Video, video_id)
        if video is None:
            raise DeleteError(f"No video {video_id}")
        waiting = (
            session.query(ScheduledPost)
            .filter(
                ScheduledPost.video_id == video_id,
                ScheduledPost.status.in_([PostStatus.SCHEDULED, PostStatus.PUBLISHING]),
            )
            .count()
        )
        if waiting:
            raise DeleteError(
                f"{waiting} part(s) of this video are still waiting to be posted. "
                "Cancel them first (Publish page) or wait until they are posted."
            )
        stored = Path(video.stored_path)

    freed = 0
    # Only delete the full video if the app owns it (inside the data folder)
    if _inside(stored, settings.data_dir):
        freed += _remove(stored)
    freed += _remove(settings.work_dir / video_id)
    freed += _remove(settings.outputs_dir / video_id)

    with session_scope() as session:
        if everything:
            session.delete(session.get(Video, video_id))
        else:
            options = session.get(VideoOptions, video_id) or VideoOptions(video_id=video_id)
            options.source_deleted = True
            session.merge(options)
    return DeleteResult(freed, everything)


def finished_videos(settings: Settings | None = None, now: datetime | None = None) -> list[str]:
    """Videos whose every planned part was posted at least cleanup_source_after_days ago."""
    settings = settings or get_settings()
    if settings.cleanup_source_after_days < 0:
        return []
    now = now or datetime.now(UTC)
    cutoff = now - timedelta(days=settings.cleanup_source_after_days)
    done = []
    with session_scope() as session:
        for video in session.query(Video).all():
            options = session.get(VideoOptions, video.id)
            if options and options.source_deleted:
                continue
            plan = (
                session.query(ClipPlan)
                .filter_by(video_id=video.id)
                .order_by(ClipPlan.created_at.desc())
                .first()
            )
            if plan is None:
                continue
            clip_ids = [c.id for c in plan.clips if c.status != ClipStatus.REJECTED]
            if not clip_ids:
                continue
            posts = session.query(ScheduledPost).filter(ScheduledPost.clip_id.in_(clip_ids)).all()
            published = {p.clip_id: p for p in posts if p.status == PostStatus.PUBLISHED}
            if set(published) != set(clip_ids):
                continue  # some parts not posted yet
            last = max(p.published_at for p in published.values())
            if last.replace(tzinfo=last.tzinfo or UTC) <= cutoff:
                done.append(video.id)
    return done


def cleanup_finished_videos(settings: Settings | None = None) -> list[tuple[str, int]]:
    """Delete the files of finished videos (keeps their records and analytics)."""
    results = []
    for video_id in finished_videos(settings):
        try:
            results.append((video_id, delete_video(video_id, settings=settings).freed_bytes))
        except DeleteError:
            continue
    return results


__all__ = ["Clip", "DeleteError", "cleanup_finished_videos", "delete_video", "finished_videos"]
