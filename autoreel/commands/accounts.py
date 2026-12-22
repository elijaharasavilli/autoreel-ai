"""Commands for Instagram accounts and YouTube channels."""

import argparse

from autoreel.config import get_settings
from autoreel.publish.account import connect, get_client
from autoreel.publish.instagram import InstagramError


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
