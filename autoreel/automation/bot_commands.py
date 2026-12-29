"""What the Telegram bot answers to a typed command, like /status, /queue or /postnow."""

from autoreel.analytics.report import build_report
from autoreel.automation.state import is_paused, load_state, update_state
from autoreel.automation.weekly import build_weekly_text
from autoreel.config import Settings
from autoreel.publish.account import list_accounts
from autoreel.publish.scheduler import as_local, list_queue

HELP = (
    "AutoReel commands:\n"
    "/menu - buttons for everything\n"
    "/approvals - watch and approve new parts\n"
    "/settings - times, videos a day and pause for each channel\n"
    "/waiting - videos waiting for your answer\n"
    "/status - is everything running?\n"
    "/queue - posts coming up\n"
    "/postnow - post the next part right now\n"
    "/rearrange - give all waiting parts fresh times from tomorrow\n"
    "/postnow weak - post the next part of a series (any word of its name)\n"
    "/delete last - take a Reel off Instagram, keep it as a draft (/delete frank 3)\n"
    "/drafts - your drafts\n"
    "/postdraft frank 3 - post a draft again\n"
    "/dropdraft frank 3 - forget a draft, the series goes on\n"
    "/stats - views, likes and saves\n"
    "/report - weekly report now\n"
    "/pause - stop posting and processing\n"
    "/resume - start again\n"
    "/help - this list\n\n"
    "Send a video (as a file) to add it: I'll ask the channel and the series name."
)


def status_text(settings: Settings) -> str:
    state = load_state(settings)
    accounts = list_accounts(settings)
    waiting = list_queue(include_done=False)
    lines = [
        "AutoReel status",
        "Autopilot: " + ("PAUSED" if state.get("paused") else "running"),
    ]
    if len(accounts) > 1:
        from autoreel.publish.account import post_account_keys

        keys = post_account_keys(settings)
        lines.append("Instagram accounts:")
        for account in accounts:
            count = sum(keys.get(p.video_id) == account.key for p in waiting)
            lines.append(f"- {account.name}: @{account.username}, {count} waiting")
    else:
        account = accounts[0] if accounts else None
        lines.append("Instagram: " + (f"@{account.username}" if account else "not connected"))
    lines += ["Mode: " + settings.autopilot_mode, f"Posts waiting: {len(waiting)}"]
    if waiting:
        nxt = waiting[0]
        lines.append(f"Next: {as_local(nxt.scheduled_at):%a %d %b %H:%M} - {nxt.title}")
    from autoreel.automation.telegram import telegram_check

    telegram_ok = telegram_check(settings, send_test=False)[0]
    lines.append(f"Telegram: {'connected' if telegram_ok else 'NOT working (run telegram-test)'}")
    inbox = list(settings.inbox_dir.rglob("*")) if settings.inbox_dir.exists() else []
    from autoreel.media.probe import SUPPORTED_EXTENSIONS

    videos = [p for p in inbox if p.is_file() and p.suffix.lower() in SUPPORTED_EXTENSIONS]
    lines.append(f"Videos in inbox: {len(videos)}")
    downloads = load_state(settings).get("downloads", [])
    if downloads:
        lines.append(f"Videos coming from Telegram: {len(downloads)}")
    from autoreel.relay.handover import relay_status_line

    questions = len(load_state(settings).get("drops", []))
    if questions:
        lines.append(f"Videos waiting for your answer: {questions} (/waiting)")
    cloud = relay_status_line(settings)
    if cloud:
        lines.append(cloud)
    return "\n".join(lines)


def queue_text() -> str:
    waiting = list_queue(include_done=False)
    if not waiting:
        return "Nothing scheduled."
    accounts = list_accounts()
    names = {}
    if len(accounts) > 1:
        from autoreel.publish.account import post_account_keys

        labels = {a.key: a.name for a in accounts}
        names = {vid: f"[{labels.get(k, k)}] " for vid, k in post_account_keys().items()}
    return "Coming up:\n" + "\n".join(
        f"- {as_local(p.scheduled_at):%a %d %b %H:%M}  {names.get(p.video_id, '')}{p.title}"
        for p in waiting[:15]
    )


def stats_text() -> str:
    report = build_report()
    if report.table.empty:
        return "No published Reels yet."
    t = report.totals
    return (
        f"Reels: {t['posts']:.0f}\nViews: {t['views']:.0f}\nLikes: {t['likes']:.0f}\n"
        f"Saves: {t['saved']:.0f}\nShares: {t['shares']:.0f}\n"
        f"Median engagement: {t['median_engagement_rate']:.1%}"
    )


def _pause(args: str, settings: Settings) -> str:
    from autoreel.relay.handover import push_pause_state

    update_state(settings, paused=True)
    note = push_pause_state(settings)
    return "Paused. Nothing will be posted or processed until /resume." + note


def _resume(args: str, settings: Settings) -> str:
    from autoreel.relay.handover import push_pause_state

    update_state(settings, paused=False)
    return "Running again." + push_pause_state(settings)


def _cancel_delete(args: str, settings: Settings) -> str:
    update_state(settings, pending_delete=None)
    return "OK, nothing deleted."


def _drafts(action: str):
    """A command that runs one function of autoreel.publish.drafts."""

    def run(args: str, settings: Settings) -> str:
        from autoreel.publish import drafts

        if action == "ask_to_delete":
            return drafts.ask_to_delete(args, settings)
        if action == "confirm_delete":
            return drafts.confirm_delete(settings)
        if action == "drafts_text":
            return drafts.drafts_text()
        return getattr(drafts, action)(args)

    return run


def _rearrange(args: str, settings: Settings) -> str:
    from autoreel.publish.scheduler import rearrange_waiting

    results = rearrange_waiting()
    if not results:
        return "Nothing waiting to be posted."
    lines = [f"- {when:%a %d %b %H:%M}  {title}" for title, when in results[:8]]
    more = f"\n...and {len(results) - 8} more" if len(results) > 8 else ""
    return "Rearranged from tomorrow:\n" + "\n".join(lines) + more


def _post_now(args: str, settings: Settings) -> str:
    if is_paused(settings):
        return "AutoReel is paused. Send /resume first, then /postnow."
    from autoreel.publish.scheduler import post_next_now

    _, message = post_next_now(args)
    return message


COMMANDS = {
    "/pause": _pause,
    "/resume": _resume,
    "/status": lambda args, settings: status_text(settings),
    "/queue": lambda args, settings: queue_text(),
    "/delete": _drafts("ask_to_delete"),
    "/confirm": _drafts("confirm_delete"),
    "/cancel": _cancel_delete,
    "/drafts": _drafts("drafts_text"),
    "/postdraft": _drafts("post_draft_command"),
    "/dropdraft": _drafts("drop_draft_command"),
    "/rearrange": _rearrange,
    "/postnow": _post_now,
    "/post": _post_now,
    "/stats": lambda args, settings: stats_text(),
    "/report": lambda args, settings: build_weekly_text(settings=settings),
}


def handle_command(text: str, settings: Settings) -> str:
    """Answer one Telegram command, like /pause or /postnow Part 3."""
    command = text.strip().split()[0].split("@")[0].lower() if text.strip() else ""
    handler = COMMANDS.get(command)
    if handler is None:
        return HELP
    return handler(" ".join(text.split()[1:]), settings)
