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
import queue
import re
import threading
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from autoreel.automation.state import load_state, update_state
from autoreel.config import Settings, get_settings
from autoreel.media.probe import SUPPORTED_EXTENSIONS

log = logging.getLogger(__name__)

BOT_API_LIMIT = 20 * 1000 * 1000  # the normal bot connection downloads at most 20 MB
TELEGRAM_LIMIT = 2000 * 1024 * 1024  # biggest file a normal Telegram user can send
SERIES_SUFFIX = ".series"  # "<video>.mp4.series" next to the video holds its series name
STYLES = {"story": "Story parts (Part 1, 2, 3...)", "clips": "Best clips (the best short moments)"}
BAD_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


@dataclass
class Reply:
    text: str
    buttons: list[list[tuple[str, str]]] = field(default_factory=list)


def size_text(size: int) -> str:
    if size >= 1024**3:
        return f"{size / 1024**3:.1f} GB"
    return f"{max(size / 1024**2, 0.1):.1f} MB"


def safe_file_name(name: str) -> str:
    """A name Windows accepts: no <>:"/\\|?*, no dots or spaces at the end."""
    name = BAD_CHARS.sub(" ", name)
    name = " ".join(name.split()).strip(" .")[:80]
    return name or "Video"


def series_sidecar(video: Path) -> Path:
    return video.with_name(video.name + SERIES_SUFFIX)


def read_series_sidecar(video: Path) -> str | None:
    sidecar = series_sidecar(video)
    if not sidecar.is_file():
        return None
    first = sidecar.read_text(encoding="utf-8").strip().splitlines()[:1]
    name = " ".join("".join(first).split())[:80]
    return name or None


def read_style_sidecar(video: Path) -> str | None:
    """'story' or 'clips', if it was chosen on Telegram."""
    sidecar = series_sidecar(video)
    if not sidecar.is_file():
        return None
    for line in sidecar.read_text(encoding="utf-8").splitlines()[1:]:
        if line.startswith("style=") and line[6:].strip() in STYLES:
            return line[6:].strip()
    return None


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


def on_button(data: str, settings: Settings | None = None) -> tuple[list[Reply], dict | None]:
    """A tapped button. Returns (replies, a download job to start or None)."""
    settings = settings or get_settings()
    drops = _drops(settings)
    if not drops:
        return [Reply("That question has expired. Send the video again.")], None
    data, _, wanted = data.partition("#")
    if wanted:  # the button's own video comes first now, even if it was further back
        index = next((i for i, d in enumerate(drops) if str(d.get("message_id")) == wanted), None)
        if index is None:
            return [
                Reply("That video is already done or cancelled. This one is waiting:"),
                *_ask_next(drops, settings),
            ], None
        drops.insert(0, drops.pop(index))
    drop = drops[0]
    if data.startswith("st:") and data[3:] in STYLES and drop.get("step") == "confirm":
        drop["style"] = data[3:]
        _save_drops(settings, drops)
        return [_confirm_card(drop, settings)], None
    if data == "dc":
        drops.pop(0)
        replies = [Reply("OK, cancelled. Nothing was downloaded."), *_ask_next(drops, settings)]
        _save_drops(settings, drops)
        return replies, None
    if data.startswith("ch:") and drop.get("step") == "account":
        from autoreel.publish.account import get_account

        if get_account(data[3:], settings) is None:
            return [Reply("That channel is gone. Pick another one.")], None
        drop["account"], drop["step"] = data[3:], "name"
        replies = [_name_question(drop, settings)]
        _save_drops(settings, drops)
        return replies, None
    if data.startswith("nm:") and drop.get("step") == "name":
        names = drop.get("suggestions") or []
        index = int(data[3:]) if data[3:].isdigit() else -1
        if not 0 <= index < len(names):
            return [Reply("Please type the series name.")], None
        drop["series"], drop["step"] = names[index], "confirm"
        _save_drops(settings, drops)
        return [_confirm_card(drop, settings)], None
    if data == "go" and drop.get("step") == "confirm":
        drops.pop(0)
        job = {k: drop[k] for k in ("message_id", "file_id", "suffix", "size", "account")}
        job["series"], job["style"] = drop["series"], drop.get("style", "")
        jobs = list(load_state(settings).get("downloads", []))
        jobs.append(job)
        update_state(settings, downloads=jobs)
        big = drop["size"] > BOT_API_LIMIT
        note = (
            ""
            if not big or big_files_ready(settings)
            else (
                "\n\nThis video is over 20 MB, and big videos need a one-time setup on the laptop "
                "(docs/TELEGRAM_UPLOAD.md). I'll keep it and download it once that is done."
            )
        )
        start = Reply(f"Downloading {drop['series']} ({size_text(drop['size'])})...{note}")
        replies = [start, *_ask_next(drops, settings)]
        _save_drops(settings, drops)
        return replies, job
    replies = _ask_next(drops, settings)  # an old button: ask the open question again
    _save_drops(settings, drops)
    return replies, None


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


