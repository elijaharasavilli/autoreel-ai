"""Inbox automation: drop a video into data/inbox and the rest happens by itself.

review mode: transcribe -> plan -> captions, then waits for your approval.
full mode:   also approves the best clips, renders them and schedules them.
"""

import logging
import shutil
import time
from dataclasses import dataclass
from pathlib import Path

from autoreel.automation.state import load_state, update_state
from autoreel.captions.service import generate_captions
from autoreel.config import Settings, get_settings
from autoreel.database import session_scope
from autoreel.ingest import ingest_video
from autoreel.media.locks import VideoBusyError, lock_owner
from autoreel.media.probe import SUPPORTED_EXTENSIONS
from autoreel.media.video_options import detect_and_save
from autoreel.models import Clip, ClipStatus, Job, ProcessingMode, Series
from autoreel.planning.schema import DurationRules
from autoreel.planning.service import latest_plan_clips, plan_clips
from autoreel.publish.scheduler import ScheduleError, schedule_clips
from autoreel.series.service import get_series, name_from_filename, set_series
from autoreel.transcription.service import transcribe_video

log = logging.getLogger(__name__)

STABLE_SECONDS = 30  # a file must stop growing for this long (still copying otherwise)
BEST_CLIPS_FOLDER = "best clips"  # data/inbox/<channel>/best clips: only the best moments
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


def inbox_folders(settings: Settings) -> list[tuple[Path, str]]:
    """(folder, account key): data/inbox is the default account, data/inbox/<key> the others."""
    from autoreel.publish.account import list_accounts

    settings.ensure_dirs()
    accounts = list_accounts(settings)
    folders = [(settings.inbox_dir, accounts[0].key if accounts else "")]
    for account in accounts:
        folder = settings.inbox_dir / account.key
        folder.mkdir(parents=True, exist_ok=True)
        folders.append((folder, account.key))
        if not account.is_youtube:
            clips = folder / BEST_CLIPS_FOLDER
            clips.mkdir(parents=True, exist_ok=True)
            folders.append((clips, account.key))
    return folders


def wants_best_clips(path: Path, account_key: str, settings: Settings) -> bool:
    """Best clips or story parts? Your choice on Telegram, else the folder, else the channel."""
    from autoreel.automation.download import read_style_sidecar
    from autoreel.publish.account import get_account

    chosen = read_style_sidecar(path)
    if chosen:
        return chosen == "clips"
    if path.parent.name == BEST_CLIPS_FOLDER:
        return True
    account = get_account(account_key, settings) if account_key else None
    return bool(account and account.style == "clips")


def best_clip_rules(settings: Settings) -> DurationRules:
    low, high = settings.best_clip_min_seconds, settings.best_clip_max_seconds
    preferred = min(max(settings.best_clip_preferred_seconds, low), high)
    return DurationRules(
        min_seconds=low, preferred_seconds=preferred, max_seconds=high, hard_max_seconds=high
    )


def video_mode(video_id: str, settings: Settings) -> ProcessingMode:
    """Best clips if the video was added that way, else the usual mode from .env."""
    with session_scope() as session:
        job = (
            session.query(Job).filter_by(video_id=video_id).order_by(Job.created_at.desc()).first()
        )
        if job is not None and job.mode == ProcessingMode.HIGHLIGHTS:
            return ProcessingMode.HIGHLIGHTS
    return ProcessingMode(settings.autopilot_clip_mode)


def needs_approval(video_id: str, settings: Settings) -> bool:
    """True if you approve this channel's videos yourself (set per channel on Telegram)."""
    from autoreel.publish.account import account_for_video

    account = account_for_video(video_id, settings)
    if account is None:
        return settings.autopilot_mode != "full"
    return account.approval(settings) == "ask"


def _plan(video_id: str, mode: ProcessingMode, settings: Settings):
    if mode == ProcessingMode.HIGHLIGHTS and settings.autopilot_clip_mode != "highlights":
        return plan_clips(video_id, mode, rules=best_clip_rules(settings))
    return plan_clips(video_id, mode)


def account_key_for_inbox_file(path: Path, settings: Settings) -> str:
    for folder, key in inbox_folders(settings):
        if path.parent.resolve() == folder.resolve():
            return key
    return ""


