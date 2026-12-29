"""Send a video to the Telegram bot from your phone, and it lands in the right inbox.

1. Send the video to your bot (📎 → File keeps the full quality).
2. The bot asks: which channel? (buttons), then the series name (buttons with your
   recent series, or type a new one), then shows a card to confirm.
3. ✅ Start: the bot downloads it into that channel's inbox folder and Autopilot takes
   over as usual ("New video found…", "Done…", "Posted…").

Videos up to 20 MB come through the normal bot connection. Bigger ones (up to 2 GB,
Telegram's own limit) are fetched over Telegram's full connection, which needs
AUTOREEL_TELEGRAM_API_ID and AUTOREEL_TELEGRAM_API_HASH (docs/TELEGRAM_UPLOAD.md).

Only your own chat is listened to. Everything waiting is kept in autopilot_state.json,
so a restart in the middle loses nothing (a download simply starts again).
"""

import logging
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from autoreel.automation.download import BOT_API_LIMIT, STYLES, big_files_ready
from autoreel.automation.state import load_state, update_state
from autoreel.config import Settings, get_settings
from autoreel.media.probe import SUPPORTED_EXTENSIONS

log = logging.getLogger(__name__)

TELEGRAM_LIMIT = 2000 * 1024 * 1024  # biggest file a normal Telegram user can send


@dataclass
class Reply:
    text: str
    buttons: list[list[tuple[str, str]]] = field(default_factory=list)


def size_text(size: int) -> str:
    if size >= 1024**3:
        return f"{size / 1024**3:.1f} GB"
    return f"{max(size / 1024**2, 0.1):.1f} MB"


# ------------------------------------------------------------------ the conversation
def video_in(message: dict) -> dict | None:
    """The video in a Telegram message (sent as a video or as a file), else None."""
    video = message.get("video")
    if video is None:
        document = message.get("document") or {}
        mime = document.get("mime_type", "")
        suffix = Path(document.get("file_name", "")).suffix.lower()
        if not (mime.startswith("video/") or suffix in SUPPORTED_EXTENSIONS):
            return None
        video = document
    name = video.get("file_name") or ""
    suffix = Path(name).suffix.lower()
    if suffix not in SUPPORTED_EXTENSIONS:
        suffix = ".mp4"
    return {
        "message_id": message.get("message_id"),
        "file_id": video.get("file_id"),
        "file_name": name,
        "suffix": suffix,
        "size": int(video.get("file_size") or 0),
    }


def _drops(settings: Settings) -> list[dict]:
    return list(load_state(settings).get("drops", []))


def _save_drops(settings: Settings, drops: list[dict]) -> None:
    update_state(settings, drops=drops)


def _accounts(settings: Settings):
    from autoreel.publish.account import list_accounts

    return list_accounts(settings)


def _tag(drop: dict, data: str) -> str:
    """Buttons remember their video, so an old button never acts on another one."""
    return f"{data}#{drop.get('message_id')}"


def _cancel(drop: dict) -> tuple[str, str]:
    return ("✖ Cancel", _tag(drop, "dc"))


def drop_name(drop: dict) -> str:
    name = drop.get("series") or drop.get("file_name") or "Video without a name"
    return f"{name} ({size_text(drop['size'])})"


def already_added(drop: dict, settings: Settings) -> str | None:
    """Name of a video with exactly the same size that is already in AutoReel or its inbox
    (for example, you also copied the file into the laptop folder)."""
    from autoreel.database import session_scope
    from autoreel.models import Series, Video

    size = drop.get("size") or 0
    if not size:
        return None
    with session_scope() as session:
        video = session.query(Video).filter_by(file_size_bytes=size).first()
        if video is not None:
            series = session.query(Series).filter_by(video_id=video.id).first()
            return series.name if series else video.original_filename
    if settings.inbox_dir.exists():
        for path in settings.inbox_dir.rglob("*"):
            if path.suffix.lower() in SUPPORTED_EXTENSIONS and path.is_file():
                if path.stat().st_size == size:
                    return path.name
    return None


def _same_file_note(drop: dict, settings: Settings) -> str:
    same = already_added(drop, settings)
    if not same:
        return ""
    return f"\n\n⚠ This looks like a file you already added: {same}. If it is, tap Cancel."


def _channel_question(drop: dict, settings: Settings) -> Reply:
    from autoreel.publish.account import LANGUAGES

    accounts = _accounts(settings)
    if not accounts:
        return Reply("No Instagram account is connected yet, so the video has nowhere to go.")
    rows = []
    for account in accounts:
        language = LANGUAGES.get(account.language, account.language)
        label = f"{account.name} ({language}{', YouTube' if account.is_youtube else ''})"
        rows.append([(label, _tag(drop, f"ch:{account.key}"))])
    name = f" {drop['file_name']}" if drop["file_name"] else ""
    return Reply(
        f"Got your video{name} ({size_text(drop['size'])}).\nWhich channel is it for?"
        + _same_file_note(drop, settings),
        [*rows, [_cancel(drop)]],
    )


