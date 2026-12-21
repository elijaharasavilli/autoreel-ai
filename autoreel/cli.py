"""Command line interface. Run:  python -m autoreel.cli --help"""

import argparse
import os
import sys
import time
from pathlib import Path

# Hide a harmless Hugging Face warning about symlinks on Windows.
os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")

from autoreel.analytics.collector import collect_metrics
from autoreel.analytics.report import build_report
from autoreel.automation.autopilot import Autopilot, status_text
from autoreel.automation.state import update_state
from autoreel.automation.telegram import TelegramBot, TelegramError, setup_chat
from autoreel.automation.weekly import build_weekly_text, save_weekly_report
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
from autoreel.publish.account import connect, get_client, load_account
from autoreel.publish.instagram import InstagramError
from autoreel.publish.publisher import dry_run_report, publish_post
from autoreel.publish.scheduler import (
    ScheduleError,
    as_local,
    cancel_post,
    list_queue,
    reschedule_post,
    schedule_clips,
)
from autoreel.publish.tunnel import TunnelError, public_url_for
from autoreel.publish.worker import worker_loop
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


def _parse_local_time(text: str):
    from datetime import datetime

    try:
        return datetime.strptime(text, "%Y-%m-%d %H:%M").astimezone()
    except ValueError as exc:
        raise ScheduleError('Use the format "YYYY-MM-DD HH:MM", e.g. "2026-11-28 18:00"') from exc


def cmd_ig_connect(args: argparse.Namespace) -> int:
    try:
        account = connect(args.token, args.account_id)
        client, _ = get_client()
        used, total = client.publishing_limit(account.user_id)
    except InstagramError as exc:
        print(f"[ERROR] {exc}")
        return 1
    print(f"Connected to @{account.username} (account ID {account.user_id})")
    print(f"Posts published through the API in the last 24 h: {used}/{total}")
    return 0


def cmd_accounts(args: argparse.Namespace) -> int:
    from autoreel.publish.account import LANGUAGES, list_accounts

    accounts = list_accounts()
    if not accounts:
        print("No Instagram account yet. Run: python -m autoreel.cli ig-connect")
        return 1
    settings = get_settings()
    for i, a in enumerate(accounts):
        default = "  (default)" if i == 0 else ""
        writes = LANGUAGES.get(a.writes_in, a.writes_in)
        print(f"{a.key:<10} {a.platform_name}: @{a.username or '?'}{default}")
        print(f"           videos: {LANGUAGES.get(a.language, a.language)}, captions: {writes}")
        if a.clip_max_seconds:
            shape = "original shape" if a.layout == "original" else (a.layout or "default look")
            print(
                f"           parts: {a.clip_min_seconds / 60:g}-{a.clip_max_seconds / 60:g} "
                f"minutes, {shape}"
            )
        if a.is_youtube:
            print(f"           uploads as: {a.youtube_privacy(settings)}")
        print(
            f"           times: {a.times(settings)}  (max {a.daily_max(settings)}/day, "
            f"{a.series_daily_max(settings)} per series)"
        )
        folder = settings.inbox_dir / a.key
        print(f"           inbox: {folder}")
    print("\nVideos copied into an account's inbox folder are posted to that account.")
    return 0


def cmd_account_add(args: argparse.Namespace) -> int:
    from autoreel.publish.account import connect

    try:
        account = connect(
            args.token,
            args.ig_id,
            key=args.key.lower(),
            label=args.label or args.key.title(),
            language=args.language,
            caption_language=args.caption_language,
            publish_times=args.times,
            max_per_day=args.max_per_day,
            per_series_per_day=args.per_series,
        )
        client, _ = get_client(account=account)
        used, total = client.publishing_limit(account.user_id)
    except InstagramError as exc:
        print(f"[ERROR] {exc}")
        return 1
    folder = get_settings().inbox_dir / account.key
    folder.mkdir(parents=True, exist_ok=True)
    print(f"Saved account '{account.key}': @{account.username} (ID {account.user_id})")
    print(f"Posts through the API in the last 24 h: {used}/{total}")
    print(f"Drop its videos into: {folder}")
    print("Restart Autopilot so it starts posting for this account.")
    return 0


