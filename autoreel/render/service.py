"""Render planned clips to finished MP4 files, then check them."""

import logging
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from autoreel.config import Settings, get_settings
from autoreel.database import session_scope
from autoreel.jobs import update_active_job
from autoreel.media.probe import probe_video
from autoreel.media.tools import MediaError
from autoreel.models import Clip, ClipPlan, ClipStatus, JobStatus, Render, Video
from autoreel.render.ffmpeg_render import SUBTITLE_FILE, build_command, run_render
from autoreel.render.settings import RenderSettings, part_label
from autoreel.render.subtitles import build_ass, clip_words
from autoreel.series.service import series_label
from autoreel.transcription.service import load_transcript

log = logging.getLogger(__name__)

ProgressCallback = Callable[[int, int, str, float], None]  # index, total, title, fraction


class RenderError(MediaError):
    """Nothing to render, or rendering is not possible."""


@dataclass
class RenderResult:
    clip_id: str
    title: str
    output_path: Path | None
    status: str  # "done", "skipped" or "failed"
    checks: list[str] = field(default_factory=list)
    error: str | None = None


def slugify(text: str, limit: int = 40) -> str:
    slug = re.sub(r"[^a-zA-Z0-9]+", "-", text.lower()).strip("-")
    return (slug[:limit].rstrip("-")) or "clip"


def output_name(clip: Clip) -> str:
    label = (
        f"part{clip.part_number:02d}" if clip.kind == "sequential" else f"top{clip.rank or 0:02d}"
    )
    title = re.sub(r"^part \d+:\s*", "", clip.title, flags=re.IGNORECASE)
    return f"{label}_{slugify(title)}_{clip.id[:6]}.mp4"


def validate_output(path: Path, expected_duration: float, rs: RenderSettings) -> list[str]:
    """Return a list of problems (empty list = the file is good)."""
    problems = []
    info = probe_video(path)
    if abs(info.duration_seconds - expected_duration) > 0.6:
        problems.append(f"duration {info.duration_seconds:.1f}s, expected {expected_duration:.1f}s")
    if (info.width, info.height) != (rs.width, rs.height):
        problems.append(f"size {info.width}x{info.height}, expected {rs.width}x{rs.height}")
    if info.video_codec != "h264":
        problems.append(f"video codec {info.video_codec}, expected h264")
    if not info.has_audio:
        problems.append("no audio track")
    if abs(info.fps - rs.fps) > 0.5:
        problems.append(f"frame rate {info.fps:g}, expected {rs.fps}")
    return problems


def select_clips(video_id: str, clip_ids: list[str] | None, include_all: bool) -> list[Clip]:
    with session_scope() as session:
        if clip_ids:
            clips = session.query(Clip).filter(Clip.id.in_(clip_ids)).all()
            missing = set(clip_ids) - {c.id for c in clips}
            if missing:
                raise RenderError(f"Unknown clip ID(s): {', '.join(sorted(missing))}")
        else:
            plan = (
                session.query(ClipPlan)
                .filter_by(video_id=video_id)
                .order_by(ClipPlan.created_at.desc())
                .first()
            )
            if plan is None:
                raise RenderError(f"No clip plan yet. Run: python -m autoreel.cli plan {video_id}")
            clips = [c for c in plan.clips if c.status != ClipStatus.REJECTED]
            if not include_all:
                clips = [c for c in clips if c.status == ClipStatus.APPROVED]
        session.expunge_all()
    order = {"sequential": 0, "highlight": 1}
    return sorted(clips, key=lambda c: (order.get(c.kind, 2), c.part_number or 0, c.rank or 0))


# Windows' built-in "Nirmala UI" has Telugu and Hindi letters; Arial has neither.
INDIC_FONT = "Nirmala UI"


def subtitle_font_for(video_id: str, current: str) -> str:
    """Telugu or Hindi videos need a font that has those letters."""
    from autoreel.publish.account import speech_language

    language = speech_language(video_id)
    return INDIC_FONT if language in ("te", "hi") and current == "Arial" else current


@dataclass
class _Job:
    """What every clip of one render run shares."""

    source: Path
    words: list
    out_dir: Path
    rs: RenderSettings
    force: bool
    on_progress: ProgressCallback | None
    settings: Settings
    total: int = 0


