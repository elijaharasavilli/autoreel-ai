"""Command line interface. Run:  python -m autoreel.cli --help"""

import argparse
import os
import sys
import time

# Hide a harmless Hugging Face warning about symlinks on Windows.
os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")

from autoreel.captions.service import CaptionError, final_caption, generate_captions, get_post
from autoreel.config import get_settings
from autoreel.database import init_db, session_scope
from autoreel.ingest import ingest_video
from autoreel.logging_setup import setup_logging
from autoreel.media.audio import extract_audio
from autoreel.media.probe import VideoInfo, check_video, probe_video
from autoreel.media.tools import MediaError
from autoreel.models import Clip, ClipStatus, Job, ProcessingMode, Video
from autoreel.planning.schema import DurationRules, PlanningError
from autoreel.planning.service import latest_plan_clips, plan_clips, rules_from_settings
from autoreel.render.service import render_clips
from autoreel.render.settings import settings_from_config
from autoreel.transcription.export import format_timestamp
from autoreel.transcription.service import load_transcript, transcribe_video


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


def cmd_transcribe(args: argparse.Namespace) -> int:
    language = None if args.language == "auto" else args.language
    print("Loading speech model (first time downloads about 460 MB)...")
    try:
        result = transcribe_video(
            args.video_id, language=language, force=args.force, on_progress=ProgressPrinter()
        )
    except KeyboardInterrupt:
        print("\nPaused. Run the same command again to continue where it stopped.")
        return 130
    print()

    t = result.transcript
    if result.from_cache:
        print("Already transcribed (use --force to redo it).")
    elif result.resumed_from:
        print(f"Resumed from {fmt_duration(result.resumed_from)} and finished.")
    print(f"  Language  : {t.language} ({t.language_probability:.0%} sure)")
    print(f"  Sentences : {len(t.sentences)}   Words: {t.word_count}")
    if t.processing_seconds and t.duration:
        speed = t.duration / t.processing_seconds
        print(f"  Time      : {fmt_duration(t.processing_seconds)} ({speed:.2f}x real time)")
    print("  Files     :")
    for path in result.files.values():
        print(f"    {path}")
    print("\nFirst sentences:")
    for s in t.sentences[:5]:
        print(f"  [{format_timestamp(s.start)[:8]}] {s.text}")
    return 0


def cmd_transcript(args: argparse.Namespace) -> int:
    t = load_transcript(args.video_id)
    sentences = t.sentences if args.limit <= 0 else t.sentences[: args.limit]
    for s in sentences:
        print(f"[{format_timestamp(s.start)[:8]} - {format_timestamp(s.end)[:8]}] {s.text}")
    if len(sentences) < len(t.sentences):
        print(f"... {len(t.sentences) - len(sentences)} more (use --limit 0 to show all)")
    return 0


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


def cmd_plan(args: argparse.Namespace) -> int:
    settings = get_settings()
    mode = ProcessingMode(args.mode) if args.mode else _job_mode(args.video_id)
    base = rules_from_settings(settings)
    try:
        rules = DurationRules(
            min_seconds=args.min or base.min_seconds,
            preferred_seconds=args.preferred or base.preferred_seconds,
            max_seconds=args.max or base.max_seconds,
            hard_max_seconds=base.hard_max_seconds,
        )
    except ValueError as exc:
        print(f"[ERROR] {exc}")
        return 1

    print(
        f"Planning clips (mode: {mode.value}, {rules.min_seconds:.0f}-{rules.max_seconds:.0f}s, "
        f"preferred {rules.preferred_seconds:.0f}s)"
    )
    try:
        result = plan_clips(
            args.video_id,
            mode,
            rules=rules,
            max_clips=args.max_clips,
            use_llm=not args.no_llm,
            use_scenes=not args.no_scenes,
            on_status=lambda msg: print("  " + msg),
        )
    except PlanningError as exc:
        print(f"[ERROR] {exc}")
        return 1

    for warning in result.warnings:
        print(f"  [WARN] {warning}")
    print(
        f"\n{len(result.clips)} clips planned (topics: {result.embedder}, "
        f"titles: {result.llm_model or 'simple rules'})"
    )
    print_clips(result.clips, details=args.details)
    print("\nApprove or reject with: python -m autoreel.cli clip-status <clip_id> approved")
    return 0


