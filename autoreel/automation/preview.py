"""A small, quick preview of one part, to watch on Telegram before you approve it.

It is only the cut, straight from your video: no cover, frame or AutoReel subtitles, so it is
ready in seconds. The real Reel is made later, in full quality.
"""

from pathlib import Path

from autoreel.config import Settings, get_settings
from autoreel.database import session_scope
from autoreel.media.tools import MediaError, find_tool, run_tool, short_error
from autoreel.models import Clip, Video

MAX_SECONDS = 180  # a bot can send at most 50 MB
MAX_BYTES = 49 * 1000 * 1000


def make_preview(clip_id: str, settings: Settings | None = None) -> Path:
    settings = settings or get_settings()
    with session_scope() as session:
        clip = session.get(Clip, clip_id)
        video = session.get(Video, clip.video_id) if clip else None
        if clip is None or video is None:
            raise MediaError("This part does not exist any more.")
        source, start = Path(video.stored_path), clip.start
        seconds = min(clip.end - clip.start, MAX_SECONDS)
    if not source.is_file():
        raise MediaError("The full video is not on the laptop any more.")
    folder = settings.work_dir / "previews"
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f"{clip_id}.mp4"
    result = run_tool(
        [
            find_tool("ffmpeg"), "-y", "-v", "error",
            "-ss", f"{start:.3f}", "-t", f"{seconds:.3f}", "-i", str(source),
            "-vf", "scale=640:640:force_original_aspect_ratio=decrease:force_divisible_by=2",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "30",
            "-maxrate", "1200k", "-bufsize", "2400k", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "64k", "-ac", "1", "-movflags", "+faststart", str(target),
        ],
        timeout=900,
    )  # fmt: skip
    if result.returncode != 0 or not target.exists():
        target.unlink(missing_ok=True)
        raise MediaError(f"Could not make the preview: {short_error(result.stderr)}")
    if target.stat().st_size > MAX_BYTES:
        target.unlink()
        raise MediaError("The preview is too big for Telegram. Watch it in the dashboard.")
    return target
