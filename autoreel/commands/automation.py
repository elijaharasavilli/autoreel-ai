"""Commands for Autopilot, Telegram, analytics and the weekly report."""

import argparse

from autoreel.analytics.collector import collect_metrics
from autoreel.analytics.report import build_report
from autoreel.automation.autopilot import Autopilot, status_text
from autoreel.automation.state import update_state
from autoreel.automation.telegram import TelegramBot, TelegramError, setup_chat
from autoreel.automation.weekly import build_weekly_text, save_weekly_report
from autoreel.commands.common import (
    pd_isna,
)
from autoreel.config import get_settings
from autoreel.publish.account import get_client
from autoreel.publish.instagram import InstagramError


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
    from autoreel.automation.download import check_big_files

    ok, message = check_big_files()
    print(("[OK] " if ok else "[PROBLEM] ") + message)
    return 0 if ok else 1
