"""Control Autopilot from your phone with a free Telegram bot.

The bot only answers the one chat saved during setup (yours). It works from
anywhere because the laptop asks Telegram for new messages (no open ports).
"""

import json
import logging
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any

from autoreel.config import Settings, get_settings

log = logging.getLogger(__name__)
MAX_MESSAGE = 4000  # Telegram limit is 4096 characters


class TelegramError(Exception):
    pass


class TelegramBot:
    def __init__(self, token: str, timeout: float = 35) -> None:
        if not token:
            raise TelegramError("No Telegram bot token. Add AUTOREEL_TELEGRAM_BOT_TOKEN to .env")
        self.base = f"https://api.telegram.org/bot{token}"
        self.timeout = timeout

    def _call(self, method: str, params: dict[str, Any], timeout: float | None = None) -> Any:
        data = urllib.parse.urlencode(params).encode("utf-8")
        try:
            with urllib.request.urlopen(
                f"{self.base}/{method}", data=data, timeout=timeout or self.timeout
            ) as response:
                result = json.load(response)
        except urllib.error.HTTPError as exc:  # Telegram answered, and says what is wrong
            raise TelegramError(f"Telegram refused it: {exc} ({_reason(exc)})") from exc
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            raise TelegramError(f"Telegram not reachable: {exc}") from exc
        if not result.get("ok"):
            raise TelegramError(result.get("description", "Telegram error"))
        return result["result"]

    def send_message(
        self, chat_id: str | int, text: str, buttons: list[list[tuple[str, str]]] | None = None
    ) -> int | None:
        """One message (with tap buttons, if given). Returns its message ID."""
        params: dict[str, Any] = {
            "chat_id": chat_id,
            "text": text[:MAX_MESSAGE],
            "disable_web_page_preview": "true",
        }
        if buttons:
            params["reply_markup"] = _keyboard(buttons)
        result = self._call("sendMessage", params)
        return result.get("message_id") if isinstance(result, dict) else None

    def edit_message(
        self,
        chat_id: str | int,
        message_id: int,
        text: str,
        buttons: list[list[tuple[str, str]]] | None = None,
    ) -> None:
        params: dict[str, Any] = {
            "chat_id": chat_id,
            "message_id": message_id,
            "text": text[:MAX_MESSAGE],
            "disable_web_page_preview": "true",
        }
        if buttons:
            params["reply_markup"] = _keyboard(buttons)
        try:
            self._call("editMessageText", params)
        except TelegramError as exc:
            if "not modified" not in str(exc).lower():
                raise

    def send_video(
        self,
        chat_id: str | int,
        path: Path,
        caption: str = "",
        buttons: list[list[tuple[str, str]]] | None = None,
    ) -> None:
        """Send a small video file (a bot can send up to 50 MB)."""
        fields = {"chat_id": str(chat_id), "caption": caption[:1000], "supports_streaming": "true"}
        if buttons:
            fields["reply_markup"] = _keyboard(buttons)
        line = uuid.uuid4().hex
        body = b""
        for name, value in fields.items():
            body += (
                f'--{line}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'
            ).encode()
        body += (
            f'--{line}\r\nContent-Disposition: form-data; name="video"; filename="preview.mp4"'
            "\r\nContent-Type: video/mp4\r\n\r\n"
        ).encode()
        body += Path(path).read_bytes() + f"\r\n--{line}--\r\n".encode()
        request = urllib.request.Request(
            f"{self.base}/sendVideo",
            data=body,
            headers={"Content-Type": f"multipart/form-data; boundary={line}"},
        )
        try:
            with urllib.request.urlopen(request, timeout=300) as response:
                result = json.load(response)
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            raise TelegramError(f"Could not send the video: {exc}") from exc
        if not result.get("ok"):
            raise TelegramError(result.get("description", "Telegram error"))

    def set_commands(self, commands: list[tuple[str, str]]) -> None:
        """The list Telegram shows when you tap the menu button or type /."""
        listed = [{"command": name, "description": text} for name, text in commands]
        self._call("setMyCommands", {"commands": json.dumps(listed)})

    def answer_callback(self, callback_id: str, text: str = "") -> None:
        self._call("answerCallbackQuery", {"callback_query_id": callback_id, "text": text[:190]})

    def get_file_path(self, file_id: str) -> str:
        return self._call("getFile", {"file_id": file_id})["file_path"]

    def download_file(self, file_path: str, target, on_progress=None) -> None:
        """Download a file of up to 20 MB (the Bot API limit) to `target`."""
        url = f"{self.base.replace('/bot', '/file/bot', 1)}/{file_path}"
        try:
            with urllib.request.urlopen(url, timeout=120) as response, open(target, "wb") as out:
                total = int(response.headers.get("Content-Length") or 0)
                done = 0
                while chunk := response.read(1024 * 1024):
                    out.write(chunk)
                    done += len(chunk)
                    if on_progress and total:
                        on_progress(done, total)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise TelegramError(f"Download from Telegram failed: {exc}") from exc

    def send(self, chat_id: str | int, text: str) -> None:
        for start in range(0, max(len(text), 1), MAX_MESSAGE):
            self._call(
                "sendMessage",
                {
                    "chat_id": chat_id,
                    "text": text[start : start + MAX_MESSAGE],
                    "disable_web_page_preview": "true",
                },
            )

    def updates(self, offset: int | None, wait: int = 20) -> list[dict[str, Any]]:
        params: dict[str, Any] = {
            "timeout": wait,
            "allowed_updates": '["message", "callback_query"]',
        }
        if offset is not None:
            params["offset"] = offset
        return self._call("getUpdates", params, timeout=wait + 10)


