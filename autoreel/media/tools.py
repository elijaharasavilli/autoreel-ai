"""Find and run FFmpeg tools safely."""

import shutil
import subprocess
from pathlib import Path


class MediaError(Exception):
    """Base error for anything video/audio related."""


class FFmpegNotFoundError(MediaError):
    """ffmpeg or ffprobe is not installed or not on PATH."""


class InvalidVideoError(MediaError):
    """The file is missing, unsupported, corrupted, or has no video."""


def find_tool(name: str) -> str:
    path = shutil.which(name)
    if path is None:
        raise FFmpegNotFoundError(f"'{name}' not found. Install FFmpeg and reopen PowerShell.")
    return path


# On Windows, programs started from a background app (no console) would each open
# their own black console window. This flag keeps FFmpeg & co. invisible.
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def run_tool(args: list[str], timeout: float | None = None) -> subprocess.CompletedProcess[str]:
    """Run a command and capture its output as text (never crashes on odd characters)."""
    return subprocess.run(
        args,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        creationflags=NO_WINDOW,
    )


def short_error(stderr: str, limit: int = 300) -> str:
    text = " ".join(stderr.split())
    return text[:limit] if text else "no details"


def ensure_parent(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