def _name_question(drop: dict, settings: Settings) -> Reply:
    from autoreel.series.service import chain_name_suggestions, name_from_filename

    names = chain_name_suggestions(drop["account"])
    from_file = name_from_filename(drop["file_name"]) if drop["file_name"] else None
    if from_file and from_file.lower() not in {n.lower() for n in names}:
        names.append(from_file)
    drop["suggestions"] = names[:5]
    rows = [[(n[:40], _tag(drop, f"nm:{i}"))] for i, n in enumerate(drop["suggestions"])]
    return Reply(
        f"Video: {drop_name(drop)}\n"
        "What is the series name?\n"
        "Tap a series to add the next part of it, or type a new name (for example: "
        "Love Ki Century).",
        [*rows, [_cancel(drop)]],
    )


def _confirm_card(drop: dict, settings: Settings) -> Reply:
    from autoreel.publish.account import LANGUAGES, get_account
    from autoreel.series.service import parts_so_far

    account = get_account(drop["account"], settings)
    language = LANGUAGES.get(account.language, account.language) if account else ""
    style = drop.get("style") or (account.style if account else "story")
    done = parts_so_far(drop["series"], drop["account"])
    series_line = (
        drop["series"]
        if style == "clips"
        else f"{drop['series']}: goes on after Part {done} (next part: Part {done + 1})"
        if done
        else f"{drop['series']}: a new series, starting at Part 1"
    )
    handle = f" (@{account.username})" if account and account.username else ""
    rows = [[("✅ Start", _tag(drop, "go")), _cancel(drop)]]
    if account is None or not account.is_youtube:
        rows.append(
            [
                (("● " if style == "story" else "") + "Story parts", _tag(drop, "st:story")),
                (("● " if style == "clips" else "") + "Best clips", _tag(drop, "st:clips")),
            ]
        )
    return Reply(
        "Please check:\n"
        f"Channel: {account.name if account else drop['account']}{handle}, {language}\n"
        f"Series: {series_line}\n"
        f"Style: {STYLES[style]}\n"
        f"Video: {size_text(drop['size'])}\n\n"
        "Start the download?",
        rows,
    )


def _ask_next(drops: list[dict], settings: Settings) -> list[Reply]:
    """Ask about the next video in line (one conversation at a time)."""
    if not drops:
        return []
    first = drops[0]
    if first.get("step") == "account":
        return [_channel_question(first, settings)]
    if first.get("step") == "name":
        return [_name_question(first, settings)]
    return [_confirm_card(first, settings)]


def on_video(message: dict, settings: Settings | None = None) -> list[Reply]:
    """A video arrived: add it to the line and ask about it (if it is first in line)."""
    settings = settings or get_settings()
    video = video_in(message)
    if video is None:
        return []
    if video["size"] > TELEGRAM_LIMIT:
        return [Reply(f"This video is {size_text(video['size'])}; Telegram allows up to 2 GB.")]
    drops = _drops(settings)
    accounts = _accounts(settings)
    update_state(settings, asking=None)  # a new video ends any half-typed setting
    video["step"], video["at"] = "account", datetime.now(UTC).isoformat()
    if len(accounts) == 1:  # only one channel: no need to ask
        video["account"], video["step"] = accounts[0].key, "name"
    drops.append(video)
    if len(drops) == 1:
        replies = _ask_next(drops, settings)
    else:
        waiting = len(drops) - 1
        replies = [
            Reply(
                f"Got it. I'll ask about this one after the {waiting} before it.\n"
                "/waiting shows them all, and you can remove old ones there.\n"
                "The first one is still waiting for your answer:"
            ),
            *_ask_next(drops, settings),
        ]
    _save_drops(settings, drops)  # (asking also stores the name suggestions)
    return replies


def on_text(text: str, settings: Settings | None = None) -> list[Reply] | None:
    """A typed answer to 'what is the series name?'. None = not for us (a normal command)."""
    settings = settings or get_settings()
    drops = _drops(settings)
    if not drops or drops[0].get("step") != "name" or text.strip().startswith("/"):
        return None
    name = " ".join(text.split())[:80]
    if len(re.sub(r"[^\w]", "", name)) < 2:
        return [Reply("Please type a name with at least 2 letters, or tap Cancel.")]
    drops[0]["series"], drops[0]["step"] = name, "confirm"
    _save_drops(settings, drops)
    return [_confirm_card(drops[0], settings)]


Answer = tuple[list[Reply], dict | None]  # what to say, and a download to start (or None)


def _bring_to_front(drops: list[dict], message_id: str) -> bool:
    """The button's own video comes first now. False = that video is not in line any more."""
    index = next((i for i, d in enumerate(drops) if str(d.get("message_id")) == message_id), None)
    if index is None:
        return False
    drops.insert(0, drops.pop(index))
    return True


def _tap_cancel(drops: list[dict], settings: Settings) -> Answer:
    drops.pop(0)
    return [Reply("OK, cancelled. Nothing was downloaded."), *_ask_next(drops, settings)], None