def _source_file(video_id: str) -> Path:
    with session_scope() as session:
        video = session.get(Video, video_id)
        if video is None:
            raise RenderError(f"No video with ID {video_id}")
        source = Path(video.stored_path)
    if not source.exists():
        raise RenderError(f"Source video is missing: {source}")
    return source


def _settings_for_video(video_id: str, rs: RenderSettings) -> RenderSettings:
    from autoreel.media.video_options import video_has_own_subtitles

    if video_has_own_subtitles(video_id):  # the video already has subtitles: don't add ours
        rs = rs.model_copy(update={"theme": "none"})
    return rs.model_copy(update={"font": subtitle_font_for(video_id, rs.font)})


def render_clips(
    video_id: str,
    rs: RenderSettings,
    clip_ids: list[str] | None = None,
    include_all: bool = False,
    force: bool = False,
    on_progress: ProgressCallback | None = None,
    settings: Settings | None = None,
) -> list[RenderResult]:
    settings = settings or get_settings()
    source = _source_file(video_id)
    clips = select_clips(video_id, clip_ids, include_all)
    if not clips:
        raise RenderError(
            "No approved clips. Approve some with 'clip-status <clip_id> approved', "
            "or use --all to render every clip in the plan."
        )
    words = [w for s in load_transcript(video_id, settings).sentences for w in s.words]
    rs = _settings_for_video(video_id, rs)
    out_dir = settings.outputs_dir / video_id
    out_dir.mkdir(parents=True, exist_ok=True)
    update_active_job(video_id, status=JobStatus.RUNNING, current_stage="rendering", progress=0.0)

    job = _Job(source, words, out_dir, rs, force, on_progress, settings, total=len(clips))
    parts_in_plan = _parts_per_plan({c.plan_id for c in clips})
    results: list[RenderResult] = []
    for index, clip in enumerate(clips, 1):
        label = series_label(clip) or part_label(
            clip.part_number, parts_in_plan.get(clip.plan_id, 0), rs
        )
        results.append(_render_one(clip, index, label, job))
        update_active_job(video_id, progress=index / len(clips))

    failed = [r for r in results if r.status == "failed"]
    update_active_job(
        video_id,
        status=JobStatus.FAILED if failed and len(failed) == len(results) else JobStatus.PENDING,
        current_stage="rendered",
        error_message=failed[0].error if failed else None,
    )
    return results


def _parts_per_plan(plan_ids: set[str]) -> dict[str, int]:
    with session_scope() as session:
        return {
            plan_id: max(
                (
                    c.part_number or 0
                    for c in session.query(Clip).filter_by(plan_id=plan_id, kind="sequential")
                ),
                default=0,
            )
            for plan_id in plan_ids
        }


def _already_rendered(clip, fingerprint: str) -> Path | None:
    with session_scope() as session:
        previous = (
            session.query(Render)
            .filter_by(clip_id=clip.id, settings_hash=fingerprint, status="done")
            .order_by(Render.created_at.desc())
            .first()
        )
        if previous and Path(previous.output_path).exists():
            return Path(previous.output_path)
    return None


def _write_subtitles(clip, duration: float, label, job: _Job, work: Path) -> bool:
    """Write the subtitle file for this clip. Returns False when there is nothing to show."""
    ass = build_ass(
        clip_words(job.words, clip.start, clip.end), duration, job.rs, hook=clip.hook, label=label
    )
    subtitle_path = work / SUBTITLE_FILE
    if ass:
        subtitle_path.write_text(ass, encoding="utf-8")
    else:
        subtitle_path.unlink(missing_ok=True)
    return bool(ass)


def _cover_and_info(clip, output: Path, rs: RenderSettings):
    """Make the cover next to a finished video and read the video's facts (None if unreadable)."""
    try:
        from autoreel.render.cover import make_cover

        make_cover(clip.id, output=output.with_suffix(".jpg"), rs=rs)
    except (MediaError, OSError) as exc:  # the video is fine even without a cover
        log.warning("Cover failed for %s: %s", output.name, exc)
    try:
        return probe_video(output)
    except MediaError:
        return None