def cmd_clips(args: argparse.Namespace) -> int:
    plan, clips = latest_plan_clips(args.video_id)
    if plan is None:
        print(f"No clip plan yet. Run: python -m autoreel.cli plan {args.video_id}")
        return 1
    print(f"Plan {plan.id} (mode: {plan.mode.value}, {len(clips)} clips)")
    print_clips(clips, details=args.details)
    return 0


def cmd_clip_status(args: argparse.Namespace) -> int:
    with session_scope() as session:
        clip = session.get(Clip, args.clip_id)
        if clip is None:
            print(f"No clip with ID {args.clip_id}")
            return 1
        clip.status = ClipStatus(args.status)
        print(f"Clip '{clip.title}' is now {clip.status.value}.")
    return 0


def cmd_render(args: argparse.Namespace) -> int:
    rs = settings_from_config(
        layout=args.layout,
        theme=args.theme,
        show_hook=False if args.no_hook else None,
        preset=args.preset,
    )
    print(f"Rendering {rs.width}x{rs.height} (layout: {rs.layout}, subtitles: {rs.theme})")

    def progress(index: int, total: int, title: str, fraction: float) -> None:
        line = f"  [{index}/{total}] {title[:45]}  {fraction * 100:5.1f}%"
        sys.stdout.write("\r" + line.ljust(75))
        sys.stdout.flush()

    try:
        results = render_clips(
            args.video_id,
            rs,
            clip_ids=args.clip or None,
            include_all=args.all,
            force=args.force,
            on_progress=progress,
        )
    except KeyboardInterrupt:
        print("\nStopped. Finished clips are kept; run again to continue.")
        return 130
    print()

    for r in results:
        mark = {"done": "OK  ", "skipped": "SKIP", "failed": "FAIL"}[r.status]
        print(f"[{mark}] {r.title}")
        if r.output_path:
            print(f"       {r.output_path}")
        for check in r.checks:
            print(f"       [WARN] {check}")
        if r.error:
            print(f"       [ERROR] {r.error}")
    done = sum(r.status != "failed" for r in results)
    print(f"\n{done}/{len(results)} clips ready in data\\outputs\\{args.video_id}")
    return 0 if done == len(results) else 1


def cmd_process(args: argparse.Namespace) -> int:
    """Transcribe, then plan: everything up to the review step."""
    transcribe_args = argparse.Namespace(
        video_id=args.video_id, language=args.language, force=False
    )
    code = cmd_transcribe(transcribe_args)
    if code != 0:
        return code
    print()
    plan_args = argparse.Namespace(
        video_id=args.video_id,
        mode=args.mode,
        min=args.min,
        preferred=args.preferred,
        max=args.max,
        max_clips=None,
        no_llm=args.no_llm,
        no_scenes=False,
        details=False,
    )
    return cmd_plan(plan_args)


def cmd_captions(args: argparse.Namespace) -> int:
    try:
        results = generate_captions(
            args.video_id,
            include_all=args.all,
            use_llm=not args.no_llm,
            force=args.force,
            on_status=lambda msg: print("  " + msg),
        )
    except CaptionError as exc:
        print(f"[ERROR] {exc}")
        return 1
    for r in results:
        mark = "NEW " if r.status == "created" else "KEPT"
        print(f"[{mark}] {r.title}  ({r.clip_id})")
        for flag in r.flags:
            print(f"       [CHECK] {flag}")
    print("\nSee a caption with: python -m autoreel.cli post-text <clip_id>")
    return 0


