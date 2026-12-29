"""Autopilot: one background program that does everything on its own.

- posts scheduled Reels on time (every minute)
- collects Instagram numbers (every few hours)
- processes videos dropped into data/inbox
- sends the weekly report and answers Telegram commands

Start it with: python -m autoreel.cli autopilot
(or let Windows start it automatically: scripts/install_autostart.ps1)
"""

import logging
import threading
import time
from datetime import UTC, datetime
from datetime import time as dtime

from autoreel.analytics.collector import collect_metrics
from autoreel.analytics.report import build_report
from autoreel.automation.pipeline import (
    continue_video,
    find_new_videos,
    interrupted_videos,
    process_video_file,
)
from autoreel.automation.state import heartbeat, is_paused, load_state, update_state
from autoreel.automation.telegram import Notifier, TelegramBot, TelegramError, saved_chat_id
from autoreel.automation.weekly import build_weekly_text, save_weekly_report
from autoreel.config import Settings, get_settings
from autoreel.publish.account import get_client, list_accounts
from autoreel.publish.instagram import InstagramError
from autoreel.publish.maintenance import cleanup_posted, render_upcoming
from autoreel.publish.publisher import run_due
from autoreel.publish.scheduler import as_local, list_queue

log = logging.getLogger(__name__)

DAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
PUBLISH_EVERY = 60  # seconds
INBOX_EVERY = 60
RENDER_AHEAD_EVERY = 600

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


