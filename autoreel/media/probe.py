"""Read video metadata with FFprobe and check that the file is usable."""

import json
import subprocess
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from autoreel.media.tools import (
    InvalidVideoError,
    find_tool,
    run_tool,
    short_error,
)

SUPPORTED_EXTENSIONS = {".mp4", ".mov", ".mkv", ".avi", ".webm"}

LONG_VIDEO_SECONDS = 3 * 60 * 60
SHORT_VIDEO_SECONDS = 10


class AudioTrack(BaseModel):
    index: int  # position among audio tracks: 0 = first track
    codec: str | None = None
    channels: int | None = None
    sample_rate: int | None = None
    language: str | None = None


class VideoInfo(BaseModel):
    path: str
    format_name: str
    duration_seconds: float
    file_size_bytes: int
    bit_rate: int | None = None
    width: int  # display width, after rotation
    height: int  # display height, after rotation
    rotation: int = 0  # 0, 90, 180 or 270
    fps: float
    is_variable_frame_rate: bool = False
    video_codec: str
    audio_tracks: list[AudioTrack] = []

    @property
    def has_audio(self) -> bool:
        return bool(self.audio_tracks)

    @property
    def audio_codec(self) -> str | None:
        return self.audio_tracks[0].codec if self.audio_tracks else None

    @property
    def orientation(self) -> str:
        if self.width == self.height:
            return "square"
        return "portrait" if self.height > self.width else "landscape"


def parse_fraction(value: str | None) -> float:
    """Turn FFprobe rates like '30000/1001' into 29.97. Returns 0.0 if unknown."""
    if not value:
        return 0.0
    try:
        if "/" in value:
            num, den = value.split("/", 1)
            den_f = float(den)
            return float(num) / den_f if den_f else 0.0
        return float(value)
    except ValueError:
        return 0.0


