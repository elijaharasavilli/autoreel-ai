from sqlalchemy.orm import Session

from autoreel import models  # noqa: F401
from autoreel.database import Base, make_engine
from autoreel.models import Job, JobStatus, ProcessingMode, Video


def make_session() -> Session:
    engine = make_engine("sqlite://")  # in-memory database for tests
    Base.metadata.create_all(engine)
    return Session(engine)


def test_create_video_with_job():
    with make_session() as session:
        video = Video(original_filename="talk.mp4", stored_path="data/uploads/talk.mp4")
        video.jobs.append(Job(mode=ProcessingMode.HYBRID))
        session.add(video)
        session.commit()

        job = session.query(Job).one()
        assert len(video.id) == 32
        assert job.video_id == video.id
        assert job.status == JobStatus.PENDING
        assert job.mode == ProcessingMode.HYBRID
        assert job.progress == 0.0


def test_deleting_video_deletes_its_jobs():
    with make_session() as session:
        video = Video(original_filename="a.mp4", stored_path="a.mp4")
        video.jobs.append(Job(mode=ProcessingMode.SEQUENTIAL))
        session.add(video)
        session.commit()

        session.delete(video)
        session.commit()
        assert session.query(Job).count() == 0


def test_local_times_are_saved_correctly():
    from datetime import UTC, datetime, timedelta, timezone

    india = timezone(timedelta(hours=5, minutes=30))
    local = datetime(2026, 11, 28, 19, 0, tzinfo=india)
    with make_session() as session:
        video = Video(original_filename="a.mp4", stored_path="a.mp4", created_at=local)
        session.add(video)
        session.commit()
        session.expire_all()
        saved = session.get(Video, video.id).created_at
        assert saved == local  # the same moment in time
        assert saved.tzinfo is not None
        assert saved.astimezone(india).hour == 19
        assert saved.astimezone(UTC).hour == 13
