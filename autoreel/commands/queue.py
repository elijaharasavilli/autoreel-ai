"""Commands for the posting queue: schedule, move, cancel, post now, retry, re-plan."""

import argparse

from autoreel.commands.common import (
    _parse_local_time,
)
from autoreel.config import get_settings
from autoreel.publish.account import get_client, load_account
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
from autoreel.publish.worker import worker_loop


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
        from autoreel.publish.limits import posted_today

        target = account_for_post(args.post_id)
        if target is not None and posted_today(target.key) >= target.daily_max(get_settings()):
            print(f"[ERROR] {target.name} already posted its limit for today. Next one: tomorrow.")
            return 1
        reschedule_post(args.post_id, datetime.now().astimezone())
        if target is not None and target.is_youtube:
            from autoreel.publish.account import youtube_client
            from autoreel.publish.youtube_publisher import publish_youtube_post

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
    from autoreel.publish.queue_fix import repost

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


def cmd_post_now_next(args: argparse.Namespace) -> int:
    from autoreel.publish.scheduler import post_next_now

    post, message = post_next_now(" ".join(args.series or []))
    print(message)
    return 0 if post else 1


def cmd_render_upcoming(args: argparse.Namespace) -> int:
    from autoreel.publish.maintenance import render_upcoming

    done = render_upcoming()
    print(f"Rendered {len(done)} part(s): {', '.join(done)}" if done else "Nothing to render.")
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
    from autoreel.publish.queue_fix import retry_failed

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
    from autoreel.publish.queue_fix import restart_channel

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