def _tap_channel(drops: list[dict], key: str, settings: Settings) -> Answer:
    from autoreel.publish.account import get_account

    if get_account(key, settings) is None:
        return [Reply("That channel is gone. Pick another one.")], None
    drops[0]["account"], drops[0]["step"] = key, "name"
    return [_name_question(drops[0], settings)], None


def _tap_name(drops: list[dict], number: str, settings: Settings) -> Answer:
    names = drops[0].get("suggestions") or []
    index = int(number) if number.isdigit() else -1
    if not 0 <= index < len(names):
        return [Reply("Please type the series name.")], None
    drops[0]["series"], drops[0]["step"] = names[index], "confirm"
    return [_confirm_card(drops[0], settings)], None


def _tap_style(drops: list[dict], style: str, settings: Settings) -> Answer:
    if style in STYLES:
        drops[0]["style"] = style
    return [_confirm_card(drops[0], settings)], None


def _tap_start(drops: list[dict], settings: Settings) -> Answer:
    drop = drops.pop(0)
    job = {k: drop[k] for k in ("message_id", "file_id", "suffix", "size", "account")}
    job["series"], job["style"] = drop["series"], drop.get("style", "")
    jobs = list(load_state(settings).get("downloads", []))
    update_state(settings, downloads=[*jobs, job])
    note = (
        ""
        if drop["size"] <= BOT_API_LIMIT or big_files_ready(settings)
        else (
            "\n\nThis video is over 20 MB, and big videos need a one-time setup on the laptop "
            "(docs/TELEGRAM_UPLOAD.md). I'll keep it and download it once that is done."
        )
    )
    start = Reply(f"Downloading {drop['series']} ({size_text(drop['size'])})...{note}")
    return [start, *_ask_next(drops, settings)], job


# button -> (the question it answers, what it does)
TAPS = {
    "ch": ("account", _tap_channel),
    "nm": ("name", _tap_name),
    "st": ("confirm", _tap_style),
}


def on_button(data: str, settings: Settings | None = None) -> Answer:
    """A tapped button. Returns (replies, a download job to start or None)."""
    settings = settings or get_settings()
    drops = _drops(settings)
    if not drops:
        return [Reply("That question has expired. Send the video again.")], None
    data, _, wanted = data.partition("#")
    if wanted and not _bring_to_front(drops, wanted):
        done = Reply("That video is already done or cancelled. This one is waiting:")
        return [done, *_ask_next(drops, settings)], None
    kind, _, value = data.partition(":")
    step, tap = TAPS.get(kind, ("", None))
    if kind == "dc":
        answer = _tap_cancel(drops, settings)
    elif kind == "go" and drops[0].get("step") == "confirm":
        answer = _tap_start(drops, settings)
    elif tap is not None and drops[0].get("step") == step:
        answer = tap(drops, value, settings)
    else:
        answer = _ask_next(drops, settings), None  # an old button: ask the open question again
    _save_drops(settings, drops)
    return answer


# ------------------------------------------------------------------ videos in line
def waiting_card(settings: Settings | None = None) -> Reply:
    """/waiting: every video that still needs your answer, with buttons."""
    settings = settings or get_settings()
    drops = _drops(settings)
    downloads = load_state(settings).get("downloads", [])
    lines, rows = [], []
    if downloads:
        lines.append("Downloading: " + ", ".join(j["series"] for j in downloads))
    if not drops:
        lines.append("No video is waiting for an answer.")
        return Reply("\n".join(lines), [[("◀ Menu", "m:home")]])
    lines.append(f"{len(drops)} video(s) waiting for your answer:")
    for number, drop in enumerate(drops[:20], 1):
        sent = drop.get("at")
        when = f", sent {datetime.fromisoformat(sent).astimezone():%d %b %H:%M}" if sent else ""
        same = already_added(drop, settings)
        note = f"\n   ⚠ same size as {same}, already added" if same else ""
        lines.append(f"{number}. {drop_name(drop)}{when}{note}")
        rows.append(
            [
                (f"Answer {number}", f"m:wq:{drop.get('message_id')}"),
                (f"✖ Remove {number}", f"m:wx:{drop.get('message_id')}"),
            ]
        )
    rows.append([("Remove all", "m:wall"), ("◀ Menu", "m:home")])
    return Reply("\n".join(lines), rows)


def answer_now(message_id: str, settings: Settings) -> list[Reply]:
    """Ask about this video first."""
    drops = _drops(settings)
    index = next((i for i, d in enumerate(drops) if str(d.get("message_id")) == message_id), None)
    if index is None:
        return [waiting_card(settings)]
    drops.insert(0, drops.pop(index))
    replies = _ask_next(drops, settings)
    _save_drops(settings, drops)
    return replies


def remove_waiting(message_id: str | None, settings: Settings) -> None:
    """Forget one waiting video, or all of them (None). Nothing on disk is touched."""
    keep = [d for d in _drops(settings) if message_id and str(d.get("message_id")) != message_id]
    _save_drops(settings, keep)