# ------------------------------------------------------------------ downloading
def api_id(settings: Settings) -> int:
    digits = str(settings.telegram_api_id).strip()
    return int(digits) if digits.isdigit() else 0


def big_files_ready(settings: Settings) -> bool:
    return bool(api_id(settings) and settings.telegram_api_hash.strip())


def target_path(job: dict, settings: Settings) -> Path:
    """data/inbox/<channel>/<Series name>.mp4 (with (2), (3)... if the name is taken)."""
    folder = settings.inbox_dir / job["account"]
    folder.mkdir(parents=True, exist_ok=True)
    base = safe_file_name(job["series"])
    target = folder / f"{base}{job['suffix']}"
    n = 2
    while target.exists() or series_sidecar(target).exists():
        target = folder / f"{base} ({n}){job['suffix']}"
        n += 1
    return target


def download_with_bot(job: dict, bot, part: Path, on_progress) -> None:
    file_path = bot.get_file_path(job["file_id"])
    bot.download_file(file_path, part, on_progress)


def download_big(job: dict, settings: Settings, part: Path, on_progress) -> None:
    """Fetch a big video over Telegram's full connection (as your bot, up to 2 GB)."""
    import asyncio

    from telethon import TelegramClient

    session = settings.secrets_dir / "telegram_big_files"

    async def run() -> None:
        client = TelegramClient(
            str(session),
            api_id(settings),
            settings.telegram_api_hash.strip(),
            receive_updates=False,
        )
        await client.start(bot_token=settings.telegram_bot_token.strip())
        try:
            found = await client.get_messages(None, ids=[job["message_id"]])
            message = found[0] if found else None
            if message is None or message.media is None:
                raise RuntimeError("Telegram didn't find that video any more. Send it again.")
            await client.download_media(
                message, file=str(part), progress_callback=lambda d, t: on_progress(d, t)
            )
        finally:
            await client.disconnect()

    asyncio.run(run())


def finish_download(job: dict, part: Path, settings: Settings) -> Path:
    """Put the finished file into the channel's inbox, with its series name beside it."""
    target = target_path(job, settings)
    style = f"\nstyle={job['style']}" if job.get("style") else ""
    series_sidecar(target).write_text(job["series"] + style, encoding="utf-8")
    part.replace(target)  # the inbox only ever sees complete files
    return target


