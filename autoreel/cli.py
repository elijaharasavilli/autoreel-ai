"""Command line interface. Run:  python -m autoreel.cli --help"""

import argparse
import sys

from autoreel.config import get_settings
from autoreel.database import init_db, session_scope
from autoreel.ingest import ingest_video
from autoreel.logging_setup import setup_logging
from autoreel.media.audio import extract_audio
from autoreel.media.probe import VideoInfo, check_video, probe_video
from autoreel.media.tools import MediaError
from autoreel.models import ProcessingMode, Video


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


def cmd_probe(args: argparse.Namespace) -> int:
    info = probe_video(args.path)
    print(f"Video: {args.path}")
    print_info(info, check_video(info))
    return 0


def cmd_ingest(args: argparse.Namespace) -> int:
    mode = ProcessingMode(args.mode)
    result = ingest_video(args.path, mode=mode, copy=not args.no_copy)
    print("Video added!")
    print(f"  Video ID   : {result.video_id}")
    print(f"  Job ID     : {result.job_id} (mode: {mode.value}, status: pending)")
    print(f"  Stored at  : {result.stored_path}")
    print_info(result.info, result.warnings)
    return 0


def cmd_list(_args: argparse.Namespace) -> int:
    with session_scope() as session:
        videos = session.query(Video).order_by(Video.created_at.desc()).all()
        if not videos:
            print("No videos yet. Add one with: python -m autoreel.cli ingest <path>")
            return 0
        for v in videos:
            jobs = ", ".join(f"{j.mode.value}:{j.status.value}" for j in v.jobs) or "no jobs"
            print(
                f"{v.id}  {fmt_duration(v.duration_seconds or 0)}  {v.original_filename}  [{jobs}]"
            )
    return 0


def cmd_extract_audio(args: argparse.Namespace) -> int:
    with session_scope() as session:
        video = session.get(Video, args.video_id)
        if video is None:
            print(f"No video with ID {args.video_id}. See: python -m autoreel.cli list")
            return 1
        if not video.has_audio:
            print("This video has no audio track.")
            return 1
        stored_path = video.stored_path

    output = get_settings().work_dir / args.video_id / "audio.wav"
    print("Extracting audio (this can take a while for long videos)...")
    extract_audio(stored_path, output)
    print(f"Done: {output}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="autoreel", description="AutoReel AI command line")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("probe", help="show video details without saving anything")
    p.add_argument("path")
    p.set_defaults(func=cmd_probe)

    p = sub.add_parser("ingest", help="add a video and create a processing job")
    p.add_argument("path")
    p.add_argument(
        "--mode",
        choices=[m.value for m in ProcessingMode],
        default=ProcessingMode.HYBRID.value,
        help="sequential = story parts, highlights = best moments, hybrid = both",
    )
    p.add_argument("--no-copy", action="store_true", help="use the original file (saves space)")
    p.set_defaults(func=cmd_ingest)

    p = sub.add_parser("list", help="list added videos and their jobs")
    p.set_defaults(func=cmd_list)

    p = sub.add_parser("extract-audio", help="save 16 kHz mono audio for transcription")
    p.add_argument("video_id")
    p.set_defaults(func=cmd_extract_audio)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    setup_logging()
    init_db()
    try:
        return args.func(args)
    except MediaError as exc:
        print(f"[ERROR] {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