def find_new_videos(settings: Settings, now: float | None = None) -> list[Path]:
    """Videos in the inbox (and each account's inbox folder) that have finished copying."""
    now = now or time.time()
    ready = []
    for folder, _key in inbox_folders(settings):
        for path in sorted(folder.iterdir()):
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
    """Series name typed on Telegram, else from the file name ('Sand Falling.mp4'),
    else a numbered placeholder."""
    from autoreel.automation.download import read_series_sidecar

    typed = read_series_sidecar(path)
    if typed:
        return typed, True
    name = name_from_filename(path)
    if name:
        return name, True
    with session_scope() as session:
        count = session.query(Series).count()
    return f"Story {count + 1}", False


def _pending(settings: Settings) -> dict[str, dict]:
    return dict(load_state(settings).get("pending_videos", {}))


def _set_pending(settings: Settings, video_id: str, info: dict | None) -> None:
    pending = _pending(settings)
    if info is None:
        pending.pop(video_id, None)
    else:
        pending[video_id] = info
    update_state(settings, pending_videos=pending)


def process_video_file(path: Path, settings: Settings | None = None, steps=None) -> PipelineResult:
    """Run the whole pipeline for one inbox file. `steps` lets tests replace heavy work."""
    settings = settings or get_settings()
    steps = steps or {}
    result = PipelineResult(path.name, None)
    try:
        series_name, from_file = _series_name_for(path)
        account_key = account_key_for_inbox_file(path, settings)
        best_clips = wants_best_clips(path, account_key, settings)
        if best_clips and not series_name.lower().endswith("best clips"):
            series_name = f"{series_name[:69]} Best Clips"  # never mixed up with the story parts
        stored = _move(path, settings.data_dir / "originals")  # original is kept, never deleted
        from autoreel.automation.download import series_sidecar

        series_sidecar(path).unlink(missing_ok=True)
        mode = ProcessingMode(settings.autopilot_clip_mode)
        if best_clips:
            mode = ProcessingMode.HIGHLIGHTS
        result.video_id = ingest_video(stored, mode=mode, copy=False, settings=settings).video_id
        set_series(result.video_id, series_name)
        name_note = (
            f"Series: {series_name}."
            if from_file
            else f"Series name set to '{series_name}' (rename it in the dashboard)."
        )
        if account_key:
            from autoreel.publish.account import set_video_account

            account = set_video_account(result.video_id, account_key, settings)
            name_note += f" Account: {account.name} (@{account.username})."
        # Remember it: if Autopilot is stopped half-way, it continues after the restart.
        _set_pending(settings, result.video_id, {"file": path.name, "note": name_note})
    except Exception as exc:
        log.exception("Pipeline failed for %s", path.name)
        result.ok = False
        result.message = str(exc)[:500]
        return result
    return continue_video(result.video_id, path.name, name_note, settings, steps)


def _transcribe(video_id: str, settings: Settings, steps: dict, retranscribe: bool) -> None:
    if "transcribe" in steps:
        steps["transcribe"](video_id)
        return
    from autoreel.publish.account import speech_language

    transcribe_video(video_id, language=speech_language(video_id, settings), force=retranscribe)


def _subtitle_note(video_id: str, steps: dict) -> str:
    try:
        detection = steps.get("detect", detect_and_save)(video_id)
        if detection.has_captions:
            return " The video already has subtitles, so AutoReel won't add its own."
    except Exception as exc:  # never stop the pipeline for this check
        log.warning("Subtitle check failed: %s", exc)
    return ""


def _approve_and_schedule(video_id: str, settings: Settings, result: PipelineResult) -> None:
    """Full mode: approve the best parts, write captions and put them in the queue."""
    approved = choose_clips_to_approve(video_id, settings)
    with session_scope() as session:
        for clip in session.query(Clip).filter(Clip.id.in_(approved)).all():
            clip.status = ClipStatus.APPROVED
    result.clips_approved = len(approved)
    if not approved:
        return
    generate_captions(video_id)
    try:  # parts are rendered later, shortly before posting
        outcomes = schedule_clips(video_id)
        result.posts_scheduled = sum(o.post_id is not None for o in outcomes)
    except ScheduleError as exc:
        result.message = str(exc)


