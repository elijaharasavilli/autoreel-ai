"""Small helpers to update the processing job of a video."""

from autoreel.database import session_scope
from autoreel.models import Job, JobStatus

_FINISHED = (JobStatus.COMPLETED, JobStatus.CANCELLED)


def update_active_job(video_id: str, **fields) -> None:
    """Update the newest unfinished job of a video. Does nothing if there is none."""
    with session_scope() as session:
        job = (
            session.query(Job)
            .filter(Job.video_id == video_id, Job.status.not_in(_FINISHED))
            .order_by(Job.created_at.desc())
            .first()
        )
        if job is None:
            return
        for name, value in fields.items():
            setattr(job, name, value)