def cmd_youtube_connect(args: argparse.Namespace) -> int:
    from autoreel.publish.account import connect_youtube
    from autoreel.publish.youtube import YouTubeError

    def minutes(value: float) -> float:
        return round(value * 60, 1) if value else 0.0

    try:
        account = connect_youtube(
            args.key.lower(),
            label=args.label or args.key.replace("-", " ").title(),
            language=args.language,
            caption_language=args.caption_language,
            publish_times=args.times,
            max_per_day=args.max_per_day,
            per_series_per_day=args.per_series,
            privacy=args.privacy,
            clip_min_seconds=minutes(args.min_minutes),
            clip_preferred_seconds=minutes(args.preferred_minutes),
            clip_max_seconds=minutes(args.max_minutes),
        )
    except (YouTubeError, InstagramError) as exc:
        print(f"[ERROR] {exc}")
        return 1
    settings = get_settings()
    folder = settings.inbox_dir / account.key
    folder.mkdir(parents=True, exist_ok=True)
    title = account.extra.get("channel_title") or account.username
    print(f"Connected YouTube channel '{title}' as '{account.key}' (ID {account.user_id})")
    print(
        f"Parts: {account.clip_min_seconds / 60:g}-{account.clip_max_seconds / 60:g} minutes, "
        f"original shape. Posting at {account.times(settings)} "
        f"(max {account.daily_max(settings)}/day). Uploaded as: "
        f"{account.youtube_privacy(settings)}."
    )
    print(f"Drop its videos into: {folder}")
    if settings.relay_host:
        print("Run relay-setup so the cloud server can post to this channel too.")
    print("Restart Autopilot so it starts posting to this channel.")
    return 0


def cmd_account_swap(args: argparse.Namespace) -> int:
    from autoreel.publish.account import swap_accounts
    from autoreel.relay.handover import relay_enabled

    try:
        lines = swap_accounts(args.first.lower(), args.second.lower())
    except InstagramError as exc:
        print(f"[ERROR] {exc}")
        return 1
    for line in lines:
        print(line)
    settings = get_settings()
    if relay_enabled(settings):
        from autoreel.relay.handover import handover, push_config

        try:
            push_config(settings)
            sent = handover(settings)
            print(f"Cloud server updated ({len(sent.updated)} waiting part(s) re-sent).")
        except Exception as exc:
            print(f"[WARN] Could not reach the cloud server now ({exc}).")
            print("       Run later: python -m autoreel.cli relay-setup")
    print("Done. Check with: python -m autoreel.cli accounts")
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


def cmd_account_remove(args: argparse.Namespace) -> int:
    from autoreel.publish.account import get_account, remove_account

    if get_account(args.key) is None:
        print(f"[ERROR] No account called '{args.key}'.")
        return 1
    remove_account(args.key)
    print(f"Removed '{args.key}'. Its videos now use the default account; nothing was deleted.")
    return 0


def cmd_video_account(args: argparse.Namespace) -> int:
    from autoreel.publish.account import account_for_video, set_video_account

    if not args.key:
        account = account_for_video(args.video_id)
        print(f"{account.key} (@{account.username})" if account else "No account connected.")
        return 0
    try:
        account = set_video_account(args.video_id, args.key)
    except InstagramError as exc:
        print(f"[ERROR] {exc}")
        return 1
    print(f"This video's parts will be posted to {account.name} (@{account.username}).")
    print("Already scheduled parts: run 'rearrange' so they get this account's times.")
    return 0


def cmd_relay_setup(args: argparse.Namespace) -> int:
    from autoreel.relay.handover import push_config
    from autoreel.relay.transport import RelayError, transport_from_settings

    settings = get_settings()
    try:
        transport = transport_from_settings(settings)
        print(f"Connecting to {settings.relay_host} ...")
        out = transport.run(
            "python3 --version; command -v cloudflared >/dev/null && echo cloudflared-ok "
            "|| echo cloudflared-missing; systemctl is-active autoreel-relay 2>/dev/null || true"
        )
        print(out.strip())
        push_config(settings, transport)
    except RelayError as exc:
        print(f"[ERROR] {exc}")
        return 1
    print("Sent accounts and Telegram settings to the server (only you can read them there).")
    if "cloudflared-missing" in out:
        print("[WARN] cloudflared is not installed on the server: run the install script there.")
    print("Run this again whenever you add an account or change a token.")
    return 0