def continue_video(
    video_id: str,
    file_name: str,
    name_note: str,
    settings: Settings,
    steps=None,
    retranscribe: bool = False,
) -> PipelineResult:
    """Everything after the file is added: transcribe, plan, captions (and schedule in full mode).

    Every step resumes or skips finished work, so calling it again after an interruption is safe.
    """
    steps = steps or {}
    result = PipelineResult(file_name, video_id)
    try:
        _transcribe(video_id, settings, steps, retranscribe)
        subtitle_note = _subtitle_note(video_id, steps)
        mode = video_mode(video_id, settings)
        plan = steps.get("plan") or (lambda vid, m: _plan(vid, m, settings))
        planned = plan(video_id, mode)
        result.clips_planned = len(planned.clips)
        if not needs_approval(video_id, settings):
            _approve_and_schedule(video_id, settings, result)
            result.message = result.message or (
                f"{name_note} {result.clips_approved} part(s) approved and "
                f"{result.posts_scheduled} scheduled.{subtitle_note}"
            )
        else:
            generate_captions(video_id, include_all=True)
            what = "best clips" if mode == ProcessingMode.HIGHLIGHTS else "parts"
            result.message = (
                f"{name_note} {result.clips_planned} {what} are ready for review. Approve them "
                f"on Telegram (/approvals) or in the dashboard.{subtitle_note}"
            )
    except VideoBusyError as exc:  # someone else is on it; try again later
        result.ok = False
        result.message = str(exc)
        return result
    except Exception as exc:  # report the problem, keep the file safe for a retry
        log.exception("Pipeline failed for %s", file_name)
        result.ok = False
        result.message = str(exc)[:500]
    _set_pending(settings, video_id, None)
    return result


def interrupted_videos(settings: Settings | None = None) -> list[tuple[str, dict]]:
    """Videos whose processing was stopped half-way (Autopilot restarted, laptop off)."""
    settings = settings or get_settings()
    return [
        (vid, info) for vid, info in _pending(settings).items() if not lock_owner(vid, settings)
    ]


def find_videos(text: str) -> list[tuple[str, str]]:
    """(video ID, series name) of videos whose ID starts with, or series name contains, text."""
    from autoreel.models import Video

    wanted = "".join(ch for ch in text.lower() if ch.isalnum())
    found = []
    with session_scope() as session:
        for video in session.query(Video).order_by(Video.created_at).all():
            series = session.query(Series).filter_by(video_id=video.id).first()
            name = series.name if series else video.original_filename
            simple = "".join(ch for ch in name.lower() if ch.isalnum())
            if video.id.startswith(text) or (wanted and wanted in simple):
                found.append((video.id, name))
    return found


def redo_video(video_id: str, settings: Settings | None = None, steps=None) -> PipelineResult:
    """Make a video's parts again from the start: hear it again in its account's language,
    plan, write captions (and schedule in full mode). For a video processed with the wrong
    language. Refused once a part is on Instagram; waiting parts are cancelled first."""
    from autoreel.models import PostStatus, ScheduledPost, Video

    settings = settings or get_settings()
    with session_scope() as session:
        video = session.get(Video, video_id)
        if video is None:
            return PipelineResult("", video_id, ok=False, message=f"No video {video_id}")
        name = video.original_filename
        posts = session.query(ScheduledPost).filter_by(video_id=video_id).all()
        if any(p.status in (PostStatus.PUBLISHED, PostStatus.PUBLISHING) for p in posts):
            return PipelineResult(
                name, video_id, ok=False,
                message="Some parts are already on Instagram, so this video can't be redone.",
            )  # fmt: skip
        cancelled = 0
        for post in posts:
            if post.status in (PostStatus.SCHEDULED, PostStatus.FAILED, PostStatus.DRAFT):
                post.status = PostStatus.CANCELLED
                cancelled += 1
    note = f"Redone ({cancelled} waiting part(s) cancelled)."
    return continue_video(video_id, name, note, settings, steps, retranscribe=True)
