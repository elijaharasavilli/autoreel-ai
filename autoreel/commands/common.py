"""Small helpers shared by the commands: sizes, durations, clip lists, local times."""

import sys
import time

from autoreel.database import session_scope
from autoreel.media.probe import VideoInfo
from autoreel.models import Job, ProcessingMode
from autoreel.publish.scheduler import (
    ScheduleError,
)


def fmt_duration(seconds: float) -> str:
    seconds = int(round(seconds))
    hours, rest = divmod(seconds, 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}"


def fmt_size(num_bytes: int) -> str:
    size = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} GB"


def print_info(info: VideoInfo, warnings: list[str]) -> None:
    vfr = " (variable)" if info.is_variable_frame_rate else ""
    print(f"  Duration   : {fmt_duration(info.duration_seconds)}")
    print(f"  Resolution : {info.width}x{info.height} ({info.orientation})")
    print(f"  Frame rate : {info.fps:g} fps{vfr}")
    print(f"  Video codec: {info.video_codec}")
    print(f"  Audio      : {info.audio_codec or 'none'} ({len(info.audio_tracks)} track(s))")
    print(f"  File size  : {fmt_size(info.file_size_bytes)}")
    for warning in warnings:
        print(f"  [WARN] {warning}")


class ProgressPrinter:
    """Prints one updating line: percent done and time left."""

    def __init__(self) -> None:
        self.started = time.monotonic()

    def __call__(self, fraction: float) -> None:
        elapsed = time.monotonic() - self.started
        eta = ""
        if 0.02 < fraction < 1:
            remaining = elapsed * (1 - fraction) / fraction
            eta = f" | about {fmt_duration(remaining)} left"
        line = f"  Transcribing: {fraction * 100:5.1f}%{eta}"
        sys.stdout.write("\r" + line.ljust(60))
        sys.stdout.flush()


def _job_mode(video_id: str) -> ProcessingMode:
    with session_scope() as session:
        job = (
            session.query(Job).filter_by(video_id=video_id).order_by(Job.created_at.desc()).first()
        )
        return job.mode if job else ProcessingMode.HYBRID


def print_clips(clips, details: bool = False) -> None:
    ordered = sorted(clips, key=lambda c: (c.kind != "sequential", c.part_number or 0, c.rank or 0))
    for c in ordered:
        label = f"Part {c.part_number}" if c.kind == "sequential" else f"Top {c.rank}"
        span = f"{fmt_duration(c.start)}-{fmt_duration(c.end)}"
        status = getattr(c, "status", None)
        status_text = f" [{status.value}]" if status else ""
        print(
            f"\n{label:<8} {span}  ({c.duration:.0f}s)  score {c.engagement_score:.0f}{status_text}"
        )
        print(f"  Title : {c.title}")
        print(f"  Hook  : {c.hook}")
        print(f"  Topic : {c.topic}")
        if c.quality_flags:
            print(f"  Flags : {', '.join(c.quality_flags)}")
        print(f"  ID    : {c.id}")
        if details:
            print(f"  Summary: {c.summary}")
            for line in c.explanation:
                print(f"    - {line}")


def _parse_local_time(text: str):
    from datetime import datetime

    try:
        return datetime.strptime(text, "%Y-%m-%d %H:%M").astimezone()
    except ValueError as exc:
        raise ScheduleError('Use the format "YYYY-MM-DD HH:MM", e.g. "2026-11-28 18:00"') from exc


def pd_isna(value) -> bool:
    return value is None or value != value  # NaN is the only value not equal to itself