def cmd_relay_sync(args: argparse.Namespace) -> int:
    from autoreel.relay.handover import handover, sync_results
    from autoreel.relay.transport import RelayError

    try:
        synced = sync_results()
        for title in synced.published:
            print(f"[POSTED BY SERVER] {title}")
        for title in synced.failed:
            print(f"[FAILED ON SERVER] {title}")
        print("Sending parts due soon (rendering them first if needed)...")
        result = handover()
    except RelayError as exc:
        print(f"[ERROR] {exc}")
        return 1
    for title in result.sent:
        print(f"[SENT] {title}")
    for title in result.updated:
        print(f"[UPDATED] {title}")
    for title in result.cancelled:
        print(f"[CANCELLED] {title}")
    for title in result.waiting[:5]:
        print(f"[LATER] {title}")
    for error in result.errors:
        print(f"[ERROR] {error}")
    return 1 if result.errors else 0


def cmd_relay_status(args: argparse.Namespace) -> int:
    import json as _json

    from autoreel.relay.handover import relay_status_line
    from autoreel.relay.transport import RelayError, transport_from_settings

    settings = get_settings()
    if not settings.relay_host:
        print("No cloud server set up (AUTOREEL_RELAY_HOST is empty).")
        return 1
    print(relay_status_line(settings))
    try:
        text = transport_from_settings(settings).get_text("results.json")
    except RelayError as exc:
        print(f"[ERROR] {exc}")
        return 1
    if not text:
        print("The server has not posted anything yet.")
        return 0
    data = _json.loads(text)
    counts: dict[str, int] = {}
    for job in data.get("jobs", {}).values():
        counts[job.get("status", "?")] = counts.get(job.get("status", "?"), 0) + 1
    print(f"Server last active: {data.get('updated_at', '?')}")
    print("Posts on the server: " + ", ".join(f"{n} {k}" for k, n in sorted(counts.items())))
    return 0


def cmd_tunnel_test(args: argparse.Namespace) -> int:
    import urllib.request

    path = Path(args.file)
    if not path.exists():
        print(f"[ERROR] File not found: {path}")
        return 1
    print("Starting a temporary public link (10-30 seconds)...")
    try:
        with public_url_for(path, get_settings().cloudflared_path) as url:
            with urllib.request.urlopen(url, timeout=60) as response:
                size = len(response.read())
            print(f"Public link worked: downloaded {size} of {path.stat().st_size} bytes.")
    except (TunnelError, OSError) as exc:
        print(f"[ERROR] {exc}")
        return 1
    print("The link is closed again. Publishing will work the same way.")
    return 0


def cmd_schedule(args: argparse.Namespace) -> int:
    try:
        start = _parse_local_time(args.at) if args.at else None
        outcomes = schedule_clips(args.video_id, clip_ids=args.clip or None, start_at=start)
    except ScheduleError as exc:
        print(f"[ERROR] {exc}")
        return 1
    for o in outcomes:
        if o.post_id:
            print(f"[QUEUED] {o.when:%a %d %b %H:%M}  {o.title}")
        else:
            print(f"[SKIP]   {o.title}  ({o.skipped_reason})")
    print("\nKeep the worker running to post on time: python -m autoreel.cli worker")
    return 0


def cmd_queue(args: argparse.Namespace) -> int:
    posts = list_queue(include_done=not args.waiting)
    if not posts:
        print("The queue is empty.")
        return 0
    for p in posts:
        when = as_local(p.published_at or p.scheduled_at)
        print(f"{when:%a %d %b %H:%M}  [{p.status.value:<10}] {p.title[:50]}  ({p.id})")
        if p.permalink:
            print(f"      {p.permalink}")
        if p.last_error and p.status.value != "published":
            print(f"      note: {p.last_error[:150]}")
    return 0


def cmd_cancel(args: argparse.Namespace) -> int:
    try:
        cancel_post(args.post_id)
    except ScheduleError as exc:
        print(f"[ERROR] {exc}")
        return 1
    print("Cancelled.")
    return 0


def cmd_reschedule(args: argparse.Namespace) -> int:
    try:
        reschedule_post(args.post_id, _parse_local_time(args.at))
    except ScheduleError as exc:
        print(f"[ERROR] {exc}")
        return 1
    print(f"Moved to {args.at}.")
    return 0


