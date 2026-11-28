"""Build and run the FFmpeg command that produces one vertical clip."""

import subprocess
from collections.abc import Callable
from pathlib import Path

from autoreel.media.tools import NO_WINDOW, MediaError, find_tool
from autoreel.render.settings import RenderSettings

FADE_IN = 0.25
FADE_OUT = 0.4
SUBTITLE_FILE = "subs.ass"  # FFmpeg runs inside the clip folder, so no Windows path escaping


def video_filters(rs: RenderSettings, duration: float, with_subtitles: bool) -> str:
    w, h, fps = rs.width, rs.height, rs.fps
    if rs.layout == "crop":
        chain = (
            f"[0:v]fps={fps},scale={w}:{h}:force_original_aspect_ratio=increase,"
            f"crop={w}:{h},setsar=1[base]"
        )
    elif rs.layout == "fit":
        chain = (
            f"[0:v]fps={fps},scale={w}:{h}:force_original_aspect_ratio=decrease,"
            f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:black,setsar=1[base]"
        )
    else:  # blur: the video sits in the middle, a soft blurred copy fills the rest
        sw, sh = max(w // 4 // 2 * 2, 2), max(h // 4 // 2 * 2, 2)
        chain = (
            f"[0:v]fps={fps},split=2[bgsrc][fgsrc];"
            f"[bgsrc]scale={sw}:{sh}:force_original_aspect_ratio=increase,crop={sw}:{sh},"
            f"boxblur=12:2,scale={w}:{h},eq=brightness=-0.08[bg];"
            f"[fgsrc]scale={w}:{h}:force_original_aspect_ratio=decrease[fg];"
            f"[bg][fg]overlay=(W-w)/2:(H-h)/2,setsar=1[base]"
        )

    steps = []
    if with_subtitles:
        steps.append(f"subtitles={SUBTITLE_FILE}")
    if rs.fades and duration > 2:
        steps.append(f"fade=t=in:st=0:d={FADE_IN}")
        steps.append(f"fade=t=out:st={duration - FADE_OUT:.3f}:d={FADE_OUT}")
    steps.append("format=yuv420p")
    return f"{chain};[base]{','.join(steps)}[v]"


def audio_filters(rs: RenderSettings, duration: float) -> str:
    steps = []
    if rs.normalize_audio:
        steps.append("loudnorm=I=-14:TP=-1.5:LRA=11")
    steps.append("aresample=48000")
    if rs.fades and duration > 2:
        steps.append(f"afade=t=in:st=0:d={FADE_IN}")
        steps.append(f"afade=t=out:st={duration - FADE_OUT:.3f}:d={FADE_OUT}")
    return f"[0:a]{','.join(steps)}[a]"


def build_command(
    source: Path,
    output: Path,
    start: float,
    duration: float,
    rs: RenderSettings,
    with_subtitles: bool,
) -> list[str]:
    graph = video_filters(rs, duration, with_subtitles) + ";" + audio_filters(rs, duration)
    return [
        find_tool("ffmpeg"),
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-nostats",
        "-progress",
        "pipe:1",
        "-ss",
        f"{start:.3f}",  # seeking before -i is fast and frame-accurate when re-encoding
        "-t",
        f"{duration:.3f}",
        "-i",
        str(source),
        "-filter_complex",
        graph,
        "-map",
        "[v]",
        "-map",
        "[a]",
        "-c:v",
        "libx264",
        "-preset",
        rs.preset,
        "-crf",
        str(rs.crf),
        "-profile:v",
        "high",
        "-r",
        str(rs.fps),
        "-c:a",
        "aac",
        "-b:a",
        "160k",
        "-ar",
        "48000",
        "-movflags",
        "+faststart",  # lets the video start playing before it fully downloads
        str(output),
    ]


def run_render(
    command: list[str],
    workdir: Path,
    duration: float,
    on_progress: Callable[[float], None] | None = None,
) -> None:
    """Run FFmpeg, reporting progress from its -progress output."""
    process = subprocess.Popen(
        command,
        cwd=workdir,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=NO_WINDOW,
    )
    assert process.stdout is not None
    try:
        for line in process.stdout:
            if line.startswith("out_time_us=") or line.startswith("out_time_ms="):
                try:
                    seconds = int(line.split("=", 1)[1]) / 1_000_000
                except ValueError:
                    continue
                if on_progress and duration > 0:
                    on_progress(min(max(seconds / duration, 0.0), 1.0))
        stderr = process.stderr.read() if process.stderr else ""
        code = process.wait()
    except BaseException:
        process.kill()
        process.wait()
        raise
    if code != 0:
        raise MediaError(f"FFmpeg failed: {' '.join(stderr.split())[:400] or 'unknown error'}")
