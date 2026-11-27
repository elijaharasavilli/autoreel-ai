"""Bring a video into AutoReel: validate, copy safely, and save it in the database."""

import logging
import shutil
from dataclasses import dataclass, field
from pathlib import Path

from autoreel.config import Settings, get_settings
from autoreel.database import session_scope
from autoreel.media.probe import VideoInfo, check_video, probe_video
from autoreel.media.tools import MediaError
from autoreel.models import Job, ProcessingMode, Video, new_id

log = logging.getLogger(__name__)

SPACE_MARGIN_BYTES = 1024**3  # keep at least 1 GB free after copying


@dataclass
class IngestResult:
    video_id: str
    job_id: str | None
    stored_path: Path
    info: VideoInfo
    warnings: list[str] = field(default_factory=list)


def _copy_video(source: Path, destination: Path) -> None:
    free = shutil.disk_usage(destination.parent).free
    needed = source.stat().st_size + SPACE_MARGIN_BYTES
    if free < needed:
        raise MediaError(
            f"Not enough disk space: need {needed / 1024**3:.1f} GB, "
            f"have {free / 1024**3:.1f} GB. Use --no-copy or free some space."
        )
    partial = destination.with_name(destination.name + ".partial")
    try:
        shutil.copyfile(source, partial)  # copies in chunks, never loads the whole file
        partial.replace(destination)
    except BaseException:
        partial.unlink(missing_ok=True)
        raise


def ingest_video(
    source: str | Path,
    mode: ProcessingMode | None = None,
    copy: bool = True,
    settings: Settings | None = None,
) -> IngestResult:
    """Validate a video, store it, and optionally create a processing job.

    copy=True  -> a copy goes into data/uploads (original is never touched)
    copy=False -> the app reads the original file in place (saves disk space)
    """
    settings = settings or get_settings()
    settings.ensure_dirs()
    source = Path(source).resolve()

    info = probe_video(source)  # fails early, before copying anything
    warnings = check_video(info)

    video_id = new_id()
    if copy:
        stored = settings.uploads_dir / f"{video_id}{source.suffix.lower()}"
        log.info("Copying %s -> %s", source.name, stored)
        _copy_video(source, stored)
    else:
        stored = source

    try:
        with session_scope() as session:
            video = Video(
                id=video_id,
                original_filename=source.name,
                source_path=str(source),
                stored_path=str(stored),
                format_name=info.format_name,
                duration_seconds=info.duration_seconds,
                width=info.width,
                height=info.height,
                rotation=info.rotation,
                fps=info.fps,
                is_variable_frame_rate=info.is_variable_frame_rate,
                video_codec=info.video_codec,
                audio_codec=info.audio_codec,
                audio_track_count=len(info.audio_tracks),
                has_audio=info.has_audio,
                file_size_bytes=info.file_size_bytes,
                validation_warnings=warnings,
            )
            session.add(video)

            job_id = None
            if mode is not None:
                job = Job(id=new_id(), mode=mode)
                video.jobs.append(job)
                job_id = job.id
    except Exception:
        if copy:
            stored.unlink(missing_ok=True)  # do not leave orphan copies behind
        raise

    log.info("Ingested %s as video %s", source.name, video_id)
    return IngestResult(video_id, job_id, stored, info, warnings)