class Downloader:
    """Downloads one video at a time in the background and reports on Telegram."""

    def __init__(self, settings: Settings, bot, chat_id, printer=print) -> None:
        self.settings = settings
        self.bot = bot
        self.chat_id = chat_id
        self.print = printer
        self.jobs: queue.Queue = queue.Queue()
        self.thread: threading.Thread | None = None
        self.waiting_for_setup: list[dict] = []

    def start(self) -> None:
        for job in load_state(self.settings).get("downloads", []):  # left over: start again
            self.jobs.put(job)
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()

    def add(self, job: dict) -> None:
        self.jobs.put(job)

    def _say(self, text: str, message_id: int | None = None) -> int | None:
        try:
            if message_id:
                self.bot.edit_message(self.chat_id, message_id, text)
                return message_id
            return self.bot.send_message(self.chat_id, text)
        except Exception as exc:  # a message problem never stops a download
            log.warning("Telegram message failed: %s", exc)
            return message_id

    def _done(self, job: dict) -> None:
        jobs = [
            j
            for j in load_state(self.settings).get("downloads", [])
            if j.get("file_id") != job.get("file_id")
        ]
        update_state(self.settings, downloads=jobs)

    def _loop(self) -> None:
        while True:
            job = self.jobs.get()
            if job is None:
                return
            self.run_one(job)

    def run_one(self, job: dict) -> bool:
        big = job["size"] > BOT_API_LIMIT
        if big and not big_files_ready(self.settings):
            self.print(f"[UPLOAD] {job['series']}: waiting for the big-video setup")
            return False  # kept in the state; downloaded after the setup + a restart
        incoming = self.settings.inbox_dir / ".incoming"
        incoming.mkdir(parents=True, exist_ok=True)
        part = incoming / f"{job['file_id'][-24:]}.part"
        progress_id = self._say(f"Downloading {job['series']}: 0%")
        shown = {"step": -1}

        def on_progress(done: int, total: int) -> None:
            step = int(done * 10 / total) if total else 0
            if step > shown["step"]:  # at most every 10%
                shown["step"] = step
                self._say(f"Downloading {job['series']}: {step * 10}%", progress_id)

        try:
            if big:
                download_big(job, self.settings, part, on_progress)
            else:
                download_with_bot(job, self.bot, part, on_progress)
            target = finish_download(job, part, self.settings)
        except Exception as exc:
            part.unlink(missing_ok=True)
            log.exception("Download failed")
            self.print(f"[UPLOAD] {job['series']}: download failed: {exc}")
            self._say(
                f"Could not download {job['series']}: {str(exc)[:300]}\nSend the video again."
            )
            self._done(job)
            return False
        self._done(job)
        self.print(f"[UPLOAD] {job['series']} saved to {target}")
        self._say(
            f"Saved {job['series']} in the {job['account']} inbox. "
            "Processing starts within a minute; I'll tell you when the parts are ready.",
            progress_id,
        )
        return True


def check_big_files(settings: Settings | None = None) -> tuple[bool, str]:
    """telegram-bigfiles-test: log in once with the API ID + hash (saves the session)."""
    settings = settings or get_settings()
    if not settings.telegram_bot_token.strip():
        return False, "No bot token. Add AUTOREEL_TELEGRAM_BOT_TOKEN to .env first."
    if settings.telegram_api_id.strip() and not api_id(settings):
        return False, "AUTOREEL_TELEGRAM_API_ID must be only digits (the 'App api_id' number)."
    if not big_files_ready(settings):
        return False, (
            "Add these two lines to .env (values from my.telegram.org → API development tools):\n"
            "AUTOREEL_TELEGRAM_API_ID=1234567\nAUTOREEL_TELEGRAM_API_HASH=abcdef0123456789..."
        )
    try:
        import asyncio

        from telethon import TelegramClient
    except ImportError:
        return False, "Run: pip install -r requirements.txt (it adds telethon and cryptg)."

    async def run() -> str:
        client = TelegramClient(
            str(settings.secrets_dir / "telegram_big_files"),
            api_id(settings),
            settings.telegram_api_hash.strip(),
            receive_updates=False,
        )
        await client.start(bot_token=settings.telegram_bot_token.strip())
        me = await client.get_me()
        await client.disconnect()
        return me.username or str(me.id)

    try:
        settings.secrets_dir.mkdir(parents=True, exist_ok=True)
        name = asyncio.run(run())
    except Exception as exc:
        text = str(exc)
        if "api_id" in text.lower() or "API_ID" in text:
            return False, "Telegram says the API ID or hash is wrong. Copy them again."
        return False, f"Could not connect: {text[:300]}"
    try:
        import cryptg  # noqa: F401  (fast decryption; without it big videos are very slow)
    except ImportError:
        return True, f"Connected as @{name}. Also run: pip install cryptg (much faster)."
    return True, f"Connected as @{name}. Videos up to 2 GB can now be sent to the bot."