def _to_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _to_float(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _rotation(stream: dict[str, Any]) -> int:
    """Phones store rotation either as a tag or in a display matrix."""
    rotation = 0.0
    tags = stream.get("tags") or {}
    if "rotate" in tags:
        rotation = _to_float(tags["rotate"]) or 0.0
    for side_data in stream.get("side_data_list") or []:
        if "rotation" in side_data:
            rotation = _to_float(side_data["rotation"]) or 0.0
    return int(round(rotation / 90.0)) * 90 % 360


def run_ffprobe(path: Path) -> dict[str, Any]:
    ffprobe = find_tool("ffprobe")
    try:
        result = run_tool(
            [
                ffprobe,
                "-v",
                "error",
                "-print_format",
                "json",
                "-show_format",
                "-show_streams",
                str(path),
            ],
            timeout=120,
        )
    except subprocess.TimeoutExpired as exc:
        raise InvalidVideoError(f"FFprobe timed out reading {path.name}") from exc

    if result.returncode != 0:
        raise InvalidVideoError(
            f"Cannot read {path.name} (corrupted or unsupported): {short_error(result.stderr)}"
        )
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise InvalidVideoError(f"FFprobe returned unreadable output for {path.name}") from exc


def _main_video_stream(streams: list, path: Path) -> dict:
    video_streams = [
        s
        for s in streams
        if s.get("codec_type") == "video" and not (s.get("disposition") or {}).get("attached_pic")
    ]
    if not video_streams:
        raise InvalidVideoError(f"{path.name} has no video stream")
    return video_streams[0]


def _size_on_screen(video: dict, path: Path) -> tuple[int, int, int]:
    """(width, height as shown, rotation): a phone video turned 90 degrees swaps them."""
    coded_w = _to_int(video.get("width")) or 0
    coded_h = _to_int(video.get("height")) or 0
    if coded_w <= 0 or coded_h <= 0:
        raise InvalidVideoError(f"{path.name} has no readable resolution")
    rotation = _rotation(video)
    width, height = (coded_h, coded_w) if rotation in (90, 270) else (coded_w, coded_h)
    return width, height, rotation


def _frame_rate(video: dict) -> tuple[float, bool]:
    """(frames per second, is the frame rate variable?)"""
    real_rate = parse_fraction(video.get("r_frame_rate"))
    avg_rate = parse_fraction(video.get("avg_frame_rate"))
    fps = avg_rate or real_rate
    is_vfr = bool(real_rate and avg_rate and abs(real_rate - avg_rate) / real_rate > 0.01)
    return fps, is_vfr


def _audio_tracks(streams: list) -> list[AudioTrack]:
    audio_streams = [s for s in streams if s.get("codec_type") == "audio"]
    return [
        AudioTrack(
            index=i,
            codec=s.get("codec_name"),
            channels=_to_int(s.get("channels")),
            sample_rate=_to_int(s.get("sample_rate")),
            language=(s.get("tags") or {}).get("language"),
        )
        for i, s in enumerate(audio_streams)
    ]


def parse_probe(data: dict[str, Any], path: Path) -> VideoInfo:
    """Convert raw FFprobe JSON into a clean VideoInfo object."""
    streams = data.get("streams") or []
    fmt = data.get("format") or {}
    video = _main_video_stream(streams, path)
    duration = _to_float(fmt.get("duration")) or _to_float(video.get("duration")) or 0.0
    if duration <= 0:
        raise InvalidVideoError(f"{path.name} has no readable duration")
    width, height, rotation = _size_on_screen(video, path)
    fps, is_vfr = _frame_rate(video)
    size = _to_int(fmt.get("size"))
    if size is None:
        size = path.stat().st_size if path.exists() else 0
    return VideoInfo(
        path=str(path),
        format_name=fmt.get("format_name", "unknown"),
        duration_seconds=round(duration, 3),
        file_size_bytes=size,
        bit_rate=_to_int(fmt.get("bit_rate")),
        width=width,
        height=height,
        rotation=rotation,
        fps=round(fps, 3),
        is_variable_frame_rate=is_vfr,
        video_codec=video.get("codec_name", "unknown"),
        audio_tracks=_audio_tracks(streams),
    )


def probe_video(path: str | Path) -> VideoInfo:
    """Check the file exists and is supported, then read its metadata."""
    path = Path(path)
    if not path.is_file():
        raise InvalidVideoError(f"File not found: {path}")
    if path.suffix.lower() not in SUPPORTED_EXTENSIONS:
        allowed = ", ".join(sorted(SUPPORTED_EXTENSIONS))
        raise InvalidVideoError(f"Unsupported file type '{path.suffix}'. Allowed: {allowed}")
    if path.stat().st_size == 0:
        raise InvalidVideoError(f"{path.name} is empty (0 bytes)")
    return parse_probe(run_ffprobe(path), path)


def check_video(info: VideoInfo) -> list[str]:
    """Return friendly warnings. These do not stop processing."""
    warnings: list[str] = []
    if not info.has_audio:
        warnings.append("No audio track: speech transcription will not be possible.")
    elif len(info.audio_tracks) > 1:
        warnings.append(f"{len(info.audio_tracks)} audio tracks found; track 1 will be used.")
    if info.is_variable_frame_rate:
        warnings.append("Variable frame rate: clips will be converted to a constant frame rate.")
    if info.rotation:
        warnings.append(f"Video is rotated {info.rotation} degrees; this is handled automatically.")
    if info.duration_seconds < SHORT_VIDEO_SECONDS:
        warnings.append("Very short video: there may not be enough content for clips.")
    if info.duration_seconds > LONG_VIDEO_SECONDS:
        hours = info.duration_seconds / 3600
        warnings.append(f"Long video ({hours:.1f} h): CPU processing may take several hours.")
    if min(info.width, info.height) < 720:
        warnings.append("Low resolution (below 720p): vertical clips may look blurry.")
    return warnings