def _save_render(clip, output: Path, fingerprint: str, rs, outcome: tuple, info) -> None:
    status, checks, error = outcome
    with session_scope() as session:
        session.add(
            Render(
                clip_id=clip.id,
                video_id=clip.video_id,
                output_path=str(output),
                settings_hash=fingerprint,
                settings=rs.model_dump(),
                status=status,
                width=info.width if info else None,
                height=info.height if info else None,
                duration=info.duration_seconds if info else None,
                file_size_bytes=info.file_size_bytes if info else None,
                checks=checks,
                error=error,
            )
        )


def _render_one(clip, index: int, label, job: _Job) -> RenderResult:
    rs = job.rs
    duration = round(clip.end - clip.start, 3)
    fingerprint = rs.fingerprint(clip.start, clip.end, clip.hook, label)
    output = job.out_dir / output_name(clip)
    if not job.force and (previous := _already_rendered(clip, fingerprint)):
        return RenderResult(clip.id, clip.title, previous, "skipped")

    work = job.settings.work_dir / clip.video_id / "render" / clip.id
    work.mkdir(parents=True, exist_ok=True)
    has_subtitles = _write_subtitles(clip, duration, label, job, work)
    partial = output.with_name(output.stem + ".partial.mp4")
    command = build_command(
        job.source, partial, clip.start, duration, rs, with_subtitles=has_subtitles
    )

    def progress(fraction: float) -> None:
        if job.on_progress:
            job.on_progress(index, job.total, clip.title, fraction)

    status, checks, error = "done", [], None
    try:
        run_render(command, work, duration, progress)
        checks = validate_output(partial, duration, rs)
        partial.replace(output)
        if checks:
            log.warning("Quality checks for %s: %s", output.name, "; ".join(checks))
    except (MediaError, OSError) as exc:
        partial.unlink(missing_ok=True)
        status, error = "failed", str(exc)

    info = _cover_and_info(clip, output, rs) if status == "done" else None
    _save_render(clip, output, fingerprint, rs, (status, checks, error), info)
    return RenderResult(
        clip.id, clip.title, output if status == "done" else None, status, checks, error
    )


def render_settings_for_video(video_id: str, settings: Settings | None = None) -> RenderSettings:
    """The look for this video's account. YouTube channels keep the original shape
    (no crop, no blurred bars), scaled down only if the video is very large."""
    from autoreel.render.settings import settings_from_config

    settings = settings or get_settings()
    rs = settings_from_config(settings)
    try:
        from autoreel.publish.account import account_for_video

        account = account_for_video(video_id, settings)
    except Exception:
        account = None
    if account is None:
        return rs
    if account.layout in ("blur", "crop", "fit"):
        rs = rs.model_copy(update={"layout": account.layout})
    elif account.layout == "original":
        with session_scope() as session:
            video = session.get(Video, video_id)
            source = Path(video.stored_path) if video else None
        if source is not None and source.exists():
            info = probe_video(source)
            width, height = original_size(info.width, info.height, settings.youtube_max_long_side)
            rs = rs.model_copy(update={"layout": "fit", "width": width, "height": height})
    return rs


def original_size(width: int, height: int, max_long_side: int) -> tuple[int, int]:
    """Same shape as the source, even numbers (H.264 needs them), not bigger than the limit."""
    width, height = max(int(width), 2), max(int(height), 2)
    scale = min(1.0, max_long_side / max(width, height)) if max_long_side else 1.0
    return max(int(width * scale) // 2 * 2, 2), max(int(height * scale) // 2 * 2, 2)


def render_clip_now(clip_id: str, settings: Settings | None = None) -> Path:
    """Render one clip (if needed) and return the video file. Used shortly before posting."""
    settings = settings or get_settings()
    with session_scope() as session:
        clip = session.get(Clip, clip_id)
        if clip is None:
            raise RenderError(f"No clip {clip_id}")
        video_id = clip.video_id
    results = render_clips(
        video_id,
        render_settings_for_video(video_id, settings),
        clip_ids=[clip_id],
        settings=settings,
    )
    result = results[0]
    if result.output_path is None:
        raise RenderError(f"Rendering failed: {result.error}")
    return result.output_path
