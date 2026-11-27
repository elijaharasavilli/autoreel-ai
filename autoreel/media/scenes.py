"""Find hard visual cuts with FFmpeg's built-in scene filter (no extra libraries)."""

import re
from pathlib import Path

from autoreel.media.tools import MediaError, find_tool, run_tool, short_error

_PTS = re.compile(r"pts_time:\s*([0-9.]+)")


def detect_scenes(video_path: str | Path, threshold: float = 0.35) -> list[float]:
    """Return times (seconds) where the picture changes sharply.

    Frames are shrunk to 160 px wide first, which makes this fast enough
    for long videos on a laptop CPU.
    """
    ffmpeg = find_tool("ffmpeg")
    result = run_tool(
        [
            ffmpeg,
            "-hide_banner",
            "-loglevel",
            "info",
            "-i",
            str(video_path),
            "-an",
            "-vf",
            f"scale=160:-2,select='gt(scene,{threshold})',showinfo",
            "-f",
            "null",
            "-",
        ]
    )
    if result.returncode != 0:
        raise MediaError(f"Scene detection failed: {short_error(result.stderr)}")
    times = sorted({round(float(t), 3) for t in _PTS.findall(result.stderr)})
    return times