def cmd_publish_now(args: argparse.Namespace) -> int:
    from datetime import datetime

    from autoreel.publish.youtube import YouTubeError

    try:
        from autoreel.publish.account import account_for_post

        reschedule_post(args.post_id, datetime.now().astimezone())
        target = account_for_post(args.post_id)
        if target is not None and target.is_youtube:
            from autoreel.publish.account import youtube_client
            from autoreel.publish.publisher import publish_youtube_post

            print("Uploading to YouTube now (long videos take a while)...")
            result = publish_youtube_post(args.post_id, youtube_client(target), target)
            print(f"[{result.status.upper()}] {result.title} {result.permalink or result.message}")
            if result.story:
                print(result.story)
            return 0 if result.status == "published" else 1
        client, account = get_client(account=target)
    except (ScheduleError, InstagramError, YouTubeError) as exc:
        print(f"[ERROR] {exc}")
        return 1
    from autoreel.automation.telegram import Notifier

    notify = Notifier.from_settings()
    print("Publishing now (Instagram needs 1-5 minutes to process the video)...")
    notify.send("Publishing now (started from the computer)...")
    result = publish_post(args.post_id, client, account.user_id)
    if result.status == "published":
        extra = f"\nStory: {result.story}" if result.story else ""
        extra += f"\nComment: {result.comment}" if result.comment else ""
        notify.send(f"Posted: {result.title}\n{result.permalink or ''}{extra}")
    else:
        notify.send(f"Could not post: {result.title}\n{result.message[:300]}")
    print(f"[{result.status.upper()}] {result.title} {result.permalink or result.message}")
    if result.story:
        print(f"Story: {result.story}")
    return 0 if result.status == "published" else 1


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


def cmd_take_down(args: argparse.Namespace) -> int:
    from autoreel.publish.account import get_client
    from autoreel.publish.drafts import take_down

    answer = input("Delete this Reel from Instagram and keep it as a draft? Type yes: ")
    if answer.strip().lower() != "yes":
        print("Nothing deleted.")
        return 1
    try:
        from autoreel.publish.account import account_for_post

        client, _ = get_client(account=account_for_post(args.post_id))
        outcome = take_down(client, args.post_id)
    except InstagramError as exc:
        print(f"[ERROR] {exc}")
        return 1
    print(f"Deleted {outcome.title}; saved as a draft. " + "; ".join(outcome.notes))
    print("Post it again with: python -m autoreel.cli repost " + args.post_id)
    return 0


def cmd_rearrange(args: argparse.Namespace) -> int:
    from datetime import date as _date

    from autoreel.publish.scheduler import rearrange_waiting

    start = _date.fromisoformat(args.start) if args.start else None
    results = rearrange_waiting(start)
    if not results:
        print("Nothing waiting to be posted.")
        return 0
    for title, when in results:
        print(f"{when:%a %d %b %H:%M}  {title}")
    print(f"{len(results)} post(s) rearranged. Published posts were not touched.")
    return 0


def cmd_repost(args: argparse.Namespace) -> int:
    from autoreel.publish.publisher import repost

    try:
        repost(args.post_id)
    except InstagramError as exc:
        print(f"[ERROR] {exc}")
        return 1
    print("Back in the queue. It will be rendered again and posted at the next check.")
    print("Run 'publish-now' with the same ID to post it right away.")
    return 0


def cmd_worker(args: argparse.Namespace) -> int:
    if args.dry_run:
        results = dry_run_report()
        if not results:
            print("Nothing is due right now.")
        for r in results:
            print(f"[{r.status.upper()}] {r.title}: {r.message}")
        return 0
    if load_account() is None:
        print("[ERROR] Instagram is not connected. Run: python -m autoreel.cli ig-connect")
        return 1
    try:
        worker_loop(interval=args.interval, once=args.once, printer=lambda m: print(m, flush=True))
    except KeyboardInterrupt:
        print("\nWorker stopped.")
    return 0


def cmd_analytics_collect(args: argparse.Namespace) -> int:
    from autoreel.publish.account import list_accounts

    accounts = list_accounts()
    if not accounts:
        print("[ERROR] Instagram is not connected. Run: python -m autoreel.cli ig-connect")
        return 1
    for account in accounts:
        if account.is_youtube:
            continue  # numbers are collected for Instagram only (for now)
        try:
            client, _ = get_client(account=account)
        except InstagramError as exc:
            print(f"[ERROR] {account.name}: {exc}")
            continue
        result = collect_metrics(client, force=args.force, account_key=account.key)
        print(
            f"{account.name}: updated {result.collected} Reel(s), "
            f"skipped {result.skipped} (checked recently)."
        )
        for problem in result.failed:
            print(f"  [WARN] {problem}")
    return 0


