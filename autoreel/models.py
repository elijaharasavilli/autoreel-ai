"""Database tables. Phase 1: videos and processing jobs."""

import enum
import uuid
from datetime import UTC, datetime

from sqlalchemy import JSON, DateTime, Enum, Float, ForeignKey, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.types import TypeDecorator

from autoreel.database import Base


class UTCDateTime(TypeDecorator):
    """Always store times as UTC and always read them back with a timezone.

    SQLite has no timezone support: without this, an India time (UTC+5:30)
    would be saved as if it were UTC and come back 5.5 hours wrong.
    """

    impl = DateTime
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        if value.tzinfo is None:
            value = value.replace(tzinfo=UTC)  # our code always means UTC
        return value.astimezone(UTC).replace(tzinfo=None)

    def process_result_value(self, value, dialect):
        if value is None:
            return None
        return value.replace(tzinfo=UTC)


def new_id() -> str:
    return uuid.uuid4().hex


def utcnow() -> datetime:
    return datetime.now(UTC)


class ProcessingMode(enum.StrEnum):
    SEQUENTIAL = "sequential"  # Mode A: story order, Part 1, Part 2...
    HIGHLIGHTS = "highlights"  # Mode B: best standalone moments
    HYBRID = "hybrid"  # Mode C: both


class ClipStatus(enum.StrEnum):
    PROPOSED = "proposed"  # planned by the AI, waiting for you
    APPROVED = "approved"
    REJECTED = "rejected"


class PostStatus(enum.StrEnum):
    SCHEDULED = "scheduled"
    PUBLISHING = "publishing"
    PUBLISHED = "published"
    FAILED = "failed"
    CANCELLED = "cancelled"
    DRAFT = "draft"  # taken off Instagram, kept here to edit and post again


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

    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)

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

    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow, onupdate=utcnow)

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
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)


class ClipPlan(Base):
    """One run of the clip planner for a video. Newest plan is the active one."""

    __tablename__ = "clip_plans"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    video_id: Mapped[str] = mapped_column(ForeignKey("videos.id", ondelete="CASCADE"))
    mode: Mapped[ProcessingMode] = mapped_column(
        Enum(ProcessingMode, values_callable=_enum_values, native_enum=False)
    )
    rules: Mapped[dict] = mapped_column(JSON, default=dict)
    embedder: Mapped[str] = mapped_column(String(128))
    llm_model: Mapped[str | None] = mapped_column(String(128))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)

    clips: Mapped[list["Clip"]] = relationship(
        back_populates="plan", cascade="all, delete-orphan", order_by="Clip.start"
    )


class Clip(Base):
    __tablename__ = "clips"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    plan_id: Mapped[str] = mapped_column(ForeignKey("clip_plans.id", ondelete="CASCADE"))
    video_id: Mapped[str] = mapped_column(ForeignKey("videos.id", ondelete="CASCADE"))
    kind: Mapped[str] = mapped_column(String(16))  # "sequential" or "highlight"
    part_number: Mapped[int | None]  # Part 1, Part 2... for sequential clips
    rank: Mapped[int | None]  # 1 = best highlight
    start: Mapped[float]
    end: Mapped[float]
    duration: Mapped[float]
    title: Mapped[str] = mapped_column(String(200), default="")
    hook: Mapped[str] = mapped_column(Text, default="")
    topic: Mapped[str] = mapped_column(String(100), default="")
    summary: Mapped[str] = mapped_column(Text, default="")
    transcript_text: Mapped[str] = mapped_column(Text, default="")
    engagement_score: Mapped[float] = mapped_column(Float, default=0.0)
    confidence: Mapped[float] = mapped_column(Float, default=0.0)
    explanation: Mapped[list[str]] = mapped_column(JSON, default=list)
    quality_flags: Mapped[list[str]] = mapped_column(JSON, default=list)
    overlaps: Mapped[list[str]] = mapped_column(JSON, default=list)  # ids of clips sharing time
    status: Mapped[ClipStatus] = mapped_column(
        Enum(ClipStatus, values_callable=_enum_values, native_enum=False),
        default=ClipStatus.PROPOSED,
    )
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)

    plan: Mapped[ClipPlan] = relationship(back_populates="clips")


