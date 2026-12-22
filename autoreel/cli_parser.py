"""The command line's arguments: one small function per group of commands."""

import argparse

from autoreel.commands.accounts import (
    cmd_account_add,
    cmd_account_limits,
    cmd_account_remove,
    cmd_account_swap,
    cmd_accounts,
    cmd_ig_connect,
    cmd_video_account,
    cmd_youtube_connect,
)
from autoreel.commands.automation import (
    cmd_analytics,
    cmd_analytics_collect,
    cmd_autopilot,
    cmd_pause,
    cmd_resume,
    cmd_status,
    cmd_telegram_bigfiles,
    cmd_telegram_setup,
    cmd_telegram_test,
    cmd_weekly_report,
)
from autoreel.commands.queue import (
    cmd_cancel,
    cmd_cleanup,
    cmd_daily_plan,
    cmd_post_now_next,
    cmd_publish_now,
    cmd_queue,
    cmd_rearrange,
    cmd_render_upcoming,
    cmd_repost,
    cmd_reschedule,
    cmd_restart_channel,
    cmd_retry_failed,
    cmd_schedule,
    cmd_take_down,
    cmd_worker,
)
from autoreel.commands.relay import (
    cmd_relay_setup,
    cmd_relay_status,
    cmd_relay_sync,
    cmd_tunnel_test,
)
from autoreel.commands.videos import (
    cmd_captions,
    cmd_clip_status,
    cmd_clips,
    cmd_cover,
    cmd_delete_video,
    cmd_extract_audio,
    cmd_ingest,
    cmd_list,
    cmd_plan,
    cmd_post_text,
    cmd_probe,
    cmd_process,
    cmd_redo_video,
    cmd_render,
    cmd_series,
    cmd_transcribe,
    cmd_transcript,
)
from autoreel.models import ClipStatus, ProcessingMode


def _add_videos_1(sub) -> None:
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


def _add_videos_2(sub) -> None:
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


def _add_videos_3(sub) -> None:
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


def _add_accounts_1(sub) -> None:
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


def _add_videos_4(sub) -> None:
    p = sub.add_parser(
        "redo-video", help="make a video's parts again (e.g. it was heard in the wrong language)"
    )
    p.add_argument("video", help="video ID, or a word of its series name")
    p.add_argument("--all", action="store_true", help="redo every matching video")
    p.set_defaults(func=cmd_redo_video)


def _add_accounts_2(sub) -> None:
    p = sub.add_parser("account-remove", help="forget an Instagram account or YouTube channel")
    p.add_argument("key")
    p.set_defaults(func=cmd_account_remove)

    p = sub.add_parser("video-account", help="show or set which account a video posts to")
    p.add_argument("video_id")
    p.add_argument("key", nargs="?", default="")
    p.set_defaults(func=cmd_video_account)


def _add_relay_1(sub) -> None:
    p = sub.add_parser("relay-setup", help="connect the cloud server and send it your accounts")
    p.set_defaults(func=cmd_relay_setup)

    p = sub.add_parser("relay-sync", help="send parts to the cloud server and read its results")
    p.set_defaults(func=cmd_relay_sync)

    p = sub.add_parser("relay-status", help="what the cloud server is doing")
    p.set_defaults(func=cmd_relay_status)

    p = sub.add_parser("tunnel-test", help="check the temporary public link works")
    p.add_argument("file", help="any rendered MP4")
    p.set_defaults(func=cmd_tunnel_test)


def _add_queue_1(sub) -> None:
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


def _add_videos_5(sub) -> None:
    p = sub.add_parser("delete-video", help="delete a video's files (or everything)")
    p.add_argument("video_id")
    p.add_argument("--everything", action="store_true", help="also remove it from the app")
    p.set_defaults(func=cmd_delete_video)


def _add_automation_1(sub) -> None:
    p = sub.add_parser("telegram-test", help="check Telegram and send a test message")
    p.set_defaults(func=cmd_telegram_test)

    p = sub.add_parser(
        "telegram-bigfiles", help="check the setup for sending videos over 20 MB to the bot"
    )
    p.set_defaults(func=cmd_telegram_bigfiles)


def _add_queue_2(sub) -> None:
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


def _add_automation_2(sub) -> None:
    p = sub.add_parser("analytics-collect", help="fetch views, likes, saves... from Instagram")
    p.add_argument("--force", action="store_true", help="fetch even if checked recently")
    p.set_defaults(func=cmd_analytics_collect)

    p = sub.add_parser("analytics", help="show performance and suggestions")
    p.set_defaults(func=cmd_analytics)


def _add_videos_6(sub) -> None:
    p = sub.add_parser("series", help="show or set the series name of a video")
    p.add_argument("video_id")
    p.add_argument("name", nargs="*", help="e.g. Sand Falling (leave empty to show it)")
    p.set_defaults(func=cmd_series)


def _add_queue_3(sub) -> None:
    p = sub.add_parser("render-upcoming", help="render parts that will be posted soon")
    p.set_defaults(func=cmd_render_upcoming)


def _add_accounts_3(sub) -> None:
    p = sub.add_parser("account-limits", help="change a channel's posting times or daily limits")
    p.add_argument("key", help="channel key, e.g. telugu")
    p.add_argument("--per-story", type=int, default=None, help="posts a day from each story")
    p.add_argument("--max-per-day", type=int, default=None, help="posts a day in all")
    p.add_argument("--times", default=None, help="posting times, e.g. 18:00,21:00")
    p.set_defaults(func=cmd_account_limits)


def _add_queue_4(sub) -> None:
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


def _add_videos_7(sub) -> None:
    p = sub.add_parser("cover", help="make (or refresh) the cover image of a clip")
    p.add_argument("clip_id")
    p.set_defaults(func=cmd_cover)


def _add_automation_3(sub) -> None:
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


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="autoreel", description="AutoReel AI command line")
    sub = parser.add_subparsers(dest="command", required=True)
    for add in (
        _add_videos_1,
        _add_videos_2,
        _add_videos_3,
        _add_accounts_1,
        _add_videos_4,
        _add_accounts_2,
        _add_relay_1,
        _add_queue_1,
        _add_videos_5,
        _add_automation_1,
        _add_queue_2,
        _add_automation_2,
        _add_videos_6,
        _add_queue_3,
        _add_accounts_3,
        _add_queue_4,
        _add_videos_7,
        _add_automation_3,
    ):
        add(sub)
    return parser