def cmd_analytics(args: argparse.Namespace) -> int:
    report = build_report()
    if report.table.empty:
        print("No published Reels yet.")
        return 0
    t = report.totals
    print(
        f"Reels: {t['posts']:.0f} | views: {t['views']:.0f} | likes: {t['likes']:.0f} | "
        f"saves: {t['saved']:.0f} | shares: {t['shares']:.0f} | "
        f"median engagement: {t['median_engagement_rate']:.1%}"
    )
    print()
    for _, row in report.table.iterrows():
        views = "-" if pd_isna(row["views"]) else f"{row['views']:.0f}"
        print(f"{row['posted']:%d %b %H:%M}  views {views:>6}  {row['title'][:55]}")
    print()
    for advice in report.advice:
        print(f"* {advice.title} [{advice.strength}, {advice.based_on} posts]")
        print(f"  {advice.detail}")
    for note in report.notes:
        print(f"Note: {note}")
    return 0


def pd_isna(value) -> bool:
    return value is None or value != value  # NaN is the only value not equal to itself


def cmd_autopilot(args: argparse.Namespace) -> int:
    import logging

    log = logging.getLogger("autoreel.autopilot")

    def printer(message: str) -> None:
        log.info(message)  # always saved to data/logs/autoreel.log
        try:
            print(message, flush=True)
        except (OSError, ValueError, AttributeError):
            pass  # started without a window (pythonw): the log file is enough

    try:
        Autopilot(printer=printer).run()
    except KeyboardInterrupt:
        printer("Autopilot stopped.")
    return 0


def cmd_telegram_setup(args: argparse.Namespace) -> int:
    settings = get_settings()
    try:
        bot = TelegramBot(settings.telegram_bot_token)
        chat_id, name = setup_chat(bot, settings)
        bot.send(chat_id, f"Hi {name}! AutoReel is connected. Send /help to see commands.")
    except TelegramError as exc:
        print(f"[ERROR] {exc}")
        return 1
    print(f"Telegram connected for {name}. Check your phone!")
    return 0


def cmd_weekly_report(args: argparse.Namespace) -> int:
    text = build_weekly_text()
    print(text)
    print(f"\nSaved to {save_weekly_report(text)}")
    return 0


def cmd_pause(args: argparse.Namespace) -> int:
    update_state(paused=True)
    print("Autopilot paused.")
    return 0


def cmd_resume(args: argparse.Namespace) -> int:
    update_state(paused=False)
    print("Autopilot running.")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    print(status_text(get_settings()))
    return 0


def cmd_telegram_test(args: argparse.Namespace) -> int:
    from autoreel.automation.telegram import telegram_check

    ok, message = telegram_check()
    print(("[OK] " if ok else "[PROBLEM] ") + message)
    return 0 if ok else 1


def cmd_telegram_bigfiles(args: argparse.Namespace) -> int:
    from autoreel.automation.upload import check_big_files

    ok, message = check_big_files()
    print(("[OK] " if ok else "[PROBLEM] ") + message)
    return 0 if ok else 1


def cmd_post_now_next(args: argparse.Namespace) -> int:
    from autoreel.publish.scheduler import post_next_now

    post, message = post_next_now(" ".join(args.series or []))
    print(message)
    return 0 if post else 1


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


def cmd_render_upcoming(args: argparse.Namespace) -> int:
    from autoreel.publish.maintenance import render_upcoming

    done = render_upcoming()
    print(f"Rendered {len(done)} part(s): {', '.join(done)}" if done else "Nothing to render.")
    return 0


def cmd_account_limits(args: argparse.Namespace) -> int:
    from autoreel.publish.account import get_account, save_account

    account = get_account(args.key)
    if account is None:
        print(f"[ERROR] No account called '{args.key}'.")
        return 1
    if args.per_story is not None:
        account.per_series_per_day = args.per_story
    if args.max_per_day is not None:
        account.max_per_day = args.max_per_day
    if args.times is not None:
        account.publish_times = args.times
    save_account(account)
    settings = get_settings()
    print(
        f"{account.key}: times {account.times(settings)}, max {account.daily_max(settings)} a day,"
        f" {account.series_daily_max(settings)} a day from each story."
    )
    print("New times apply to parts planned from now on. To re-plan waiting parts: daily-plan")
    return 0