def weekly_report_due(now_local: datetime, last_sent: str | None, settings: Settings) -> bool:
    day = DAYS.index(settings.weekly_report_day.strip().lower())
    hour, minute = (int(x) for x in settings.weekly_report_time.split(":"))
    return (
        now_local.weekday() == day
        and now_local.time() >= dtime(hour, minute)
        and last_sent != now_local.date().isoformat()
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


class Autopilot:
    def __init__(self, settings: Settings | None = None, printer=print) -> None:
        self.settings = settings or get_settings()
        self.notify = Notifier.from_settings(self.settings)
        self.print = printer
        self.stop_event = threading.Event()
        self.last_publish = 0.0
        self.last_inbox = 0.0
        self.last_render = 0.0
        self.preview_lock = threading.Lock()  # one preview at a time
        self.downloader = None  # videos sent to the bot (started in run)

    # --------------------------------------------------------------- light jobs
    def publish_due(self) -> None:
        accounts = list_accounts(self.settings)
        many = len(accounts) > 1
        for account in accounts:  # every account posts with its own token and times
            tag = f"[{account.name}] " if many else ""
            if account.is_youtube:
                self.publish_due_youtube(account, tag)
                continue
            try:
                client, account = get_client(self.settings, account=account)
            except InstagramError as exc:
                self.print(f"[WAIT] {tag}{exc}")
                continue

            def starting(title: str, tag: str = tag) -> None:
                self.notify.send(f"{tag}Publishing now: {title} (usually 1-5 minutes)")

            for r in run_due(client, account.user_id, on_start=starting, account_key=account.key):
                self._report(r, tag)
            self._collect_stats(client, account, tag)

    def _report(self, r, tag: str) -> None:
        """Say on screen and on Telegram how one Instagram post went."""
        if r.status == "published":
            story = f"\nStory: {r.story}" if r.story else ""
            if r.comment:
                story += f"\nComment: {r.comment}"
            if r.note:
                story += f"\nNote: {r.note}"
            self.print(f"[POSTED] {tag}{r.title} {r.permalink or ''}{story}")
            self.notify.send(f"{tag}Posted: {r.title}\n{r.permalink or ''}{story}")
        elif r.status == "held":
            self._say_held(r, tag)
        elif r.status == "failed":
            self.print(f"[FAILED] {tag}{r.title}: {r.message}")
            self.notify.send(f"{tag}Could not post: {r.title}\n{r.message[:300]}")
        elif r.status == "retry" and "could not process" in r.message:
            self.print(f"[RETRY] {tag}{r.title}: {r.message}")
            self.notify.send(
                f"{tag}Instagram could not process {r.title}. "
                "AutoReel makes the video again and tries once more in about 15 minutes."
            )

    def _say_held(self, r, tag: str) -> None:
        self.print(f"[LIMIT] {tag}{r.message}")
        self.notify.send(f"{tag}{r.message}")

    def _collect_stats(self, client, account, tag: str) -> None:
        try:
            stats = collect_metrics(client, settings=self.settings, account_key=account.key)
            if stats.collected:
                self.print(f"[STATS] {tag}updated {stats.collected} Reel(s)")
        except InstagramError as exc:
            self.print(f"[STATS] {tag}skipped: {exc}")

    def warn_late(self) -> None:
        """One Telegram message per post that missed its time (and why), so nothing waits
        silently, e.g. Part 25 held back because Part 24 failed."""
        from autoreel.publish.account import account_for_post
        from autoreel.publish.publisher import late_posts

        warned = set(load_state(self.settings).get("late_warned", []))
        late = [
            item
            for item in late_posts()
            if not getattr(account_for_post(item[0], self.settings), "is_paused", False)
        ]
        new = [item for item in late if item[0] not in warned]
        for post_id, title, due, why in new[:5]:
            account = account_for_post(post_id, self.settings)
            tag = f"[{account.name}] " if account and len(list_accounts(self.settings)) > 1 else ""
            self.print(f"[LATE] {tag}{title} (due {as_local(due):%a %H:%M}): {why}")
            self.notify.send(
                f"Late: {tag}{title}\nIt was due {as_local(due):%a %d %b %H:%M}.\n"
                f"Why: {why[:300]}\nIt goes out by itself as soon as it can. "
                "To post it at once: /postnow, to give everything new times: /rearrange"
            )
        if len(new) > 5:
            self.notify.send(f"...and {len(new) - 5} more late part(s). Send /queue to see them.")
        # remember only posts that are still late (so a later delay is reported again)
        update_state(
            self.settings,
            late_warned=sorted({p for p, *_ in late} & (warned | {p for p, *_ in new})),
        )

    def publish_due_youtube(self, account, tag: str) -> None:
        from autoreel.publish.account import youtube_client
        from autoreel.publish.youtube import YouTubeError
        from autoreel.publish.youtube_publisher import run_due_youtube

        try:
            client = youtube_client(account, self.settings)
        except YouTubeError as exc:
            self.print(f"[WAIT] {tag}{exc}")
            return

        def starting(title: str) -> None:
            self.notify.send(f"{tag}Uploading to YouTube now: {title} (long videos take a while)")

        for r in run_due_youtube(client, account, on_start=starting, settings=self.settings):
            if r.status == "published":
                note = f"\n{r.story}" if r.story else ""
                self.print(f"[POSTED] {tag}{r.title} {r.permalink or ''}{note}")
                self.notify.send(f"{tag}Posted on YouTube: {r.title}\n{r.permalink or ''}{note}")
            elif r.status == "held":
                self._say_held(r, tag)
            elif r.status == "failed":
                self.print(f"[FAILED] {tag}{r.title}: {r.message}")
                self.notify.send(f"{tag}Could not post on YouTube: {r.title}\n{r.message[:300]}")

    def weekly_report(self) -> None:
        now_local = datetime.now().astimezone()
        if not weekly_report_due(
            now_local, load_state(self.settings).get("last_weekly"), self.settings
        ):
            return
        text = build_weekly_text(settings=self.settings)
        path = save_weekly_report(text, self.settings)
        update_state(self.settings, last_weekly=now_local.date().isoformat())
        self.print(f"[REPORT] weekly report saved: {path}")
        self.notify.send(text)

    def poll_telegram(self, wait: int) -> None:
        if not self.notify.enabled:
            time.sleep(wait)
            return
        offset = load_state(self.settings).get("telegram_offset")
        try:
            updates = self.notify.bot.updates(offset, wait=wait)
        except TelegramError as exc:
            self.print(f"[TELEGRAM] {exc}")
            time.sleep(wait)
            return
        for update in updates:
            update_state(self.settings, telegram_offset=update["update_id"] + 1)
            try:
                self.handle_update(update)
            except Exception as exc:  # one odd message never stops Autopilot
                log.exception("Telegram update failed")
                self.print(f"[TELEGRAM] problem with a message: {exc}")

    def _reply(self, replies) -> None:
        for reply in replies:
            if reply.buttons:
                try:
                    self.notify.bot.send_message(self.notify.chat_id, reply.text, reply.buttons)
                except TelegramError as exc:
                    log.warning("Could not send Telegram message: %s", exc)
            else:
                self.notify.send(reply.text)

    def _show(self, replies, message_id: int | None) -> None:
        """Menus change in place: the first card replaces the message you tapped."""
        if replies and message_id is not None:
            first = replies[0]
            try:
                self.notify.bot.edit_message(
                    self.notify.chat_id, message_id, first.text, first.buttons
                )
                replies = replies[1:]
            except TelegramError:
                pass  # e.g. a preview video, which can't become a text: send a new message
        self._reply(replies)

    def _menu_tap(self, data: str, message_id: int | None) -> None:
        from autoreel.automation import control

        answer = control.on_button(data, self.settings)
        self._show(answer.replies, message_id)
        if answer.preview is not None:
            threading.Thread(target=self.send_preview, args=answer.preview, daemon=True).start()

    def send_preview(self, video_id: str, position: int) -> None:
        from autoreel.automation import control
        from autoreel.automation.preview import make_preview

        if not self.preview_lock.acquire(blocking=False):
            self.notify.send("One preview is still being made. Try again in a moment.")
            return
        path = None
        try:
            clips = control.waiting_clips(video_id)
            if not clips:
                self.notify.send("Nothing is waiting for your approval in this video.")
                return
            clip = clips[min(position, len(clips) - 1)]
            text, buttons = control.preview_buttons(video_id, position)
            path = make_preview(clip.id, self.settings)
            self.notify.bot.send_video(self.notify.chat_id, path, text, buttons)
        except Exception as exc:  # a preview problem never stops anything else
            log.exception("Preview failed")
            self.notify.send(f"Could not send the preview: {str(exc)[:300]}")
        finally:
            if path is not None:
                path.unlink(missing_ok=True)
            self.preview_lock.release()

    def handle_update(self, update: dict) -> None:
        from autoreel.automation import control, upload

        callback = update.get("callback_query")
        if callback:
            tapped = callback.get("message") or {}
            chat = (tapped.get("chat") or {}).get("id")
            if str(chat) != str(self.notify.chat_id):
                return  # ignore everyone except you
            try:
                self.notify.bot.answer_callback(callback.get("id", ""))
            except TelegramError:
                pass
            if callback.get("data", "").startswith("m:"):
                self._menu_tap(callback["data"], tapped.get("message_id"))
                return
            update_state(self.settings, asking=None)  # any tap ends "type the new times"
            replies, job = upload.on_button(callback.get("data", ""), self.settings)
            self._reply(replies)
            if job is not None and self.downloader is not None:
                self.downloader.add(job)
            return
        message = update.get("message") or {}
        if str((message.get("chat") or {}).get("id")) != str(self.notify.chat_id):
            return  # ignore everyone except you
        if upload.video_in(message) is not None:
            self._reply(upload.on_video(message, self.settings))
            return
        text = message.get("text", "")
        answer = control.on_text(text, self.settings)
        if answer is None:
            answer = upload.on_text(text, self.settings)
        if answer is None:
            answer = control.command(text, self.settings)
        if answer is not None:
            self._reply(answer)
            return
        self.notify.send(handle_command(text, self.settings))

    def light_loop(self) -> None:
        while not self.stop_event.is_set():
            heartbeat(self.settings)
            try:
                if time.monotonic() - self.last_publish >= PUBLISH_EVERY:
                    self.last_publish = time.monotonic()
                    if not is_paused(self.settings):
                        self.publish_due()
                        self.warn_late()
                self.weekly_report()
            except Exception as exc:  # never stop because of one problem
                log.exception("Autopilot error")
                self.print(f"[ERROR] {exc}")
            try:
                self.poll_telegram(wait=20)
            except Exception as exc:  # e.g. no internet for a moment
                log.exception("Telegram polling failed")
                self.print(f"[TELEGRAM] {exc}")
                self.stop_event.wait(20)

    # --------------------------------------------------------------- heavy job
    def inbox_loop(self) -> None:
        while not self.stop_event.is_set():
            try:
                self.inbox_round()
            except Exception as exc:  # a full disk or a locked file must not stop the inbox
                log.exception("Inbox round failed")
                self.print(f"[INBOX] problem (trying again in a minute): {exc}")
            self.stop_event.wait(INBOX_EVERY)

    def inbox_round(self) -> None:
        """New and interrupted videos, then rendering ahead and the daily clean-up."""
        if is_paused(self.settings):
            return
        for video_id, info in interrupted_videos(self.settings):
            name = info.get("file", video_id)
            self.print(f"[INBOX] continuing {name} (it was interrupted)")
            self.notify.send(f"Continuing {name}: it was stopped half-way earlier.")
            result = continue_video(video_id, name, info.get("note", ""), self.settings)
            status = "Done" if result.ok else "Problem"
            self.print(f"[INBOX] {status}: {name}: {result.message}")
            self.notify.send(f"{status}: {name}\n{result.message}")
            self._offer_approval(result)
        for path in find_new_videos(self.settings):
            self.print(f"[INBOX] processing {path.name} (this can take a while)")
            self.notify.send(f"New video found: {path.name}. Processing started.")
            result = process_video_file(path, self.settings)
            status = "Done" if result.ok else "Problem"
            self.print(f"[INBOX] {status}: {path.name}: {result.message}")
            self.notify.send(f"{status}: {path.name}\n{result.message}")
            self._offer_approval(result)
        self.housekeeping()

    def _offer_approval(self, result) -> None:
        """New parts are ready: send the buttons to watch and approve them."""
        from autoreel.automation import control

        if not (result.ok and result.video_id and self.notify.enabled):
            return
        if control.waiting_clips(result.video_id):
            self._reply([control.approval_card(result.video_id, self.settings)])

    def housekeeping(self) -> None:
        """Render parts due soon (every 10 min) and delete old posted clips (once a day)."""
        if time.monotonic() - self.last_render >= RENDER_AHEAD_EVERY:
            self.last_render = time.monotonic()
            try:
                rendered = render_upcoming(self.settings)
                if rendered:
                    self.print(f"[RENDER] ready ahead of time: {', '.join(rendered)}")
            except Exception as exc:
                log.exception("Render-ahead failed")
                self.print(f"[RENDER] problem: {exc}")
        today = datetime.now().astimezone().date().isoformat()
        if load_state(self.settings).get("last_cleanup") != today:
            update_state(self.settings, last_cleanup=today)
            result = cleanup_posted(self.settings)
            if result.posts:
                mb = result.freed_bytes / 1024**2
                self.print(f"[CLEANUP] deleted files of {result.posts} posted clip(s), {mb:.0f} MB")
            from autoreel.media.deletion import cleanup_finished_videos
            from autoreel.series.service import get_series

            for video_id, freed in cleanup_finished_videos(self.settings):
                mb = freed / 1024**2
                series = get_series(video_id)
                name = series.name if series else video_id
                self.print(f"[CLEANUP] all parts posted: deleted full video {name} ({mb:.0f} MB)")
                self.notify.send(
                    f"Cleaned up {name}: every part was posted "
                    f"{self.settings.cleanup_source_after_days:g} days ago, so its full video "
                    f"was deleted ({mb:.0f} MB freed). Views and stats are kept."
                )

    # --------------------------------------------------------------- cloud server
    def relay_round(self) -> None:
        """Send parts due soon to the cloud server and read back what it posted."""
        from autoreel.relay.handover import handover, push_config_if_changed, sync_results

        synced = sync_results(self.settings)
        for title in synced.published:
            self.print(f"[CLOUD] posted by the server: {title}")
        sent = handover(self.settings)
        # Limits and paused channels go last, so new times are on the server before a resume.
        push_config_if_changed(self.settings)
        if sent.sent or sent.updated or sent.cancelled:
            self.print(
                f"[CLOUD] sent {len(sent.sent)}, updated {len(sent.updated)}, "
                f"cancelled {len(sent.cancelled)}"
            )
        if sent.errors:
            self.print(f"[CLOUD] problem: {sent.errors[0]}")
            last = load_state(self.settings).get("relay_warned")
            today = datetime.now().astimezone().date().isoformat()
            if last != today:  # at most one warning a day
                update_state(self.settings, relay_warned=today)
                self.notify.send(
                    f"Cloud server problem (posts stay on the laptop): {sent.errors[0][:300]}"
                )

    def relay_loop(self) -> None:
        while not self.stop_event.is_set():
            if not is_paused(self.settings):
                try:
                    self.relay_round()
                except Exception as exc:  # internet down, server off...: try again later
                    log.warning("Cloud round failed: %s", exc)
                    self.print(f"[CLOUD] could not reach the server: {exc}")
            self.stop_event.wait(max(self.settings.relay_check_minutes, 1) * 60)

    def run(self) -> None:
        self.print("Autopilot started.")
        self.notify.send("AutoReel Autopilot started. Send /help for commands.")
        inbox = threading.Thread(target=self.inbox_loop, daemon=True)
        inbox.start()
        if self.notify.enabled:
            from autoreel.automation.upload import Downloader

            self.downloader = Downloader(
                self.settings, self.notify.bot, self.notify.chat_id, self.print
            )
            self.downloader.start()
            from autoreel.automation.control import COMMANDS as MENU

            try:
                self.notify.bot.set_commands(MENU)
            except TelegramError as exc:
                log.warning("Could not set the Telegram menu: %s", exc)
        from autoreel.relay.handover import relay_enabled

        if relay_enabled(self.settings):
            threading.Thread(target=self.relay_loop, daemon=True).start()
        try:
            self.light_loop()
        finally:
            self.stop_event.set()


def started_at() -> str:
    return datetime.now(UTC).isoformat()


def telegram_ready(settings: Settings | None = None) -> bool:
    settings = settings or get_settings()
    return bool(settings.telegram_bot_token and saved_chat_id(settings))


__all__ = ["Autopilot", "TelegramBot", "handle_command", "weekly_report_due"]