class Render(Base):
    """A finished (or failed) vertical video file for one clip."""

    __tablename__ = "renders"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    clip_id: Mapped[str] = mapped_column(ForeignKey("clips.id", ondelete="CASCADE"))
    video_id: Mapped[str] = mapped_column(ForeignKey("videos.id", ondelete="CASCADE"))
    output_path: Mapped[str] = mapped_column(String(1024))
    settings_hash: Mapped[str] = mapped_column(String(16))
    settings: Mapped[dict] = mapped_column(JSON, default=dict)
    status: Mapped[str] = mapped_column(String(16))  # "done" or "failed"
    width: Mapped[int | None]
    height: Mapped[int | None]
    duration: Mapped[float | None]
    file_size_bytes: Mapped[int | None]
    checks: Mapped[list[str]] = mapped_column(JSON, default=list)
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)


class PostMetadata(Base):
    """Instagram text for one clip: caption, hashtags and more. You can edit it."""

    __tablename__ = "post_metadata"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    clip_id: Mapped[str] = mapped_column(ForeignKey("clips.id", ondelete="CASCADE"), unique=True)
    caption: Mapped[str] = mapped_column(Text, default="")
    hashtags: Mapped[list[str]] = mapped_column(JSON, default=list)
    call_to_action: Mapped[str] = mapped_column(String(200), default="")
    category: Mapped[str] = mapped_column(String(40), default="Other")
    description: Mapped[str] = mapped_column(Text, default="")
    thumbnail_text: Mapped[str] = mapped_column(String(100), default="")
    episode_label: Mapped[str] = mapped_column(String(40), default="")
    review_flags: Mapped[list[str]] = mapped_column(JSON, default=list)
    generated_by: Mapped[str] = mapped_column(String(128), default="")
    edited_by_user: Mapped[bool] = mapped_column(default=False)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow, onupdate=utcnow)


class ScheduledPost(Base):
    """One clip waiting to be (or already) posted to Instagram."""

    __tablename__ = "scheduled_posts"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    clip_id: Mapped[str] = mapped_column(ForeignKey("clips.id", ondelete="CASCADE"))
    video_id: Mapped[str] = mapped_column(ForeignKey("videos.id", ondelete="CASCADE"))
    title: Mapped[str] = mapped_column(String(200), default="")
    scheduled_at: Mapped[datetime] = mapped_column(UTCDateTime())
    status: Mapped[PostStatus] = mapped_column(
        Enum(PostStatus, values_callable=_enum_values, native_enum=False),
        default=PostStatus.SCHEDULED,
    )
    attempts: Mapped[int] = mapped_column(default=0)
    last_error: Mapped[str | None] = mapped_column(Text)
    video_path: Mapped[str] = mapped_column(String(1024), default="")
    caption: Mapped[str] = mapped_column(Text, default="")  # exact text that was posted
    container_id: Mapped[str | None] = mapped_column(String(64))
    media_id: Mapped[str | None] = mapped_column(String(64))
    permalink: Mapped[str | None] = mapped_column(String(512))
    published_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)


class PostMetrics(Base):
    """A snapshot of a published Reel's numbers. Several snapshots show growth over time."""

    __tablename__ = "post_metrics"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    post_id: Mapped[str] = mapped_column(ForeignKey("scheduled_posts.id", ondelete="CASCADE"))
    media_id: Mapped[str] = mapped_column(String(64))
    collected_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
    views: Mapped[int | None]
    reach: Mapped[int | None]
    likes: Mapped[int | None]
    comments: Mapped[int | None]
    saved: Mapped[int | None]
    shares: Mapped[int | None]
    total_interactions: Mapped[int | None]
    avg_watch_ms: Mapped[int | None]
    total_watch_ms: Mapped[int | None]
    raw: Mapped[dict] = mapped_column(JSON, default=dict)


