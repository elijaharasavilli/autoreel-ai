"""Extract audio in the format speech-to-text models expect (16 kHz mono WAV)."""

import subprocess
from pathlib import Path

from autoreel.media.tools import MediaError, ensure_parent, find_tool, run_tool, short_error


def extract_audio(video_path: str | Path, output_path: str | Path, track: int = 0) -> Path:
    """Write a 16 kHz mono WAV. FFmpeg streams the file, so big videos are fine."""
    video_path = Path(video_path)
    output_path = Path(output_path)
    ensure_parent(output_path)

    # Write to a temporary name first, so a crash never leaves a half-written file.
    partial = output_path.with_name(output_path.stem + ".partial.wav")
    ffmpeg = find_tool("ffmpeg")
    args = [
        ffmpeg,
        "-y",
        "-v",
        "error",
        "-i",
        str(video_path),
        "-map",
        f"0:a:{track}",
        "-vn",
        "-ac",
        "1",
        "-ar",
        "16000",
        "-c:a",
        "pcm_s16le",
        str(partial),
    ]
    try:
        result = run_tool(args)
    except subprocess.SubprocessError as exc:
        partial.unlink(missing_ok=True)
        raise MediaError(f"Audio extraction failed: {exc}") from exc

    if result.returncode != 0:
        partial.unlink(missing_ok=True)
        raise MediaError(f"Audio extraction failed: {short_error(result.stderr)}")

    partial.replace(output_path)
    return output_path
