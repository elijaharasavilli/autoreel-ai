"""Database tables. Phase 1: videos and processing jobs."""

import enum
import uuid
from datetime import UTC, datetime

from sqlalchemy import JSON, DateTime, Enum, Float, ForeignKey, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from autoreel.database import Base


def new_id() -> str:
    return uuid.uuid4().hex


def utcnow() -> datetime:
    return datetime.now(UTC)


class ProcessingMode(enum.StrEnum):
    SEQUENTIAL = "sequential"  # Mode A: story order, Part 1, Part 2...
    HIGHLIGHTS = "highlights"  # Mode B: best standalone moments
    HYBRID = "hybrid"  # Mode C: both


class JobStatus(enum.StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


def _enum_values(enum_cls: type[enum.Enum]) -> list[str]:
    return [member.value for member in enum_cls]


class Video(Base):
    __tablename__ = "videos"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    original_filename: Mapped[str] = mapped_column(String(512))
    source_path: Mapped[str | None] = mapped_column(String(1024))  # where it came from
    stored_path: Mapped[str] = mapped_column(String(1024))  # file the app works on

    # Filled by FFprobe during ingest
    format_name: Mapped[str | None] = mapped_column(String(128))
    duration_seconds: Mapped[float | None]
    width: Mapped[int | None]  # display width (after rotation)
    height: Mapped[int | None]  # display height (after rotation)
    rotation: Mapped[int] = mapped_column(default=0)
    fps: Mapped[float | None]
    is_variable_frame_rate: Mapped[bool] = mapped_column(default=False)
    video_codec: Mapped[str | None] = mapped_column(String(64))
    audio_codec: Mapped[str | None] = mapped_column(String(64))
    audio_track_count: Mapped[int] = mapped_column(default=0)
    has_audio: Mapped[bool] = mapped_column(default=False)
    file_size_bytes: Mapped[int | None]
    validation_warnings: Mapped[list[str]] = mapped_column(JSON, default=list)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    jobs: Mapped[list["Job"]] = relationship(back_populates="video", cascade="all, delete-orphan")


class Job(Base):
    __tablename__ = "jobs"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    video_id: Mapped[str] = mapped_column(ForeignKey("videos.id", ondelete="CASCADE"))
    mode: Mapped[ProcessingMode] = mapped_column(
        Enum(ProcessingMode, values_callable=_enum_values, native_enum=False)
    )
    status: Mapped[JobStatus] = mapped_column(
        Enum(JobStatus, values_callable=_enum_values, native_enum=False),
        default=JobStatus.PENDING,
    )
    current_stage: Mapped[str | None] = mapped_column(String(64))
    progress: Mapped[float] = mapped_column(Float, default=0.0)  # 0.0 to 1.0
    error_message: Mapped[str | None] = mapped_column(Text)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )

    video: Mapped[Video] = relationship(back_populates="jobs")


class TranscriptRecord(Base):
    """Summary of a finished transcript. The full text lives in transcript.json."""

    __tablename__ = "transcripts"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    video_id: Mapped[str] = mapped_column(ForeignKey("videos.id", ondelete="CASCADE"), unique=True)
    language: Mapped[str] = mapped_column(String(16))
    language_probability: Mapped[float] = mapped_column(Float, default=0.0)
    model_name: Mapped[str] = mapped_column(String(128))
    json_path: Mapped[str] = mapped_column(String(1024))
    segment_count: Mapped[int] = mapped_column(default=0)
    sentence_count: Mapped[int] = mapped_column(default=0)
    word_count: Mapped[int] = mapped_column(default=0)
    processing_seconds: Mapped[float] = mapped_column(Float, default=0.0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
