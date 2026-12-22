"""Transcribe a stored video, with caching and resume after interruption."""

import json
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from autoreel.config import Settings, get_settings
from autoreel.database import session_scope
from autoreel.jobs import update_active_job
from autoreel.media.audio import extract_audio
from autoreel.models import JobStatus, TranscriptRecord, Video, utcnow
from autoreel.transcription.engine import (
    FasterWhisperEngine,
    TranscriptionEngine,
    TranscriptionError,
)
from autoreel.transcription.export import write_all
from autoreel.transcription.schema import Segment, Transcript
from autoreel.transcription.sentences import build_sentences, filter_segments

log = logging.getLogger(__name__)

ProgressCallback = Callable[[float], None]
JOB_UPDATE_SECONDS = 5.0


@dataclass
class TranscribeResult:
    transcript: Transcript
    files: dict[str, Path]
    from_cache: bool
    resumed_from: float = 0.0


def _load_partial(path: Path, engine_name: str) -> tuple[dict | None, list[Segment]]:
    """Read progress saved by an earlier, interrupted run."""
    if not path.exists():
        return None, []
    lines = path.read_text(encoding="utf-8").splitlines()
    try:
        meta = json.loads(lines[0]) if lines else None
    except json.JSONDecodeError:
        meta = None
    if not meta or meta.get("model") != engine_name:
        path.unlink(missing_ok=True)  # different model or broken file: start fresh
        return None, []

    segments: list[Segment] = []
    for line in lines[1:]:
        try:
            segments.append(Segment.model_validate_json(line))
        except ValueError:
            break  # last line was cut off by a crash; ignore it
    return meta, segments


def _load_cached(path: Path, engine_name: str, language: str | None) -> Transcript | None:
    if not path.exists():
        return None
    try:
        transcript = Transcript.model_validate_json(path.read_text(encoding="utf-8"))
    except ValueError:
        return None
    if transcript.model != engine_name:
        return None
    if language and transcript.language != language:
        return None
    return transcript


def _save_record(transcript: Transcript, json_path: Path) -> None:
    with session_scope() as session:
        session.query(TranscriptRecord).filter_by(video_id=transcript.video_id).delete()
        session.add(
            TranscriptRecord(
                video_id=transcript.video_id,
                language=transcript.language,
                language_probability=transcript.language_probability,
                model_name=transcript.model,
                json_path=str(json_path),
                segment_count=len(transcript.segments),
                sentence_count=len(transcript.sentences),
                word_count=transcript.word_count,
                processing_seconds=transcript.processing_seconds,
            )
        )


def transcribe_video(
    video_id: str,
    language: str | None = None,
    force: bool = False,
    engine: TranscriptionEngine | None = None,
    on_progress: ProgressCallback | None = None,
    settings: Settings | None = None,
) -> TranscribeResult:
    """Transcribe a video. Safe to stop with Ctrl+C: the next run resumes.

    Only one program can transcribe a video at a time; a second one gets a clear error.
    """
    from autoreel.media.locks import video_lock

    settings = settings or get_settings()
    with video_lock(video_id, settings):
        return _transcribe_video(video_id, language, force, engine, on_progress, settings)


def _video_facts(video_id: str) -> tuple[Path, float]:
    with session_scope() as session:
        video = session.get(Video, video_id)
        if video is None:
            raise TranscriptionError(f"No video with ID {video_id}")
        if not video.has_audio:
            raise TranscriptionError("This video has no audio track, so it cannot be transcribed.")
        return Path(video.stored_path), video.duration_seconds or 0.0


def _from_cache(work: Path, engine_name: str, language: str | None) -> TranscribeResult | None:
    cached = _load_cached(work / "transcript.json", engine_name, language)
    if cached is None:
        return None
    # Re-run sentence building (cheap) so improvements apply to old transcripts.
    rebuilt = build_sentences(cached.segments)
    if [s.text for s in rebuilt] != [s.text for s in cached.sentences]:
        cached = cached.model_copy(update={"sentences": rebuilt})
        write_all(cached, work)
        _save_record(cached, work / "transcript.json")
    files = {ext: work / f"transcript.{ext}" for ext in ("json", "txt", "srt", "vtt")}
    return TranscribeResult(cached, files, from_cache=True)


