"""Where a video sent to the bot lands: the download, and the little file with its series name.

Videos up to 20 MB come through the normal bot connection. Bigger ones (up to 2 GB) are
fetched over the full connection, which needs AUTOREEL_TELEGRAM_API_ID and _API_HASH in .env.
"""

import logging
import queue
import re
import threading
from pathlib import Path

from autoreel.automation.state import load_state, update_state
from autoreel.config import Settings, get_settings

log = logging.getLogger(__name__)

BOT_API_LIMIT = 20 * 1000 * 1000  # the normal bot connection downloads at most 20 MB
SERIES_SUFFIX = ".series"  # "<video>.mp4.series" next to the video holds its series name
STYLES = {"story": "Story parts (Part 1, 2, 3...)", "clips": "Best clips (the best short moments)"}
BAD_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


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
