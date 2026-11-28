"""Inbox automation: drop a video into data/inbox and the rest happens by itself.

review mode: transcribe -> plan -> captions, then waits for your approval.
full mode:   also approves the best clips, renders them and schedules them.
"""

import logging
import shutil
import time
from dataclasses import dataclass
from pathlib import Path

from autoreel.captions.service import generate_captions
from autoreel.config import Settings, get_settings
from autoreel.database import session_scope
from autoreel.ingest import ingest_video
from autoreel.media.probe import SUPPORTED_EXTENSIONS
from autoreel.media.video_options import detect_and_save
from autoreel.models import Clip, ClipStatus, ProcessingMode, Series
from autoreel.planning.service import latest_plan_clips, plan_clips
from autoreel.publish.scheduler import ScheduleError, schedule_clips
from autoreel.series.service import get_series, name_from_filename, set_series
from autoreel.transcription.service import transcribe_video

log = logging.getLogger(__name__)

STABLE_SECONDS = 30  # a file must stop growing for this long (still copying otherwise)
BLOCKING_FLAGS = {"starts_mid_thought", "ends_mid_thought", "low_confidence", "over_platform_limit"}


@dataclass
class PipelineResult:
    filename: str
    video_id: str | None
    clips_planned: int = 0
    clips_approved: int = 0
    posts_scheduled: int = 0
    message: str = ""
    ok: bool = True


def find_new_videos(settings: Settings, now: float | None = None) -> list[Path]:
    """Videos in the inbox that have finished copying."""
    settings.ensure_dirs()
    now = now or time.time()
    ready = []
    for path in sorted(settings.inbox_dir.iterdir()):
        if not path.is_file() or path.suffix.lower() not in SUPPORTED_EXTENSIONS:
            continue
        if now - path.stat().st_mtime >= STABLE_SECONDS:
            ready.append(path)
    return ready


def _move(path: Path, folder: Path) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / path.name
    counter = 1
    while target.exists():
        target = folder / f"{path.stem}_{counter}{path.suffix}"
        counter += 1
    shutil.move(str(path), target)
    return target


def choose_clips_to_approve(video_id: str, settings: Settings) -> list[str]:
    """Full mode. A story series needs every part, in order, so all parts are approved.
    Otherwise: the best clips without warning flags, highest score first."""
    _, clips = latest_plan_clips(video_id)
    parts = sorted((c for c in clips if c.kind == "sequential"), key=lambda c: c.part_number or 0)
    if parts and get_series(video_id):
        return [c.id for c in parts]
    good = [
        c
        for c in clips
        if c.engagement_score >= settings.autopilot_min_score
        and not (set(c.quality_flags) & BLOCKING_FLAGS)
    ]
    # Keep sequential parts together and in order; then the best highlights.
    parts = sorted((c for c in good if c.kind == "sequential"), key=lambda c: c.part_number or 0)
    highlights = sorted(
        (c for c in good if c.kind == "highlight"), key=lambda c: -c.engagement_score
    )
    chosen = (parts + highlights)[: settings.autopilot_max_clips_per_video]
    return [c.id for c in chosen]


def _series_name_for(path: Path) -> tuple[str, bool]:
    """Series name from the file name ('Sand Falling.mp4'), or a numbered placeholder."""
    name = name_from_filename(path)
    if name:
        return name, True
    with session_scope() as session:
        count = session.query(Series).count()
    return f"Story {count + 1}", False


def process_video_file(path: Path, settings: Settings | None = None, steps=None) -> PipelineResult:
    """Run the whole pipeline for one inbox file. `steps` lets tests replace heavy work."""
    settings = settings or get_settings()
    steps = steps or {}
    result = PipelineResult(path.name, None)
    try:
        series_name, from_file = _series_name_for(path)
        stored = _move(path, settings.data_dir / "originals")  # original is kept, never deleted
        mode = ProcessingMode(settings.autopilot_clip_mode)
        result.video_id = ingest_video(stored, mode=mode, copy=False, settings=settings).video_id
        set_series(result.video_id, series_name)
        name_note = (
            f"Series: {series_name}."
            if from_file
            else f"Series name set to '{series_name}' (rename it in the dashboard)."
        )

        steps.get("transcribe", transcribe_video)(result.video_id)
        subtitle_note = ""
        try:
            detection = steps.get("detect", detect_and_save)(result.video_id)
            if detection.has_captions:
                subtitle_note = " The video already has subtitles, so AutoReel won't add its own."
        except Exception as exc:  # never stop the pipeline for this check
            log.warning("Subtitle check failed: %s", exc)
        planned = steps.get("plan", plan_clips)(result.video_id, mode)
        result.clips_planned = len(planned.clips)

        if settings.autopilot_mode == "full":
            approved = choose_clips_to_approve(result.video_id, settings)
            with session_scope() as session:
                for clip in session.query(Clip).filter(Clip.id.in_(approved)).all():
                    clip.status = ClipStatus.APPROVED
            result.clips_approved = len(approved)
            if approved:
                generate_captions(result.video_id)
                try:  # parts are rendered later, shortly before posting
                    outcomes = schedule_clips(result.video_id)
                    result.posts_scheduled = sum(o.post_id is not None for o in outcomes)
                except ScheduleError as exc:
                    result.message = str(exc)
            result.message = result.message or (
                f"{name_note} {result.clips_approved} part(s) approved and "
                f"{result.posts_scheduled} scheduled.{subtitle_note}"
            )
        else:
            generate_captions(result.video_id, include_all=True)
            result.message = (
                f"{name_note} {result.clips_planned} parts are ready for review in the "
                f"dashboard. Approve them, then schedule on the Publish page.{subtitle_note}"
            )
    except Exception as exc:  # report the problem, keep the file safe for a retry
        log.exception("Pipeline failed for %s", path.name)
        result.ok = False
        result.message = str(exc)[:500]
    return result