def _hear_the_rest(video_id, engine, audio, partial, language, duration, on_progress):
    """Transcribe from where the last run stopped, saving each piece at once.

    Returns (meta, all segments, where this run started).
    """
    meta, segments = _load_partial(partial, engine.name)
    resume_at = segments[-1].end if segments else 0.0
    if resume_at:
        log.info("Resuming transcription at %.1f s", resume_at)
    if not (resume_at < duration - 0.5 or duration == 0):
        return meta, segments, resume_at
    chosen_language = language or (meta or {}).get("language")
    result = engine.transcribe(audio, start=resume_at, language=chosen_language)
    if meta is None:
        meta = {
            "model": engine.name,
            "language": result.language,
            "language_probability": result.language_probability,
        }
        partial.write_text(json.dumps(meta) + "\n", encoding="utf-8")
    last_job_update = time.monotonic()
    with partial.open("a", encoding="utf-8") as out:
        for seg in result.segments:
            out.write(seg.model_dump_json() + "\n")
            out.flush()  # saved immediately, so a crash loses almost nothing
            segments.append(seg)
            fraction = min(seg.end / duration, 1.0) if duration else 0.0
            if on_progress:
                on_progress(fraction)
            if time.monotonic() - last_job_update > JOB_UPDATE_SECONDS:
                update_active_job(video_id, progress=fraction)
                last_job_update = time.monotonic()
    return meta, segments, resume_at


def _finish(video_id, engine_name, meta, segments, duration, started, work, partial):
    """Clean the segments, build sentences and save every transcript file."""
    kept = filter_segments(segments)
    transcript = Transcript(
        video_id=video_id,
        language=meta["language"],
        language_probability=round(meta["language_probability"], 3),
        model=engine_name,
        duration=duration,
        created_at=utcnow(),
        processing_seconds=round(time.monotonic() - started, 1),
        segments=kept,
        sentences=build_sentences(kept),
    )
    files = write_all(transcript, work)
    try:
        partial.unlink(missing_ok=True)
    except OSError as exc:  # the result is already saved; a leftover file is harmless
        log.warning("Could not delete %s: %s", partial, exc)
    _save_record(transcript, files["json"])
    return transcript, files


def _transcribe_video(
    video_id: str,
    language: str | None,
    force: bool,
    engine: TranscriptionEngine | None,
    on_progress: ProgressCallback | None,
    settings: Settings,
) -> TranscribeResult:
    engine = engine or FasterWhisperEngine(settings)
    stored_path, duration = _video_facts(video_id)
    work = settings.work_dir / video_id
    work.mkdir(parents=True, exist_ok=True)
    partial = work / "transcript.partial.jsonl"
    if force:
        partial.unlink(missing_ok=True)
    elif cached := _from_cache(work, engine.name, language):
        return cached

    audio = work / "audio.wav"
    if not audio.exists():
        log.info("Extracting audio for %s", video_id)
        extract_audio(stored_path, audio)
    update_active_job(
        video_id,
        status=JobStatus.RUNNING,
        current_stage="transcription",
        progress=0.0,
        error_message=None,
    )
    started = time.monotonic()
    try:
        meta, segments, resume_at = _hear_the_rest(
            video_id, engine, audio, partial, language, duration, on_progress
        )
        transcript, files = _finish(
            video_id, engine.name, meta, segments, duration, started, work, partial
        )
    except KeyboardInterrupt:
        update_active_job(video_id, status=JobStatus.PENDING, current_stage="transcription_paused")
        raise
    except Exception as exc:
        update_active_job(video_id, status=JobStatus.FAILED, error_message=str(exc)[:1000])
        raise

    update_active_job(video_id, status=JobStatus.PENDING, current_stage="transcribed", progress=1.0)
    if on_progress:
        on_progress(1.0)
    return TranscribeResult(transcript, files, from_cache=False, resumed_from=resume_at)


def load_transcript(video_id: str, settings: Settings | None = None) -> Transcript:
    settings = settings or get_settings()
    path = settings.work_dir / video_id / "transcript.json"
    if not path.exists():
        raise TranscriptionError(
            f"No transcript yet. Run: python -m autoreel.cli transcribe {video_id}"
        )
    return Transcript.model_validate_json(path.read_text(encoding="utf-8"))