def cmd_daily_plan(args: argparse.Namespace) -> int:
    from datetime import datetime

    from autoreel.publish.account import get_account
    from autoreel.publish.scheduler import daily_plan

    account = get_account(args.channel)
    if account is None:
        print(f"[ERROR] No channel '{args.channel}'.")
        return 1
    first = None
    if args.first_today:
        try:
            first = datetime.strptime(args.first_today, "%H:%M").time()
        except ValueError:
            print("[ERROR] --first-today needs a time like 22:00")
            return 1
    queued, times = daily_plan(account.key, first_today=first)
    for title in queued:
        print(f"[QUEUED] {title}")
    for title, when in times[:20]:
        print(f"  {when:%a %d %b %H:%M}  {title}")
    if len(times) > 20:
        print(f"  ... and {len(times) - 20} more")
    settings = get_settings()
    print(
        f"{len(times)} parts waiting on '{account.key}', "
        f"{account.series_daily_max(settings)} a day from each story."
    )
    return 0


def cmd_retry_failed(args: argparse.Namespace) -> int:
    from autoreel.publish.publisher import retry_failed

    titles = retry_failed()
    if not titles:
        print("No failed posts. Nothing to do.")
        return 0
    print(f"Back in the queue, due now ({len(titles)}):")
    for title in titles:
        print(f"  {title}")
    print("Autopilot posts them in order within a few minutes, and the later parts follow")
    print("at their usual times. If the laptop is asleep, the cloud server gets them at")
    print("the next sync (or run: relay-sync).")
    return 0


def cmd_restart_channel(args: argparse.Namespace) -> int:
    from autoreel.publish.account import list_accounts
    from autoreel.publish.publisher import restart_channel

    keys = [a.key for a in list_accounts()]
    if args.channel not in keys:
        print(f"[ERROR] No channel '{args.channel}'. Channels: {', '.join(keys)}")
        return 1
    if not args.yes:
        print(f"This puts EVERY part of the '{args.channel}' channel back in the queue,")
        print("from Part 1, also the parts already posted. Only do this if you deleted")
        print("them on Instagram. Run again with --yes to do it.")
        return 1
    times, missing = restart_channel(args.channel)
    for title, when in times[:15]:
        print(f"  {as_local(when):%a %d %b %H:%M}  {title}")
    if len(times) > 15:
        print(f"  ... and {len(times) - 15} more")
    print(f"{len(times)} parts in the queue for '{args.channel}'.")
    if missing:
        print(f"[NOTE] {len(missing)} posted parts can't be made again (video file deleted):")
        for title in missing[:10]:
            print(f"  {title}")
    return 0


