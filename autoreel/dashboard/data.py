"""Database helpers used by the dashboard (kept separate so they are easy to test)."""

from dataclasses import dataclass

from autoreel.database import session_scope
from autoreel.models import Clip, ClipStatus, Job, Render, Video


@dataclass
class VideoRow:
    id: str
    filename: str
    duration: float
    width: int | None
    height: int | None
    created: str
    mode: str | None
    stage: str | None
    status: str | None
    progress: float
    error: str | None


def list_videos() -> list[VideoRow]:
    rows = []
    with session_scope() as session:
        for video in session.query(Video).order_by(Video.created_at.desc()).all():
            job = (
                session.query(Job)
                .filter_by(video_id=video.id)
                .order_by(Job.created_at.desc())
                .first()
            )
            rows.append(
                VideoRow(
                    id=video.id,
                    filename=video.original_filename,
                    duration=video.duration_seconds or 0.0,
                    width=video.width,
                    height=video.height,
                    created=video.created_at.strftime("%d %b %Y %H:%M"),
                    mode=job.mode.value if job else None,
                    stage=job.current_stage if job else None,
                    status=job.status.value if job else None,
                    progress=job.progress if job else 0.0,
                    error=job.error_message if job else None,
                )
            )
    return rows


def set_clip_status(clip_id: str, status: ClipStatus) -> None:
    with session_scope() as session:
        clip = session.get(Clip, clip_id)
        if clip:
            clip.status = status


def set_all_clip_status(clip_ids: list[str], status: ClipStatus) -> None:
    with session_scope() as session:
        for clip in session.query(Clip).filter(Clip.id.in_(clip_ids)).all():
            clip.status = status


def update_clip_text(clip_id: str, title: str, hook: str) -> None:
    """Your edits win over the AI's text. Changing the hook triggers a re-render."""
    with session_scope() as session:
        clip = session.get(Clip, clip_id)
        if clip:
            clip.title = title.strip()[:200]
            clip.hook = hook.strip()


def latest_renders(video_id: str) -> dict[str, Render]:
    """Newest successful render for every clip of a video."""
    found: dict[str, Render] = {}
    with session_scope() as session:
        renders = (
            session.query(Render)
            .filter_by(video_id=video_id, status="done")
            .order_by(Render.created_at.desc())
            .all()
        )
        for render in renders:
            found.setdefault(render.clip_id, render)
        session.expunge_all()
    return found


def stats() -> dict[str, int]:
    with session_scope() as session:
        return {
            "videos": session.query(Video).count(),
            "clips": session.query(Clip).count(),
            "approved": session.query(Clip).filter_by(status=ClipStatus.APPROVED).count(),
            "rendered": session.query(Render).filter_by(status="done").count(),
        }