class StoryPost(Base):
    """The Story version of a published Reel (kept separate so old databases still work)."""

    __tablename__ = "story_posts"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    post_id: Mapped[str] = mapped_column(ForeignKey("scheduled_posts.id", ondelete="CASCADE"))
    status: Mapped[str] = mapped_column(String(16))  # "published" or "failed"
    media_id: Mapped[str | None] = mapped_column(String(64))
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)


class PostClaim(Base):
    """Which program started posting a post, and when (kept separate so old databases still
    work). Lets a second program tell a post that is being uploaded right now from one that
    got stuck when the laptop closed half-way."""

    __tablename__ = "post_claims"

    post_id: Mapped[str] = mapped_column(
        ForeignKey("scheduled_posts.id", ondelete="CASCADE"), primary_key=True
    )
    pid: Mapped[int] = mapped_column(default=0)
    claimed_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)


class Series(Base):
    """A story series made from one full-length video (e.g. "Sand Falling")."""

    __tablename__ = "series"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    video_id: Mapped[str] = mapped_column(ForeignKey("videos.id", ondelete="CASCADE"), unique=True)
    name: Mapped[str] = mapped_column(String(80))
    hashtag: Mapped[str] = mapped_column(String(80))
    color: Mapped[str] = mapped_column(String(7))  # e.g. "#FF7A00", used on covers
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)


class SeriesComment(Base):
    """'Part N is out' comment placed on Part N-1."""

    __tablename__ = "series_comments"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    post_id: Mapped[str] = mapped_column(ForeignKey("scheduled_posts.id", ondelete="CASCADE"))
    on_post_id: Mapped[str] = mapped_column(String(32))
    status: Mapped[str] = mapped_column(String(16))  # "posted" or "failed"
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)


class FileCleanup(Base):
    """Remembers which posted clips had their files deleted to free space."""

    __tablename__ = "file_cleanups"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    post_id: Mapped[str] = mapped_column(ForeignKey("scheduled_posts.id", ondelete="CASCADE"))
    freed_bytes: Mapped[int] = mapped_column(default=0)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)


class VideoOptions(Base):
    """Per-video choices, e.g. whether the source already has subtitles burned in."""

    __tablename__ = "video_options"

    video_id: Mapped[str] = mapped_column(
        ForeignKey("videos.id", ondelete="CASCADE"), primary_key=True
    )
    has_own_subtitles: Mapped[bool | None]  # your choice; None = use detection
    detected_subtitles: Mapped[bool | None]  # what the detector found
    detection_confidence: Mapped[float] = mapped_column(Float, default=0.0)
    source_deleted: Mapped[bool] = mapped_column(default=False)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow, onupdate=utcnow)


class PostedComment(Base):
    """Instagram ID of each 'Part N is out' comment, so it can be removed with its part."""

    __tablename__ = "posted_comments"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    post_id: Mapped[str] = mapped_column(ForeignKey("scheduled_posts.id", ondelete="CASCADE"))
    on_media_id: Mapped[str] = mapped_column(String(64))
    comment_id: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)


class VideoAccount(Base):
    """Which Instagram account a video (and all its parts) is posted to."""

    __tablename__ = "video_accounts"

    video_id: Mapped[str] = mapped_column(
        ForeignKey("videos.id", ondelete="CASCADE"), primary_key=True
    )
    account_key: Mapped[str] = mapped_column(String(32))


class RelayJob(Base):
    """A post handed over to the cloud server, which posts it even when this laptop is off."""

    __tablename__ = "relay_jobs"

    post_id: Mapped[str] = mapped_column(
        ForeignKey("scheduled_posts.id", ondelete="CASCADE"), primary_key=True
    )
    job_id: Mapped[str] = mapped_column(String(40))
    revision: Mapped[int] = mapped_column(default=0)
    sent_scheduled_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    sent_state: Mapped[str] = mapped_column(String(16), default="active")  # active, cancelled
    sent_hash: Mapped[str] = mapped_column(String(64), default="")
    remote_status: Mapped[str] = mapped_column(String(16), default="sent")
    remote_message: Mapped[str | None] = mapped_column(Text)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow, onupdate=utcnow)