def cmd_cleanup(args: argparse.Namespace) -> int:
    from autoreel.publish.maintenance import cleanup_posted

    result = cleanup_posted()
    print(f"Deleted files of {result.posts} posted clip(s), {result.freed_bytes / 1024**2:.0f} MB.")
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
    p.add_argument(
        "--split",
        choices=["suspense", "topic"],
        help="story parts: end on cliffhangers (suspense) or at calm topic breaks",
    )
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

    p = sub.add_parser("ig-connect", help="connect your Instagram account (token from .env)")
    p.add_argument("--token", help="paste a token instead of reading it from .env")
    p.add_argument("--account-id", help="Instagram account ID (if not found automatically)")
    p.set_defaults(func=cmd_ig_connect)

    p = sub.add_parser("accounts", help="list your Instagram accounts")
    p.set_defaults(func=cmd_accounts)

    p = sub.add_parser("account-add", help="add (or change) an Instagram account")
    p.add_argument("key", help="short name, also the inbox folder: english, telugu, hindi")
    p.add_argument("--ig-id", required=True, help="Instagram account ID from Meta")
    p.add_argument("--language", default="en", choices=["en", "te", "hi"])
    p.add_argument("--caption-language", default="", choices=["", "en", "te", "hi"])
    p.add_argument("--label", default="", help="name in messages, e.g. Telugu")
    p.add_argument("--token", default=None, help="only if it has its own token")
    p.add_argument("--times", default="", help="posting times, e.g. 19:00,21:00")
    p.add_argument("--max-per-day", type=int, default=0)
    p.add_argument("--per-series", type=int, default=0)
    p.set_defaults(func=cmd_account_add)

    p = sub.add_parser("youtube-connect", help="connect a YouTube channel (opens the browser)")
    p.add_argument("key", help="short name, also the inbox folder: yt-english, yt-telugu")
    p.add_argument("--language", default="en", choices=["en", "te", "hi"])
    p.add_argument("--caption-language", default="", choices=["", "en", "te", "hi"])
    p.add_argument("--label", default="", help="name in messages, e.g. 'Telugu YouTube'")
    p.add_argument("--times", default="", help="posting times, e.g. 18:30")
    p.add_argument("--max-per-day", type=int, default=0)
    p.add_argument("--per-series", type=int, default=0)
    p.add_argument("--privacy", default="", choices=["", "private", "unlisted", "public"])
    p.add_argument("--min-minutes", type=float, default=0, help="shortest part (default 18)")
    p.add_argument("--preferred-minutes", type=float, default=0, help="aim for (default 20)")
    p.add_argument("--max-minutes", type=float, default=0, help="longest part (default 22)")
    p.set_defaults(func=cmd_youtube_connect)

    p = sub.add_parser(
        "account-swap", help="fix two accounts saved the wrong way round (keeps every post)"
    )
    p.add_argument("first")
    p.add_argument("second")
    p.set_defaults(func=cmd_account_swap)

    p = sub.add_parser(
        "redo-video", help="make a video's parts again (e.g. it was heard in the wrong language)"
    )
    p.add_argument("video", help="video ID, or a word of its series name")
    p.add_argument("--all", action="store_true", help="redo every matching video")
    p.set_defaults(func=cmd_redo_video)

    p = sub.add_parser("account-remove", help="forget an Instagram account or YouTube channel")
    p.add_argument("key")
    p.set_defaults(func=cmd_account_remove)

    p = sub.add_parser("video-account", help="show or set which account a video posts to")
    p.add_argument("video_id")
    p.add_argument("key", nargs="?", default="")
    p.set_defaults(func=cmd_video_account)

    p = sub.add_parser("relay-setup", help="connect the cloud server and send it your accounts")
    p.set_defaults(func=cmd_relay_setup)

    p = sub.add_parser("relay-sync", help="send parts to the cloud server and read its results")
    p.set_defaults(func=cmd_relay_sync)

    p = sub.add_parser("relay-status", help="what the cloud server is doing")
    p.set_defaults(func=cmd_relay_status)

    p = sub.add_parser("tunnel-test", help="check the temporary public link works")
    p.add_argument("file", help="any rendered MP4")
    p.set_defaults(func=cmd_tunnel_test)

    p = sub.add_parser("schedule", help="queue approved, rendered, captioned clips")
    p.add_argument("video_id")
    p.add_argument("--clip", action="append", help="only this clip ID (can repeat)")
    p.add_argument(
        "--at", help='first post time, e.g. "2026-11-28 18:00" (default: next free slot)'
    )
    p.set_defaults(func=cmd_schedule)

    p = sub.add_parser("queue", help="show scheduled and published posts")
    p.add_argument("--waiting", action="store_true", help="only posts not yet published")
    p.set_defaults(func=cmd_queue)

    p = sub.add_parser("cancel", help="cancel a scheduled post")
    p.add_argument("post_id")
    p.set_defaults(func=cmd_cancel)

    p = sub.add_parser("reschedule", help="move a post to another time")
    p.add_argument("post_id")
    p.add_argument("--at", required=True, help='"YYYY-MM-DD HH:MM"')
    p.set_defaults(func=cmd_reschedule)

    p = sub.add_parser("publish-now", help="post one queued clip immediately")
    p.add_argument("post_id")
    p.set_defaults(func=cmd_publish_now)

    p = sub.add_parser("delete-video", help="delete a video's files (or everything)")
    p.add_argument("video_id")
    p.add_argument("--everything", action="store_true", help="also remove it from the app")
    p.set_defaults(func=cmd_delete_video)

    p = sub.add_parser("telegram-test", help="check Telegram and send a test message")
    p.set_defaults(func=cmd_telegram_test)

    p = sub.add_parser(
        "telegram-bigfiles", help="check the setup for sending videos over 20 MB to the bot"
    )
    p.set_defaults(func=cmd_telegram_bigfiles)

    p = sub.add_parser("post-next", help="post the next waiting part soon (Autopilot posts it)")
    p.add_argument("series", nargs="*", help="any word of the series name, e.g. weak")
    p.set_defaults(func=cmd_post_now_next)

    p = sub.add_parser("take-down", help="delete a Reel on Instagram, keep it as a draft")
    p.add_argument("post_id")
    p.set_defaults(func=cmd_take_down)

    p = sub.add_parser("rearrange", help="give all waiting parts fresh times (from tomorrow)")
    p.add_argument("--from", dest="start", help="first day, e.g. 2026-11-29 (default tomorrow)")
    p.set_defaults(func=cmd_rearrange)

    p = sub.add_parser("repost", help="post again a Reel you deleted on Instagram")
    p.add_argument("post_id")
    p.set_defaults(func=cmd_repost)

    p = sub.add_parser("worker", help="keep running and post on schedule")
    p.add_argument("--interval", type=float, default=60, help="seconds between checks")
    p.add_argument("--once", action="store_true", help="check one time and exit")
    p.add_argument("--dry-run", action="store_true", help="check due posts without posting")
    p.set_defaults(func=cmd_worker)

    p = sub.add_parser("analytics-collect", help="fetch views, likes, saves... from Instagram")
    p.add_argument("--force", action="store_true", help="fetch even if checked recently")
    p.set_defaults(func=cmd_analytics_collect)

    p = sub.add_parser("analytics", help="show performance and suggestions")
    p.set_defaults(func=cmd_analytics)

    p = sub.add_parser("series", help="show or set the series name of a video")
    p.add_argument("video_id")
    p.add_argument("name", nargs="*", help="e.g. Sand Falling (leave empty to show it)")
    p.set_defaults(func=cmd_series)

    p = sub.add_parser("render-upcoming", help="render parts that will be posted soon")
    p.set_defaults(func=cmd_render_upcoming)

    p = sub.add_parser("account-limits", help="change a channel's posting times or daily limits")
    p.add_argument("key", help="channel key, e.g. telugu")
    p.add_argument("--per-story", type=int, default=None, help="posts a day from each story")
    p.add_argument("--max-per-day", type=int, default=None, help="posts a day in all")
    p.add_argument("--times", default=None, help="posting times, e.g. 18:00,21:00")
    p.set_defaults(func=cmd_account_limits)

    p = sub.add_parser("daily-plan", help="queue a channel's approved parts and re-plan its times")
    p.add_argument("channel", help="channel key, e.g. telugu")
    p.add_argument("--first-today", default="", help="post each story's next part today from")
    p.set_defaults(func=cmd_daily_plan)

    p = sub.add_parser("restart-channel", help="post a whole channel again from Part 1")
    p.add_argument("channel", help="channel key, e.g. hindi")
    p.add_argument("--yes", action="store_true", help="really do it")
    p.set_defaults(func=cmd_restart_channel)

    p = sub.add_parser("retry-failed", help="put failed posts back in the queue, due now")
    p.set_defaults(func=cmd_retry_failed)

    p = sub.add_parser("cleanup", help="delete files of clips posted a few days ago")
    p.set_defaults(func=cmd_cleanup)

    p = sub.add_parser("cover", help="make (or refresh) the cover image of a clip")
    p.add_argument("clip_id")
    p.set_defaults(func=cmd_cover)

    p = sub.add_parser("autopilot", help="run everything automatically in the background")
    p.set_defaults(func=cmd_autopilot)

    p = sub.add_parser("telegram-setup", help="connect your Telegram bot")
    p.set_defaults(func=cmd_telegram_setup)

    p = sub.add_parser("weekly-report", help="create the weekly report now")
    p.set_defaults(func=cmd_weekly_report)

    for name, func, text in [
        ("pause", cmd_pause, "pause Autopilot"),
        ("resume", cmd_resume, "resume Autopilot"),
        ("status", cmd_status, "show Autopilot status"),
    ]:
        p = sub.add_parser(name, help=text)
        p.set_defaults(func=func)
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