def _reason(exc: urllib.error.HTTPError) -> str:
    try:
        return json.loads(exc.read().decode("utf-8")).get("description", "no reason given")
    except (ValueError, OSError, AttributeError):
        return "no reason given"


def _keyboard(buttons: list[list[tuple[str, str]]]) -> str:
    """Tap buttons under a message: rows of (label, data)."""
    rows = [[{"text": label, "callback_data": data[:64]} for label, data in row] for row in buttons]
    return json.dumps({"inline_keyboard": rows})


def _secrets_path(settings: Settings):
    settings.secrets_dir.mkdir(parents=True, exist_ok=True)
    return settings.secrets_dir / "telegram.json"


def saved_chat_id(settings: Settings | None = None) -> str | None:
    path = _secrets_path(settings or get_settings())
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8")).get("chat_id")


def setup_chat(bot: TelegramBot, settings: Settings | None = None) -> tuple[str, str]:
    """Find the chat of the person who messaged the bot and remember it."""
    settings = settings or get_settings()
    messages = [u["message"] for u in bot.updates(None, wait=0) if "message" in u]
    if not messages:
        raise TelegramError("No messages found. Open your bot in Telegram, send /start, try again.")
    chat = messages[-1]["chat"]
    chat_id = str(chat["id"])
    name = chat.get("first_name") or chat.get("username") or "you"
    _secrets_path(settings).write_text(json.dumps({"chat_id": chat_id}), encoding="utf-8")
    return chat_id, name


class Notifier:
    """Sends messages if Telegram is set up; silently does nothing otherwise."""

    def __init__(self, bot: TelegramBot | None, chat_id: str | None) -> None:
        self.bot = bot
        self.chat_id = chat_id

    @classmethod
    def from_settings(cls, settings: Settings | None = None) -> "Notifier":
        settings = settings or get_settings()
        chat_id = saved_chat_id(settings)
        if not settings.telegram_bot_token or not chat_id:
            return cls(None, None)
        return cls(TelegramBot(settings.telegram_bot_token), chat_id)

    @property
    def enabled(self) -> bool:
        return self.bot is not None and self.chat_id is not None

    def send(self, text: str) -> None:
        if not self.enabled:
            return
        try:
            self.bot.send(self.chat_id, text)
        except TelegramError as exc:
            log.warning("Could not send Telegram message: %s", exc)


def telegram_check(settings: Settings | None = None, send_test: bool = True) -> tuple[bool, str]:
    """Explain exactly what is wrong with Telegram (never prints the token)."""
    settings = settings or get_settings()
    token = settings.telegram_bot_token.strip()
    if not token:
        return False, (
            "No bot token found. In .env the line must be on its own line:\n"
            "AUTOREEL_TELEGRAM_BOT_TOKEN=123456789:ABC...  (not after a # comment)"
        )
    if ":" not in token or not token.split(":")[0].isdigit():
        return False, "The bot token looks incomplete. Copy it again from @BotFather."
    chat = saved_chat_id(settings)
    if not chat:
        return False, "No chat saved. Send /start to your bot, then run: telegram-setup"
    if not send_test:
        return True, "Telegram is set up."
    try:
        TelegramBot(token).send(chat, "AutoReel test message: Telegram works!")
    except TelegramError as exc:
        text = str(exc)
        if "Unauthorized" in text or "401" in text:
            return False, "Telegram says the token is wrong or revoked. Use the newest token."
        if "chat not found" in text.lower() or "403" in text:
            return (
                False,
                "The bot can't reach your chat. Send /start to the bot, run telegram-setup.",
            )
        return False, f"Telegram error: {text}"
    return True, "Test message sent. Check your phone!"
