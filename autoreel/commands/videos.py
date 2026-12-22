"""Commands for videos: add, transcribe, plan, render, captions, covers, series."""

import argparse
import sys

from autoreel.captions.service import CaptionError, final_caption, generate_captions, get_post
from autoreel.commands.common import (
    ProgressPrinter,
    _job_mode,
    fmt_duration,
    print_clips,
    print_info,
)
from autoreel.config import get_settings
from autoreel.database import session_scope
from autoreel.ingest import ingest_video
from autoreel.media.audio import extract_audio
from autoreel.media.probe import check_video, probe_video
from autoreel.media.tools import MediaError
from autoreel.models import Clip, ClipStatus, ProcessingMode, Video
from autoreel.planning.schema import DurationRules, PlanningError
from autoreel.planning.service import latest_plan_clips, plan_clips, rules_from_settings
from autoreel.render.service import render_clips
from autoreel.render.settings import settings_from_config
from autoreel.transcription.export import format_timestamp
from autoreel.transcription.service import load_transcript, transcribe_video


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


def cmd_transcribe(args: argparse.Namespace) -> int:
    language = None if args.language == "auto" else args.language
    if language is None:  # the video's account decides (Telugu, Hindi...), else auto-detect
        from autoreel.publish.account import speech_language

        language = speech_language(args.video_id)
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

    print(f"Split style: {args.split or settings.split_style}")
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
            split_style=getattr(args, "split", None),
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
        split=None,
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


def cmd_cover(args: argparse.Namespace) -> int:
    from autoreel.render.cover import make_cover

    try:
        path = make_cover(args.clip_id)
    except MediaError as exc:
        print(f"[ERROR] {exc}")
        return 1
    print(f"Cover saved: {path}")
    return 0


def cmd_series(args: argparse.Namespace) -> int:
    from autoreel.series.service import get_series, set_series

    if args.name:
        info = set_series(args.video_id, " ".join(args.name))
        print(f"Series set: {info.name}  (#{info.hashtag}, color {info.color})")
    else:
        info = get_series(args.video_id)
        print(
            f"{info.name}  (#{info.hashtag}, color {info.color})" if info else "No series name yet."
        )
    return 0


def cmd_redo_video(args: argparse.Namespace) -> int:
    from autoreel.automation.pipeline import find_videos, redo_video

    found = find_videos(args.video)
    if not found:
        print(f"[ERROR] No video matches '{args.video}'. See: python -m autoreel.cli list")
        return 1
    if len(found) > 1 and not args.all:
        print(f"{len(found)} videos match '{args.video}':")
        for vid, name in found:
            print(f"  {vid}  {name}")
        print("Use the ID of one, or add --all to redo every one of them (oldest first).")
        return 1
    worst = 0
    for vid, name in found:
        print(f"Redoing {name} ({vid}): listening again, planning, captions... (takes a while)")
        result = redo_video(vid)
        print(("[OK] " if result.ok else "[ERROR] ") + result.message)
        worst = worst or (0 if result.ok else 1)
    return worst


def cmd_delete_video(args: argparse.Namespace) -> int:
    from autoreel.media.deletion import DeleteError, delete_video

    try:
        result = delete_video(args.video_id, everything=args.everything)
    except DeleteError as exc:
        print(f"[ERROR] {exc}")
        return 1
    what = "Removed from the app" if result.removed_record else "Files deleted (stats kept)"
    print(f"{what}. Freed {result.freed_bytes / 1024**2:.0f} MB. Reels on Instagram are untouched.")
    return 0