def cmd_post_text(args: argparse.Namespace) -> int:
    post = get_post(args.clip_id)
    if post is None:
        print("No caption for this clip yet. Run the 'captions' command first.")
        return 1
    print(final_caption(post))
    print(f"\n[category: {post.category} | cover text: {post.thumbnail_text}]")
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

    p = sub.add_parser("transcribe", help="turn speech into timestamped text")
    p.add_argument("video_id")
    p.add_argument(
        "--language",
        default="auto",
        help="auto (detect), en (English), te (Telugu), hi (Hindi), ...",
    )
    p.add_argument("--force", action="store_true", help="transcribe again even if done before")
    p.set_defaults(func=cmd_transcribe)

    p = sub.add_parser("transcript", help="show a finished transcript")
    p.add_argument("video_id")
    p.add_argument("--limit", type=int, default=20, help="sentences to show (0 = all)")
    p.set_defaults(func=cmd_transcript)

    p = sub.add_parser("plan", help="find the best clips in a transcribed video")
    p.add_argument("video_id")
    p.add_argument("--mode", choices=[m.value for m in ProcessingMode], help="default: job mode")
    p.add_argument("--min", type=float, help="shortest clip in seconds")
    p.add_argument("--preferred", type=float, help="ideal clip length in seconds")
    p.add_argument("--max", type=float, help="longest clip in seconds")
    p.add_argument("--max-clips", type=int, help="how many highlights to pick")
    p.add_argument("--no-llm", action="store_true", help="skip AI titles (faster)")
    p.add_argument("--no-scenes", action="store_true", help="skip visual scene detection")
    p.add_argument("--details", action="store_true", help="show score explanations")
    p.set_defaults(func=cmd_plan)

    p = sub.add_parser("clips", help="show the latest clip plan")
    p.add_argument("video_id")
    p.add_argument("--details", action="store_true")
    p.set_defaults(func=cmd_clips)

    p = sub.add_parser("clip-status", help="approve or reject a planned clip")
    p.add_argument("clip_id")
    p.add_argument("status", choices=[s.value for s in ClipStatus])
    p.set_defaults(func=cmd_clip_status)

    p = sub.add_parser("render", help="make vertical MP4 files from planned clips")
    p.add_argument("video_id")
    p.add_argument("--all", action="store_true", help="render every clip, not only approved")
    p.add_argument("--clip", action="append", help="render this clip ID (can repeat)")
    p.add_argument("--layout", choices=["blur", "crop", "fit"])
    p.add_argument("--theme", choices=["bold", "boxed", "minimal", "none"])
    p.add_argument("--preset", help="x264 speed: ultrafast, veryfast, fast, medium")
    p.add_argument("--no-hook", action="store_true", help="do not show the hook text")
    p.add_argument("--force", action="store_true", help="render again even if done")
    p.set_defaults(func=cmd_render)

    p = sub.add_parser("process", help="transcribe and plan in one go")
    p.add_argument("video_id")
    p.add_argument("--language", default="auto")
    p.add_argument("--mode", choices=[m.value for m in ProcessingMode])
    p.add_argument("--min", type=float)
    p.add_argument("--preferred", type=float)
    p.add_argument("--max", type=float)
    p.add_argument("--no-llm", action="store_true")
    p.set_defaults(func=cmd_process)

    p = sub.add_parser("captions", help="write Instagram captions and hashtags")
    p.add_argument("video_id")
    p.add_argument("--all", action="store_true", help="every clip, not only approved")
    p.add_argument("--no-llm", action="store_true", help="simple captions without AI")
    p.add_argument("--force", action="store_true", help="rewrite (your own edits are kept)")
    p.set_defaults(func=cmd_captions)

    p = sub.add_parser("post-text", help="show the full caption that will be posted")
    p.add_argument("clip_id")
    p.set_defaults(func=cmd_post_text)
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
